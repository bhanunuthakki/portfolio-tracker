"""Which cost basis a position uses, when it is trusted, and where that shows."""

from __future__ import annotations

from datetime import date
from decimal import Decimal

import pytest
from tests.factories import holding

from portfolio_tracker.models import (
    Account,
    CostBasisOverride,
    Item,
    OpenTaxLot,
    Security,
)
from portfolio_tracker.services import cost_basis
from portfolio_tracker.services.holdings_consolidation import (
    consolidate_holdings,
    latest_holding_rows,
)

_D = date(2025, 6, 2)


@pytest.fixture
def book(session):
    """Two accounts and two securities; each test adds its own holdings."""
    item = Item(source="plaid", plaid_item_id="i", institution_name="Example", is_data_active=True)
    session.add(item)
    session.flush()
    accounts = [
        Account(
            item_id=item.item_id,
            plaid_account_id=name,
            name=name,
            type="investment",
            subtype=subtype,
        )
        for name, subtype in (("Taxable", "brokerage"), ("Roth", "roth ira"))
    ]
    stock = Security(plaid_security_id="s", ticker="AAAA", type="cs", is_cash_equivalent=False)
    option = Security(
        plaid_security_id="o",
        ticker="AAAA260116C00100000",
        type="derivative",
        is_cash_equivalent=False,
    )
    session.add_all([*accounts, stock, option])
    session.commit()
    return accounts[0], accounts[1], stock, option


def _lot(account: Account, security: Security, quantity: str, basis: str) -> OpenTaxLot:
    return OpenTaxLot(
        account_id=account.account_id,
        security_id=security.security_id,
        quantity=Decimal(quantity),
        adjusted_cost_basis=Decimal(basis),
        as_of_date=_D,
        import_batch_id="batch",
    )


def _override(
    account: Account, security: Security, total: str, quantity: str | None = None
) -> CostBasisOverride:
    return CostBasisOverride(
        account_id=account.account_id,
        security_id=security.security_id,
        total_cost_basis=Decimal(total),
        source="manual",
        basis_quantity=None if quantity is None else Decimal(quantity),
    )


def _position(client) -> dict:
    [position] = client.get("/api/v1/portfolio/positions").json()["positions"]
    return position


def _weighted_avg_cost(session) -> Decimal | None:
    """The per-share average, which the consolidation computes and v1 does not publish."""
    [position] = consolidate_holdings(
        _D,
        latest_holding_rows(session),
        cost_basis.load_override_bases(session),
        cost_basis.load_lots_bases(session),
    )
    return position.weighted_avg_cost_per_share


def _v1_positions(client) -> list[dict]:
    """The one position as both v1 resources report it."""
    [from_positions] = client.get("/api/v1/portfolio/positions").json()["positions"]
    [from_snapshot] = client.get("/api/v1/portfolio-snapshot").json()["positions"]
    return [from_positions, from_snapshot]


def test_one_account_without_a_basis_withholds_the_total_gain(client, session, book) -> None:
    taxable, roth, stock, _option = book
    session.add_all(
        [
            holding(taxable, stock, _D, 10, institution_value=2000, cost_basis=1500),
            holding(roth, stock, _D, 10, institution_value=2000, cost_basis=None),
        ]
    )
    session.commit()

    position = _position(client)

    # 4000 - 1500 would call the second account's whole value a gain.
    assert position["unrealized_pnl"] is None
    assert _weighted_avg_cost(session) is None
    assert Decimal(position["cost_basis"]) == 1500
    assert position["cost_basis_unreliable"] is True
    assert position["cost_basis_unreliable_reason"] == "partial_missing_cost_basis"
    slices = {a["account_name"]: a for a in position["accounts"]}
    assert Decimal(slices["Taxable"]["cost_basis"]) == 1500
    assert slices["Taxable"]["cost_basis_unreliable"] is False
    assert slices["Roth"]["cost_basis"] is None
    assert slices["Roth"]["cost_basis_unreliable_reason"] == "missing_cost_basis"

    for v1 in _v1_positions(client):
        assert v1["unrealized_pnl"] is None
        assert v1["cost_basis_unreliable"] is True
        assert v1["cost_basis_unreliable_reason"] == "partial_missing_cost_basis"
        lots = {lot["account_name"]: lot for lot in v1["accounts"]}
        assert lots["Taxable"]["cost_basis_unreliable"] is False
        assert lots["Roth"]["cost_basis_unreliable"] is True


def test_complete_basis_still_reports_the_gain(client, session, book) -> None:
    taxable, roth, stock, _option = book
    session.add_all(
        [
            holding(taxable, stock, _D, 10, institution_value=2000, cost_basis=1500),
            holding(roth, stock, _D, 10, institution_value=2000, cost_basis=1000),
        ]
    )
    session.commit()

    position = _position(client)

    assert Decimal(position["unrealized_pnl"]) == 1500
    assert _weighted_avg_cost(session) == 125
    assert position["cost_basis_unreliable_reason"] is None
    assert all(v1["cost_basis_unreliable"] is False for v1 in _v1_positions(client))


def test_lots_win_over_an_override_which_wins_over_the_broker(client, session, book) -> None:
    taxable, _roth, stock, _option = book
    session.add(holding(taxable, stock, _D, 10, institution_value=2000, cost_basis=1000))
    session.commit()

    def current() -> tuple[Decimal, str | None]:
        [account] = _position(client)["accounts"]
        return Decimal(account["cost_basis"]), account["cost_basis_source"]

    assert current() == (1000, None)
    session.add(_override(taxable, stock, "1200", "10"))
    session.commit()
    assert current() == (1200, "manual")
    session.add_all([_lot(taxable, stock, "4", "500"), _lot(taxable, stock, "6", "900")])
    session.commit()
    assert current() == (1400, "broker_lots")
    for v1 in _v1_positions(client):
        assert v1["accounts"][0]["cost_basis_source"] == "broker_lots"
        assert v1["cost_basis_unreliable"] is False


def test_lots_that_do_not_add_up_to_the_holding_are_unreliable(client, session, book) -> None:
    taxable, _roth, stock, _option = book
    session.add(holding(taxable, stock, _D, 10, institution_value=2000, cost_basis=1000))
    session.add(_lot(taxable, stock, "7", "900"))
    session.commit()

    for v1 in _v1_positions(client):
        assert v1["cost_basis_unreliable_reason"] == "open_tax_lots_quantity_mismatch"
        assert Decimal(v1["accounts"][0]["cost_basis"]) == 900


@pytest.mark.parametrize(
    ("held", "covered", "diverged"),
    [
        ("100", "100", False),
        ("100.4", "100", False),  # a small dividend reinvestment
        ("100.6", "100", True),
        ("0.00005", "0.00001", False),  # rounding of a tiny holding
        ("-90", "-100", True),
        ("-100", "100", True),
    ],
)
def test_quantity_tolerance(held: str, covered: str, diverged: bool) -> None:
    assert cost_basis.quantity_diverged(Decimal(held), Decimal(covered)) is diverged


@pytest.mark.parametrize(
    ("quantity", "value", "basis", "is_option", "reason"),
    [
        ("10", "2000", "0", False, "non_positive_cost_basis"),
        ("10", "50", "0", False, "non_positive_cost_basis"),
        ("10", "2000", "-5", False, "non_positive_cost_basis"),
        ("10", "0", "0", False, None),  # worthless, and given away for nothing
        ("10", "2000", "99", False, "implausibly_low_cost_basis"),
        ("10", "2000", "100", False, None),
        ("10", "900", "1", False, None),
        ("10", "2000", None, False, "missing_cost_basis"),
        ("10", "900", None, False, None),
        ("-100", "-50", None, True, "missing_cost_basis"),
        ("-100", "-50", None, False, None),
        ("-100", "-50", "-80", True, None),
    ],
)
def test_broker_basis_rules(
    quantity: str, value: str, basis: str | None, is_option: bool, reason: str | None
) -> None:
    assert (
        cost_basis.broker_basis_issue(
            None if basis is None else Decimal(basis),
            Decimal(value),
            Decimal(quantity),
            is_option=is_option,
        )
        == reason
    )


def test_short_option_without_premium_is_unreliable_in_v1(client, session, book) -> None:
    taxable, _roth, _stock, option = book
    session.add(holding(taxable, option, _D, -100, institution_value=-50, cost_basis=None))
    session.commit()

    for v1 in _v1_positions(client):
        assert v1["cost_basis_unreliable"] is True
        assert v1["cost_basis_unreliable_reason"] == "missing_cost_basis"


def _put(client, account: Account, security: Security, **fields) -> dict:
    response = client.put(
        "/api/overrides/cost-basis",
        json={
            "account_id": account.account_id,
            "security_id": security.security_id,
            "total_cost_basis": "1234.56",
            **fields,
        },
    )
    assert response.status_code == 200, response.text
    return response.json()


def test_override_records_the_shares_it_covers(client, session, book) -> None:
    taxable, _roth, stock, _option = book
    session.add_all(
        [
            holding(taxable, stock, date(2025, 5, 1), 8, institution_value=1600),
            holding(taxable, stock, _D, 10, institution_value=2000),
        ]
    )
    session.commit()

    omitted = _put(client, taxable, stock)
    assert Decimal(omitted["basis_quantity"]) == 10
    assert omitted["as_of_date"] == "2025-06-02"

    dated = _put(client, taxable, stock, as_of_date="2025-05-15")
    assert Decimal(dated["basis_quantity"]) == 8
    assert dated["as_of_date"] == "2025-05-15"

    counted = _put(client, taxable, stock, basis_quantity="9")
    assert Decimal(counted["basis_quantity"]) == 9
    assert counted["as_of_date"] == "2025-06-02"

    explicit = _put(client, taxable, stock, basis_quantity="7", as_of_date="2024-01-02")
    assert Decimal(explicit["basis_quantity"]) == 7
    assert explicit["as_of_date"] == "2024-01-02"
    [listed] = client.get("/api/overrides/cost-basis").json()
    assert listed == explicit


def test_override_on_a_position_never_held_stays_uncounted(client, book) -> None:
    taxable, _roth, stock, _option = book

    saved = _put(client, taxable, stock)

    assert saved["basis_quantity"] is None
    assert saved["as_of_date"] is None


def test_override_goes_stale_when_the_holding_changes(client, session, book) -> None:
    taxable, _roth, stock, _option = book
    session.add(holding(taxable, stock, _D, 10, institution_value=2000))
    session.commit()
    _put(client, taxable, stock)
    assert _position(client)["cost_basis_unreliable"] is False

    session.add(holding(taxable, stock, date(2025, 6, 3), 15, institution_value=3000))
    session.commit()

    assert _position(client)["cost_basis_unreliable_reason"] == "override_quantity_drift"
    for v1 in _v1_positions(client):
        assert v1["cost_basis_unreliable_reason"] == "override_quantity_drift"


def test_override_without_a_share_count_is_not_flagged(client, session, book) -> None:
    taxable, _roth, stock, _option = book
    session.add(holding(taxable, stock, _D, 10, institution_value=2000))
    session.add(_override(taxable, stock, "1200"))
    session.commit()

    assert _position(client)["cost_basis_unreliable"] is False

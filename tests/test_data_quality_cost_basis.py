"""Data-quality findings for wrong or stale cost basis and unconfirmed tax types."""

from __future__ import annotations

from datetime import UTC, date, datetime, timedelta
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
from portfolio_tracker.schemas import DataQualityFindingOut
from portfolio_tracker.services.data_quality import build_report

_D = date(2025, 6, 2)
_CHECKED = {
    "missing_cost_basis",
    "implausible_cost_basis",
    "short_option_missing_cost_basis",
    "stale_cost_basis_override",
    "stale_open_tax_lots",
    "account_tax_unknown",
    "account_tax_low_confidence",
}


class _Book:
    def __init__(self, session) -> None:
        self.session = session
        self.item = Item(
            source="plaid", plaid_item_id="i", institution_name="Example", is_data_active=True
        )
        session.add(self.item)
        session.flush()
        self.taxable = self.account("Taxable", "brokerage")
        self.roth = self.account("Roth", "roth ira")
        self.stock = self.security("AAAA", "cs")
        self.anchor = self.security("BBBB", "cs")
        self.option = self.security("AAAA260116C00100000", "derivative")

    def account(self, name: str, subtype: str | None) -> Account:
        account = Account(
            item_id=self.item.item_id,
            plaid_account_id=name,
            name=name,
            type="investment",
            subtype=subtype,
        )
        self.session.add(account)
        self.session.flush()
        return account

    def security(self, ticker: str, kind: str, cash: bool = False) -> Security:
        security = Security(
            plaid_security_id=ticker, ticker=ticker, type=kind, is_cash_equivalent=cash
        )
        self.session.add(security)
        self.session.flush()
        return security

    def hold(self, account: Account, security: Security, quantity, value, basis) -> None:
        self.session.add(
            holding(account, security, _D, quantity, institution_value=value, cost_basis=basis)
        )

    def override(self, account: Account, security: Security, quantity: str | None) -> None:
        self.session.add(
            CostBasisOverride(
                account_id=account.account_id,
                security_id=security.security_id,
                total_cost_basis=Decimal(1500),
                source="manual",
                basis_quantity=None if quantity is None else Decimal(quantity),
                as_of_date=_D,
            )
        )

    def lot(self, account: Account, security: Security, quantity: str) -> None:
        self.session.add(
            OpenTaxLot(
                account_id=account.account_id,
                security_id=security.security_id,
                quantity=Decimal(quantity),
                adjusted_cost_basis=Decimal(1500),
                as_of_date=_D,
                import_batch_id="batch",
            )
        )

    def findings(self) -> list[DataQualityFindingOut]:
        self.session.commit()
        report = build_report(self.session, today=_D + timedelta(days=1))
        return [f for f in report.findings if f.category in _CHECKED]

    def finding(self) -> DataQualityFindingOut:
        [finding] = self.findings()
        return finding


@pytest.fixture
def book(session) -> _Book:
    return _Book(session)


@pytest.mark.parametrize(
    ("basis", "reason"),
    [
        (0, "non_positive_cost_basis"),
        (-20, "non_positive_cost_basis"),
        (40, "implausibly_low_cost_basis"),
    ],
)
def test_wrong_broker_basis_on_a_long_position(book: _Book, basis: int, reason: str) -> None:
    book.hold(book.taxable, book.stock, 10, 2000, basis)

    finding = book.finding()

    assert finding.category == "implausible_cost_basis"
    assert finding.context["reason"] == reason
    assert finding.severity == "warning"


def test_basis_findings_are_warnings_only_where_a_gain_is_taxed_and_material(book: _Book) -> None:
    unknown = book.account("Mystery", None)
    book.hold(book.taxable, book.stock, 10, 2000, None)
    book.hold(book.roth, book.stock, 10, 2000, None)
    book.hold(unknown, book.stock, 10, 2000, None)
    book.hold(book.taxable, book.anchor, 1, 900, None)
    book.hold(book.taxable, book.security("CASHX", "mutual fund", cash=True), 5000, 5000, None)

    severity = {
        (f.context["account_name"], f.context["ticker"]): f.severity
        for f in book.findings()
        if f.category == "missing_cost_basis"
    }

    assert severity == {
        ("Taxable", "AAAA"): "warning",
        ("Roth", "AAAA"): "info",
        ("Mystery", "AAAA"): "warning",
        ("Taxable", "BBBB"): "info",
        ("Taxable", "CASHX"): "info",
    }


def test_an_override_or_lots_answer_a_wrong_broker_basis(book: _Book) -> None:
    book.hold(book.taxable, book.stock, 10, 2000, 0)
    book.override(book.taxable, book.stock, "10")
    book.hold(book.roth, book.stock, 10, 2000, None)
    book.lot(book.roth, book.stock, "10")

    assert book.findings() == []


def test_short_option_without_its_premium(book: _Book) -> None:
    book.hold(book.taxable, book.option, -100, -1500, None)

    finding = book.finding()

    assert finding.category == "short_option_missing_cost_basis"
    assert finding.severity == "warning"


@pytest.mark.parametrize("broker_basis", [None, 0])
def test_override_for_another_share_count(book: _Book, broker_basis: int | None) -> None:
    book.hold(book.taxable, book.stock, 15, 3000, broker_basis)
    book.override(book.taxable, book.stock, "10")

    finding = book.finding()

    assert finding.category == "stale_cost_basis_override"
    assert finding.context["reason"] == "quantity_changed"
    assert Decimal(finding.context["basis_quantity"]) == 10
    assert finding.severity == "warning"


def test_override_left_on_a_closed_position(book: _Book) -> None:
    book.hold(book.taxable, book.anchor, 10, 2000, 1500)
    book.override(book.taxable, book.stock, "10")

    finding = book.finding()

    assert finding.category == "stale_cost_basis_override"
    assert finding.context["reason"] == "position_closed"
    assert finding.severity == "info"
    # The page's delete button reads these two.
    assert finding.context["account_id"] == str(book.taxable.account_id)
    assert finding.context["security_id"] == str(book.stock.security_id)


def test_a_connection_that_did_not_refresh_is_not_a_closed_position(book: _Book, session) -> None:
    stale_item = Item(
        source="plaid",
        plaid_item_id="late",
        institution_name="Late",
        is_data_active=True,
        last_refreshed_at=datetime(2025, 5, 30, tzinfo=UTC),
    )
    session.add(stale_item)
    session.flush()
    late = book.account("Late", "brokerage")
    late.item_id = stale_item.item_id
    session.add(holding(late, book.stock, date(2025, 5, 30), 10, institution_value=2000))
    book.override(late, book.stock, "10")
    book.hold(book.taxable, book.anchor, 10, 2000, 1500)

    assert book.findings() == []


def test_open_lots_that_do_not_match_or_outlive_the_position(book: _Book) -> None:
    book.hold(book.taxable, book.stock, 15, 3000, 2500)
    book.lot(book.taxable, book.stock, "10")
    book.hold(book.roth, book.anchor, 10, 2000, 1500)
    book.lot(book.roth, book.stock, "10")

    found = {f.context["account_name"]: f for f in book.findings()}

    assert {f.category for f in found.values()} == {"stale_open_tax_lots"}
    assert found["Taxable"].context["reason"] == "quantity_changed"
    assert found["Taxable"].severity == "warning"
    assert found["Roth"].context["reason"] == "position_closed"
    assert found["Roth"].severity == "info"


def test_unknown_and_unconfirmed_account_tax_types(book: _Book) -> None:
    for name, subtype in (("Mystery", None), ("Individual", None), ("College", "529")):
        book.hold(book.account(name, subtype), book.stock, 10, 2000, 1500)
    book.account("Never valued", None)

    found = {f.context["account_name"]: (f.category, f.severity) for f in book.findings()}

    assert found == {
        "Mystery": ("account_tax_unknown", "warning"),
        "Individual": ("account_tax_low_confidence", "info"),
        "College": ("account_tax_unknown", "info"),
    }
    assert "Accounts page" in book.findings()[0].recommended_action

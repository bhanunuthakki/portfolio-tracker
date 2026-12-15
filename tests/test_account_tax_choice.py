"""The owner's tax type for an account: API, precedence, relink, and data quality."""

from __future__ import annotations

from datetime import date, timedelta
from decimal import Decimal

import pytest
from alembic import command
from alembic.config import Config
from sqlalchemy import create_engine, event, inspect
from sqlalchemy.orm import Session

from portfolio_tracker.config import get_settings
from portfolio_tracker.models import (
    Account,
    AccountTaxOverride,
    Base,
    HoldingSnapshot,
    Item,
    Security,
)
from portfolio_tracker.services.account_tax import (
    account_tax_treatments,
    clear_tax_choice,
    contradicted_tax_choices,
    resolve_tax_choices,
    set_tax_choice,
)
from portfolio_tracker.services.data_quality import (
    TAX_CHOICE_CONTRADICTED,
    build_report,
)

_DAY = date.today() - timedelta(days=1)


@pytest.fixture
def engine():
    """The shared fixture, with the foreign-key enforcement the live database has."""
    from sqlalchemy.pool import StaticPool

    eng = create_engine(
        "sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool
    )
    event.listen(eng, "connect", lambda conn, _: conn.execute("PRAGMA foreign_keys=ON"))
    Base.metadata.create_all(eng)
    yield eng
    eng.dispose()


def _link(
    session: Session,
    suffix: str,
    *,
    name: str = "Mystery Account",
    mask: str | None = "X-1234",
    institution: str = "Example Broker",
    subtype: str | None = None,
    active: bool = True,
) -> Account:
    item = Item(
        source="snaptrade",
        snaptrade_authorization_id=f"auth-{suffix}",
        institution_name=institution,
        is_data_active=active,
    )
    session.add(item)
    session.flush()
    account = Account(
        item_id=item.item_id,
        plaid_account_id=f"acct-{suffix}",
        name=name,
        type="investment",
        subtype=subtype,
        mask=mask,
    )
    session.add(account)
    session.commit()
    return account


def _unlink(session: Session, account: Account) -> None:
    session.delete(account.item)
    session.commit()


def _treatment(session: Session, account: Account) -> str:
    return account_tax_treatments(session)[account.account_id].treatment


def test_set_and_clear_reach_every_v1_surface(client, session: Session):
    account = _link(session, "a")
    security = Security(plaid_security_id="s", ticker="AAA", type="cs")
    session.add(security)
    session.flush()
    session.add(
        HoldingSnapshot(
            snapshot_date=_DAY,
            account_id=account.account_id,
            security_id=security.security_id,
            quantity=Decimal(1),
            institution_value=Decimal(100),
        )
    )
    session.commit()

    def reported() -> tuple[str, str, str, str]:
        data = client.get("/api/v1/accounts").json()
        [acct] = data["accounts"]
        warned = any(w["code"] == "UNKNOWN_TAX_TREATMENT" for w in data["meta"]["warnings"])
        assert warned is (acct["tax_treatment"] == "unknown")
        snapshot = client.get("/api/v1/portfolio-snapshot").json()
        positions = client.get("/api/v1/portfolio/positions").json()
        positioning = client.get("/api/v1/analytics/positioning").json()["positioning"]
        assert snapshot["by_tax_treatment"] == positions["by_tax_treatment"]
        return (
            acct["tax_treatment"],
            acct["tax_treatment_evidence"],
            positions["positions"][0]["accounts"][0]["tax_treatment"],
            positioning["by_account_type"][0]["label"],
        )

    assert reported() == ("unknown", "type:investment", "unknown", "Unknown")

    body = {"account_id": account.account_id, "tax_treatment": "roth"}
    saved = client.put("/api/overrides/tax-treatment", json=body)
    assert saved.status_code == 200
    assert saved.json()["survives_relink"] is True
    assert reported() == ("roth", "owner_choice:roth", "roth", "Retirement / tax-advantaged")
    assert [c["account_id"] for c in client.get("/api/overrides/tax-treatment").json()] == [
        account.account_id
    ]

    path = f"/api/overrides/tax-treatment/{account.account_id}"
    assert client.delete(path).status_code == 204
    assert client.delete(path).status_code == 404
    assert reported()[0] == "unknown"


@pytest.mark.parametrize(
    ("body", "status"),
    [
        pytest.param({"account_id": 999, "tax_treatment": "roth"}, 404, id="no_account"),
        pytest.param({"account_id": 1, "tax_treatment": "unknown"}, 422, id="unknown_is_no_choice"),
        pytest.param({"account_id": 1, "tax_treatment": "529"}, 422, id="not_a_five_way_value"),
    ],
)
def test_bad_choice_is_refused(client, session: Session, body: dict[str, object], status: int):
    _link(session, "a")
    assert client.put("/api/overrides/tax-treatment", json=body).status_code == status
    assert session.query(AccountTaxOverride).count() == 0


def test_choice_wins_over_an_explicit_subtype_and_is_reported(session: Session):
    account = _link(session, "a", subtype="brokerage")
    set_tax_choice(session, account, "pretax", None)

    assert _treatment(session, account) == "pretax"
    [finding] = [
        f
        for f in build_report(session).findings
        if f.category == TAX_CHOICE_CONTRADICTED
    ]
    assert finding.severity == "warning"
    assert finding.context["applied"] == "true"


def test_choice_that_replaces_a_name_guess_is_no_contradiction(session: Session):
    account = _link(session, "a", name="Individual ...000")
    set_tax_choice(session, account, "roth", None)
    assert _treatment(session, account) == "roth"
    assert contradicted_tax_choices(session) == []


def test_choice_survives_unlink_and_relink(session: Session):
    old = _link(session, "old")
    old_id = old.account_id
    set_tax_choice(session, old, "pretax", None)
    _unlink(session, old)
    assert session.query(AccountTaxOverride).one().account_id is None
    assert resolve_tax_choices(session) == {}

    # Another account first, so a reused row id cannot explain the match.
    stranger = _link(session, "stranger", mask="X-9999")
    new = _link(session, "new", name="Renamed Account")
    assert stranger.account_id == old_id != new.account_id

    assert _treatment(session, stranger) == "unknown"
    detail = account_tax_treatments(session)[new.account_id]
    assert (detail.treatment, detail.evidence) == (
        "pretax",
        "owner_choice:pretax (from an earlier link)",
    )

    # Editing the carried choice moves it to the new account; no second row.
    set_tax_choice(session, new, "roth", None)
    assert session.query(AccountTaxOverride).one().account_id == new.account_id
    assert _treatment(session, new) == "roth"


def test_choice_follows_a_second_link_when_the_old_link_is_retired(session: Session):
    set_tax_choice(session, _link(session, "old", active=False), "hsa", None)
    assert _treatment(session, _link(session, "new")) == "hsa"


@pytest.mark.parametrize(
    "new",
    [
        pytest.param({"institution": "Other Broker"}, id="other_institution"),
        pytest.param({"mask": "X-1235"}, id="other_number"),
        pytest.param({"mask": None}, id="no_number"),
    ],
)
def test_choice_does_not_reach_another_account(session: Session, new: dict[str, str | None]):
    old = _link(session, "old")
    set_tax_choice(session, old, "pretax", None)
    _unlink(session, old)
    assert _treatment(session, _link(session, "new", **new)) == "unknown"  # pyright: ignore[reportArgumentType]


def test_label_instead_of_a_number_is_not_an_identity(session: Session):
    """Two people can each have "Stock Account" at one broker."""
    old = _link(session, "old", mask="Stock Account")
    assert set_tax_choice(session, old, "pretax", None).survives_relink is False
    _unlink(session, old)
    assert _treatment(session, _link(session, "new", mask="Stock Account")) == "unknown"


def test_two_active_accounts_with_one_number_never_share_a_choice(session: Session):
    first = _link(session, "a")
    second = _link(session, "b")
    set_tax_choice(session, first, "pretax", None)
    assert _treatment(session, first) == "pretax"
    assert _treatment(session, second) == "unknown"
    set_tax_choice(session, second, "roth", None)
    assert (_treatment(session, first), _treatment(session, second)) == ("pretax", "roth")


def test_carried_choice_yields_to_an_explicit_subtype(session: Session):
    old = _link(session, "old")
    set_tax_choice(session, old, "taxable", None)
    _unlink(session, old)
    new = _link(session, "new", subtype="roth ira")

    assert _treatment(session, new) == "roth"
    [conflict] = contradicted_tax_choices(session)
    assert conflict.applied is False
    assert clear_tax_choice(session, new.account_id) is True
    assert contradicted_tax_choices(session) == []


def test_migration_up_and_down_keeps_existing_rows(tmp_path, monkeypatch: pytest.MonkeyPatch):
    url = f"sqlite:///{(tmp_path / 'disposable.db').as_posix()}"
    monkeypatch.setenv("DATABASE_URL", url)
    get_settings.cache_clear()
    config = Config("alembic.ini")
    try:
        command.upgrade(config, "0034")
        db = create_engine(url)
        with db.begin() as conn:
            conn.exec_driver_sql(
                "INSERT INTO items (item_id, source, is_data_active) VALUES (1, 'manual', 1)"
            )
            conn.exec_driver_sql(
                "INSERT INTO accounts (account_id, item_id, plaid_account_id, name, type, currency)"
                " VALUES (7, 1, 'a', 'Example', 'investment', 'USD')"
            )
        command.upgrade(config, "0035")
        with Session(db) as session:
            account = session.get(Account, 7)
            assert account is not None
            set_tax_choice(session, account, "taxable", None)
            assert _treatment(session, account) == "taxable"
        command.downgrade(config, "0034")
        assert "account_tax_overrides" not in inspect(db).get_table_names()
        with db.connect() as conn:
            assert conn.exec_driver_sql("SELECT name FROM accounts").scalar_one() == "Example"
        command.upgrade(config, "head")
        assert "account_tax_overrides" in inspect(db).get_table_names()
        db.dispose()
    finally:
        get_settings.cache_clear()

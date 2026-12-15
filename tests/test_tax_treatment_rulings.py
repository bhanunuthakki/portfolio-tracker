"""Owner-confirmed tax-treatment rulings, with synthetic accounts and values.

The live pattern: SnapTrade accounts named "Individual ...NNN" and "Equity
Awards" arrive with ``type="investment"`` and no subtype, so inference alone
returns ``unknown``.
"""

from __future__ import annotations

from datetime import date, timedelta
from decimal import Decimal

import pytest
from sqlalchemy.orm import Session

from portfolio_tracker.models import Account, HoldingSnapshot, Item, Security
from portfolio_tracker.services.data_quality import (
    OWNER_RULING_CONTRADICTED,
    _find_contradicted_owner_rulings,  # pyright: ignore[reportPrivateUsage]
)
from portfolio_tracker.services.owner_rulings import (
    account_tax_treatment,
    tax_treatment_ruling_contradictions,
)
from portfolio_tracker.services.positioning import TaxTreatment, account_tax_location

RULED_ID = 22
AWARDS_ID = 23
RULED_NAME = "Individual ...000"
AWARDS_NAME = "Equity Awards"
_DAY = date.today() - timedelta(days=1)


def _account(
    session: Session,
    account_id: int,
    name: str,
    *,
    institution: str = "Schwab",
    subtype: str | None = None,
    value: str = "1000",
) -> Account:
    item = Item(
        source="snaptrade",
        snaptrade_authorization_id=f"auth-{account_id}",
        institution_name=institution,
        is_data_active=True,
    )
    security = Security(plaid_security_id=f"s-{account_id}", ticker=f"T{account_id}", type="cs")
    session.add_all([item, security])
    session.flush()
    account = Account(
        account_id=account_id,
        item_id=item.item_id,
        plaid_account_id=f"a-{account_id}",
        name=name,
        type="investment",
        subtype=subtype,
    )
    session.add(account)
    session.flush()
    session.add(
        HoldingSnapshot(
            snapshot_date=_DAY,
            account_id=account_id,
            security_id=security.security_id,
            quantity=Decimal(10),
            institution_value=Decimal(value),
        )
    )
    session.commit()
    return account


@pytest.mark.parametrize(
    ("account_id", "name"),
    [
        pytest.param(RULED_ID, RULED_NAME, id="individual"),
        pytest.param(AWARDS_ID, AWARDS_NAME, id="equity_awards"),
    ],
)
def test_ruled_account_is_taxable_on_every_v1_surface(
    client, session: Session, account_id: int, name: str
):
    _account(session, account_id, name)

    data = client.get("/api/v1/accounts").json()
    [reported] = data["accounts"]
    assert reported["tax_treatment"] == "taxable"
    assert reported["tax_treatment_evidence"] == "owner_ruling:taxable (confirmed 2026-12-14)"
    assert reported["tax_treatment_confidence"] == "high"
    assert not [w for w in data["meta"]["warnings"] if w["code"] == "UNKNOWN_TAX_TREATMENT"]

    for path in ("/api/v1/portfolio-snapshot", "/api/v1/portfolio/positions"):
        book = client.get(path).json()
        assert Decimal(book["by_tax_treatment"]["taxable"]) == Decimal(1000)
        assert Decimal(book["by_tax_treatment"]["unknown"]) == 0
        assert book["positions"][0]["accounts"][0]["tax_treatment"] == "taxable"

    # The coarse Positioning cut agrees with the ruling.
    positioning = client.get("/api/v1/analytics/positioning").json()["positioning"]
    assert [b["label"] for b in positioning["by_account_type"]] == [TaxTreatment.TAXABLE.value]
    assert account_id not in tax_treatment_ruling_contradictions(session)


def test_the_same_name_on_an_unruled_account_stays_unknown_and_flagged(client, session: Session):
    individual = _account(session, 40, RULED_NAME)
    awards = _account(session, 41, AWARDS_NAME)
    assert account_tax_treatment(individual).treatment == "unknown"
    assert account_tax_treatment(awards).treatment == "unknown"
    assert account_tax_location(awards) is TaxTreatment.UNKNOWN

    data = client.get("/api/v1/accounts").json()
    assert {"account:40", "account:41"} == {
        w["scope"] for w in data["meta"]["warnings"] if w["code"] == "UNKNOWN_TAX_TREATMENT"
    }


@pytest.mark.parametrize(
    ("overrides", "treatment", "reason"),
    [
        pytest.param(
            {"name": "Individual 401(k)"}, "pretax", "provider_tax_treatment_differs", id="401k"
        ),
        pytest.param(
            {"name": RULED_NAME, "subtype": "roth ira"},
            "roth",
            "provider_tax_treatment_differs",
            id="roth_subtype",
        ),
        pytest.param(
            {"name": RULED_NAME, "institution": "Other Broker"},
            "unknown",
            "institution_mismatch",
            id="other_institution",
        ),
    ],
)
def test_contradicted_ruling_does_not_apply_and_is_reported(
    session: Session, overrides: dict[str, str], treatment: str, reason: str
):
    account = _account(session, RULED_ID, **overrides)

    assert account_tax_treatment(account).treatment == treatment
    assert tax_treatment_ruling_contradictions(session)[RULED_ID] == reason
    findings = _find_contradicted_owner_rulings(session, _DAY)
    assert (OWNER_RULING_CONTRADICTED, str(RULED_ID), reason) in {
        (f.category, f.context["account_id"], f.context["reason"]) for f in findings
    }


def test_agreeing_provider_evidence_keeps_the_ruling(session: Session):
    account = _account(session, RULED_ID, RULED_NAME, subtype="brokerage")
    assert account_tax_treatment(account).treatment == "taxable"
    assert RULED_ID not in tax_treatment_ruling_contradictions(session)


def test_missing_account_is_not_a_data_quality_finding(session: Session):
    assert tax_treatment_ruling_contradictions(session) == {
        RULED_ID: "account_missing",
        AWARDS_ID: "account_missing",
    }
    assert _find_contradicted_owner_rulings(session, _DAY) == []

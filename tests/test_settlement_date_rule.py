"""The one standing exception to fail-closed provider history: settled fee dates."""

from __future__ import annotations

import json
from dataclasses import replace
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from typing import Any

import pytest
from sqlalchemy import create_engine, func, select
from sqlalchemy.orm import Session

from portfolio_tracker import plaid_client
from portfolio_tracker.jobs import backfill
from portfolio_tracker.models import (
    Account,
    Base,
    CashFlowReconciliationDecision,
    CashFlowSourceAttestation,
    CashFlowSourceAttestationEventLink,
    CashFlowSourceEvent,
    InvestmentTransaction,
    Item,
    OperationRun,
    ProviderTransactionCorrectionReceipt,
    TransactionOverride,
)
from portfolio_tracker.plaid_client import (
    InvestmentsTransactionsResponse,
    PlaidAccount,
    PlaidInvestmentTransaction,
)
from portfolio_tracker.provider_delivery import build_provider_delivery_metadata
from portfolio_tracker.services import operations
from portfolio_tracker.services import provider_transaction_corrections as corrections
from portfolio_tracker.services.evidence import canonical_sha256
from portfolio_tracker.services.provider_transaction_provenance import (
    ProviderAccountTransactionCapture,
    ProviderTransactionConflictError,
    persist_provider_account_attestation,
)

_START = date(2026, 11, 9)
_TODAY = date(2026, 12, 14)
_REPORTED = date(2026, 12, 7)
_SETTLED = date(2026, 12, 8)


def _delivered(record_id: str = "fee-1", **changes: object) -> PlaidInvestmentTransaction:
    values: dict[str, object] = {
        "plaid_investment_transaction_id": record_id,
        "plaid_account_id": "plaid-account",
        "date": _SETTLED,
        "name": "fee - CASH MARGIN XFER USD",
        "quantity": Decimal("0"),
        "amount": Decimal("-12.34"),
        "price": Decimal("0"),
        "fees": Decimal("0"),
        "type": "fee",
        "subtype": "interest",
        "currency": "USD",
    }
    return PlaidInvestmentTransaction.model_validate(values | changes)


def _account(session: Session) -> Account:
    item = Item(source="plaid", plaid_item_id="item-1", plaid_access_token_encrypted="opaque-token")
    session.add(item)
    session.flush()
    account = Account(
        item_id=item.item_id,
        plaid_account_id="plaid-account",
        name="Brokerage",
        type="investment",
    )
    session.add(account)
    session.flush()
    return account


def _store(
    session: Session, account: Account, row: PlaidInvestmentTransaction, **changes: object
) -> InvestmentTransaction:
    """Store `row` as an earlier delivery, with `changes` as its earlier values."""
    values = row.model_dump(exclude={"plaid_account_id", "plaid_security_id"})
    stored = InvestmentTransaction(
        account_id=account.account_id, **(values | {"date": _REPORTED} | changes)
    )
    session.add(stored)
    session.flush()
    return stored


def _capture(
    account: Account, *rows: PlaidInvestmentTransaction, provider: str = "plaid"
) -> ProviderAccountTransactionCapture:
    source_format, parser_version = {
        "plaid": ("plaid_investment_transactions_api", "plaid_investment_tx.v1"),
        "snaptrade": ("snaptrade_account_activities_api", "snaptrade_account_activity.v3"),
    }[provider]
    return ProviderAccountTransactionCapture(
        account_id=account.account_id,
        provider_account_id="plaid-account",
        coverage_start=_START,
        coverage_end=_TODAY,
        delivery=build_provider_delivery_metadata(
            provider=provider,  # type: ignore[arg-type]
            source_format=source_format,
            parser_version=parser_version,
            requested_start_date=_START,
            requested_end_date=_TODAY,
            page_count=1,
            provider_reported_total=len(rows),
            record_ids=[row.plaid_investment_transaction_id for row in rows],
            normalized_records=[row.model_dump(mode="json") for row in rows],
        ),
        transactions=rows,
        security_ids_by_provider_id={},
        captured_at=datetime(2026, 12, 14, 13, 0, tzinfo=UTC),
    )


def _receipts(session: Session) -> list[dict[str, Any]]:
    runs = list(session.scalars(select(OperationRun)))
    assert {(run.operation, run.status) for run in runs} <= {
        ("provider_settlement_date_rule", "succeeded")
    }
    return [json.loads(run.receipt_json or "") for run in runs]


def _assert_refused(
    session: Session,
    capture: ProviderAccountTransactionCapture,
    *stored: InvestmentTransaction,
) -> None:
    before = [corrections._stored_payload(row) for row in stored]
    evidence = (
        CashFlowSourceAttestation,
        CashFlowSourceEvent,
        CashFlowSourceAttestationEventLink,
        CashFlowReconciliationDecision,
    )
    counts = [session.scalar(select(func.count()).select_from(table)) for table in evidence]
    with pytest.raises(ProviderTransactionConflictError) as error:
        persist_provider_account_attestation(session, capture)
    assert error.value.correction_plan is not None
    # Nothing half-written: the backfill commits the rest of the Item after this.
    assert not session.new and not session.dirty and not session.deleted
    assert [session.scalar(select(func.count()).select_from(table)) for table in evidence] == counts
    session.flush()
    for row in stored:
        session.refresh(row)
    assert [corrections._stored_payload(row) for row in stored] == before
    assert _receipts(session) == []


def test_settled_fee_date_moves_with_a_receipt_and_no_owner_approval(session: Session):
    account = _account(session)
    row = _delivered()
    stored = _store(session, account, row)
    before = corrections._stored_payload(stored)
    capture = _capture(account, row)

    result = persist_provider_account_attestation(session, capture)

    assert result.created and result.settlement_date_move_count == 1
    session.refresh(stored)
    assert corrections._stored_payload(stored) == before | {"date": _SETTLED.isoformat()}
    (receipt,) = _receipts(session)
    # The whole receipt: dates, identity, and hashes, but no amount or description.
    assert receipt == {
        "account_id": account.account_id,
        "delivery_record_set_sha256": capture.delivery.record_set_sha256,
        "moves": [
            {
                "provider_record_id": "fee-1",
                "reported_date": "2026-12-07",
                "settled_date": "2026-12-08",
                "before_payload_sha256": canonical_sha256(before),
                "after_payload_sha256": canonical_sha256(corrections._stored_payload(stored)),
            }
        ],
    }
    # The owner-approval receipt stays reserved for changes the owner approved.
    assert list(session.scalars(select(ProviderTransactionCorrectionReceipt))) == []

    repeated = persist_provider_account_attestation(session, capture)
    assert not repeated.created and repeated.settlement_date_move_count == 0
    assert len(_receipts(session)) == 1


@pytest.mark.parametrize("shift_days", [1, 5])
def test_rule_accepts_the_whole_settlement_window(session: Session, shift_days: int):
    account = _account(session)
    row = _delivered(date=_REPORTED + timedelta(days=shift_days))
    _store(session, account, row)
    result = persist_provider_account_attestation(session, _capture(account, row))
    assert result.settlement_date_move_count == 1


@pytest.mark.parametrize(
    ("delivered", "stored"),
    [
        pytest.param({}, {"amount": Decimal("-12.35")}, id="amount-changed"),
        pytest.param({}, {"quantity": Decimal("1")}, id="quantity-changed"),
        pytest.param({}, {"subtype": "miscellaneous fee"}, id="subtype-changed"),
        pytest.param({}, {"type": "cash"}, id="type-changed"),
        pytest.param({"name": "fee - Transfer In"}, {"name": "fee"}, id="meaning-changed"),
        pytest.param({"date": _REPORTED + timedelta(days=6)}, {}, id="shift-too-long"),
        pytest.param({"date": _REPORTED - timedelta(days=1)}, {}, id="moved-earlier"),
        pytest.param(
            {"date": date(2026, 12, 7)}, {"date": date(2026, 12, 6)}, id="reported-8-days-ago"
        ),
        pytest.param({"type": "buy", "subtype": "buy"}, {}, id="trade"),
        pytest.param({"type": "cash", "subtype": "deposit"}, {}, id="external-cash-flow"),
        pytest.param({"name": "fee - Transfer Out"}, {}, id="mislabeled-share-transfer"),
    ],
)
def test_rule_refuses_every_other_change(
    session: Session, delivered: dict[str, object], stored: dict[str, object]
):
    account = _account(session)
    row = _delivered(**delivered)
    existing = _store(session, account, row, **stored)
    _assert_refused(session, _capture(account, row), existing)


def test_rule_refuses_a_row_the_owner_classified(session: Session):
    account = _account(session)
    row = _delivered()
    existing = _store(session, account, row)
    session.add(
        TransactionOverride(plaid_investment_transaction_id="fee-1", classification="external_in")
    )
    session.flush()
    _assert_refused(session, _capture(account, row), existing)


def test_rule_refuses_a_row_that_a_decision_targets(session: Session):
    account = _account(session)
    row = _delivered()
    existing = _store(session, account, row)
    dividend = _delivered("dividend-1", type="cash", subtype="dividend")
    _store(session, account, dividend, date=_SETTLED)
    persist_provider_account_attestation(session, _capture(account, dividend))
    decision = session.scalars(select(CashFlowReconciliationDecision)).one()
    decision.target_transaction_id = "fee-1"
    session.flush()
    _assert_refused(session, _capture(account, row), existing)


def test_rule_covers_plaid_only(session: Session):
    account = _account(session)
    row = _delivered()
    existing = _store(session, account, row)
    _assert_refused(session, _capture(account, row, provider="snaptrade"), existing)


def test_one_uncovered_conflict_keeps_the_whole_capture_unchanged(session: Session):
    account = _account(session)
    settled, changed = _delivered("fee-1"), _delivered("fee-2")
    first = _store(session, account, settled)
    second = _store(session, account, changed, amount=Decimal("-99"))
    _assert_refused(session, _capture(account, settled, changed), first, second)


def test_equivalent_description_elsewhere_does_not_block_the_rule(session: Session):
    account = _account(session)
    settled = _delivered("fee-1")
    reworded = _delivered("fee-2", name="fee - reworded by provider")
    _store(session, account, settled)
    kept = _store(session, account, reworded, date=_SETTLED, name="fee - original wording")

    result = persist_provider_account_attestation(session, _capture(account, settled, reworded))

    assert result.settlement_date_move_count == 1
    assert result.preserved_description_count == 1
    assert kept.name == "fee - original wording"


def test_move_and_record_roll_back_together(session: Session):
    account = _account(session)
    row = _delivered()
    stored = _store(session, account, row)
    session.commit()
    persist_provider_account_attestation(session, _capture(account, row))
    assert stored.date == _SETTLED and len(_receipts(session)) == 1
    session.rollback()
    assert stored.date == _REPORTED
    assert _receipts(session) == []


def test_run_log_reader_returns_the_recorded_move(tmp_path: Path):
    database = tmp_path / "tracker.db"
    engine = create_engine(f"sqlite:///{database}")
    Base.metadata.create_all(engine)
    with Session(engine) as session:
        account = _account(session)
        row = _delivered()
        _store(session, account, row)
        persist_provider_account_attestation(session, _capture(account, row))
        run_id = session.scalars(select(OperationRun.run_id)).one()
        session.commit()
    engine.dispose()

    run = operations.get_run(database, run_id)

    assert run is not None and run.receipt is not None
    assert run.operation == "provider_settlement_date_rule"
    assert run.requested_at.utcoffset() == timedelta(0)
    assert len(run.receipt["moves"]) == 1


def test_rule_reads_the_capture_day_in_utc(session: Session):
    account = _account(session)
    row = _delivered()
    existing = _store(session, account, row)
    # 17:00 Pacific on December 14 is already December 15 UTC, eight days after the report.
    late = datetime.fromisoformat("2026-12-14T17:00:00-08:00")
    _assert_refused(session, replace(_capture(account, row), captured_at=late), existing)


def test_backfill_moves_the_date_and_still_stores_new_rows(
    session: Session, monkeypatch: pytest.MonkeyPatch
):
    account = _account(session)
    settled, new = _delivered("fee-1"), _delivered("fee-2")
    _store(session, account, settled)
    item = session.get(Item, account.item_id)
    assert item is not None
    capture = _capture(account, settled, new)
    response = InvestmentsTransactionsResponse(
        accounts=[PlaidAccount(plaid_account_id="plaid-account", name="B", type="investment")],
        securities=[],
        transactions=[settled, new],
        total_transactions=2,
        delivery=capture.delivery,
    )
    monkeypatch.setattr(backfill, "decrypt_token", lambda _value: "opaque")
    monkeypatch.setattr(plaid_client, "get_investment_transactions", lambda *_args: response)
    real_datetime = datetime

    class _Clock(datetime):
        @classmethod
        def now(cls, tz=None):  # type: ignore[override]
            return real_datetime(2026, 12, 14, 13, 0, tzinfo=tz)

    monkeypatch.setattr(backfill, "datetime", _Clock)

    receipt = backfill._backfill_item_with_delivery_receipt(session, item, _START, _TODAY)

    assert receipt is not None
    assert (receipt.rows_written, receipt.settlement_dates_moved) == (1, 1)
    result = backfill.BackfillRunResult(rows_written=1, item_receipts=(receipt, receipt))
    assert result.settlement_dates_moved == 2

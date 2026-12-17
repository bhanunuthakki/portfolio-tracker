from __future__ import annotations

import json
from datetime import date
from decimal import Decimal

import pytest
from sqlalchemy import create_engine, select
from sqlalchemy.orm import sessionmaker

from portfolio_tracker import plaid_client
from portfolio_tracker.jobs import backfill
from portfolio_tracker.jobs._helpers import ItemsIncompleteError
from portfolio_tracker.models import (
    Account,
    Base,
    CashFlowSourceAttestation,
    InvestmentTransaction,
    Item,
    OperationRun,
)
from portfolio_tracker.plaid_client import (
    InvestmentsTransactionsResponse,
    PlaidAccount,
    PlaidInvestmentTransaction,
)
from portfolio_tracker.provider_delivery import (
    ProviderPayloadError,
    build_provider_delivery_metadata,
)
from portfolio_tracker.services.provider_transaction_provenance import (
    ProviderTransactionConflictError,
)


def _transaction(account_id: str) -> PlaidInvestmentTransaction:
    return PlaidInvestmentTransaction(
        plaid_investment_transaction_id="provider-transaction-1",
        plaid_account_id=account_id,
        date=date(2025, 1, 2),
        amount=Decimal("25.00"),
        type="cash",
        subtype="deposit",
    )


def _response(
    accounts: list[PlaidAccount],
    transactions: list[PlaidInvestmentTransaction],
) -> InvestmentsTransactionsResponse:
    delivery = build_provider_delivery_metadata(
        provider="plaid",
        source_format="plaid_investment_transactions_api",
        parser_version="plaid_investment_tx.v1",
        requested_start_date=date(2025, 1, 1),
        requested_end_date=date(2025, 1, 31),
        page_count=1,
        provider_reported_total=len(transactions),
        record_ids=[row.plaid_investment_transaction_id for row in transactions],
        normalized_records=[row.model_dump(mode="json") for row in transactions],
    )
    return InvestmentsTransactionsResponse(
        accounts=accounts,
        securities=[],
        transactions=transactions,
        total_transactions=len(transactions),
        delivery=delivery,
    )


def _item(session) -> Item:
    item = Item(
        source="plaid",
        plaid_item_id="item-1",
        plaid_access_token_encrypted="opaque-encrypted-token",
    )
    session.add(item)
    session.flush()
    return item


def test_backfill_exposes_account_slices_of_count_verified_delivery(session, monkeypatch):
    item = _item(session)
    response = _response(
        [
            PlaidAccount(plaid_account_id="account-1", name="Brokerage", type="investment"),
            PlaidAccount(plaid_account_id="account-2", name="IRA", type="investment"),
        ],
        [_transaction("account-1")],
    )
    monkeypatch.setattr(backfill, "decrypt_token", lambda _value: "opaque-access-token")
    monkeypatch.setattr(plaid_client, "get_investment_transactions", lambda *_args: response)

    receipt = backfill._backfill_item_with_delivery_receipt(
        session, item, date(2025, 1, 1), date(2025, 1, 31)
    )

    assert receipt is not None
    assert receipt.item_id == item.item_id
    assert receipt.rows_written == 1
    assert receipt.delivery.fetched_count == 1
    assert [row.source_row_count for row in receipt.accounts] == [1, 0]
    assert all(len(row.record_set_sha256) == 64 for row in receipt.accounts)


def test_backfill_fails_instead_of_skipping_transaction_with_unmapped_account(session, monkeypatch):
    item = _item(session)
    response = _response(
        [PlaidAccount(plaid_account_id="account-1", name="Checking", type="depository")],
        [_transaction("account-1")],
    )
    monkeypatch.setattr(backfill, "decrypt_token", lambda _value: "opaque-access-token")
    monkeypatch.setattr(plaid_client, "get_investment_transactions", lambda *_args: response)

    with pytest.raises(ProviderPayloadError):
        backfill._backfill_item_with_delivery_receipt(
            session, item, date(2025, 1, 1), date(2025, 1, 31)
        )


def _isolated_run(monkeypatch, tmp_path, outcomes):
    """Run three linked Items whose provider calls return or raise `outcomes`."""
    engine = create_engine(f"sqlite:///{tmp_path / 'tracker.db'}")
    Base.metadata.create_all(engine)
    factory = sessionmaker(bind=engine, autoflush=False)
    with factory() as session:
        for name in outcomes:
            session.add(Item(source="plaid", plaid_item_id=name, plaid_access_token_encrypted=name))
        session.commit()
    calls: list[str] = []

    def provider(token, *_dates):
        calls.append(token)
        outcome = outcomes[token]
        if isinstance(outcome, Exception):
            raise outcome
        return outcome

    monkeypatch.setattr(backfill, "SessionLocal", factory)
    monkeypatch.setattr(backfill, "decrypt_token", lambda value: value)
    monkeypatch.setattr(plaid_client, "get_investment_transactions", provider)
    return factory, calls


def _item_response(name: str, **changes) -> InvestmentsTransactionsResponse:
    row = _transaction(name).model_copy(
        update={"plaid_investment_transaction_id": f"tx-{name}"} | changes
    )
    return _response(
        [PlaidAccount(plaid_account_id=name, name="Brokerage", type="investment")], [row]
    )


def _run():
    return backfill.run_with_delivery_receipts(date(2025, 1, 1), date(2025, 1, 31))


def _stored(factory) -> dict[str, Decimal]:
    with factory() as session:
        return {
            row.plaid_investment_transaction_id: Decimal(row.amount)
            for row in session.scalars(select(InvestmentTransaction))
        }


def test_conflict_on_one_item_does_not_block_the_others(monkeypatch, tmp_path):
    outcomes: dict[str, object] = {"a": _item_response("a")}
    factory, calls = _isolated_run(monkeypatch, tmp_path, outcomes)
    _run()
    with factory() as session:
        session.add_all(
            Item(source="plaid", plaid_item_id=name, plaid_access_token_encrypted=name)
            for name in ("b", "c")
        )
        session.commit()
    # The first Item now delivers a changed amount plus a new row.
    changed = _item_response("a", amount=Decimal("99"))
    new_row = changed.transactions[0].model_copy(
        update={"plaid_investment_transaction_id": "tx-a-new"}
    )
    outcomes |= {
        "a": _response(changed.accounts, [changed.transactions[0], new_row]),
        "b": _item_response("b"),
        "c": _item_response("c"),
    }
    calls.clear()

    with pytest.raises(backfill.BackfillIncompleteError) as error:
        _run()

    assert calls == ["a", "b", "c"]
    (failure,) = error.value.failures
    assert failure.item_id == 1
    assert isinstance(failure.error, ProviderTransactionConflictError)
    assert failure.error.correction_plan is not None
    assert error.value.result.rows_written == 3
    assert len(error.value.result.item_receipts) == 3
    # The conflicting Item keeps its old row and still stores its new row.
    assert _stored(factory) == {
        "tx-a": Decimal("25"),
        "tx-a-new": Decimal("99"),
        "tx-b": Decimal("25"),
        "tx-c": Decimal("25"),
    }
    assert "tx-a" not in str(error.value) and "99" not in str(error.value)


def _attested_accounts(factory) -> list[str]:
    with factory() as session:
        return sorted(
            session.scalars(
                select(Account.plaid_account_id).join(
                    CashFlowSourceAttestation,
                    CashFlowSourceAttestation.account_id == Account.account_id,
                )
            )
        )


def test_changed_old_row_keeps_the_new_rows_and_other_attestations(monkeypatch, tmp_path):
    accounts = [
        PlaidAccount(plaid_account_id=name, name="Brokerage", type="investment")
        for name in ("a", "b")
    ]
    old = _item_response("a").transactions[0]
    outcomes: dict[str, object] = {"item": _response(accounts, [old])}
    factory, _calls = _isolated_run(monkeypatch, tmp_path, outcomes)
    _run()
    assert _attested_accounts(factory) == ["a", "b"]
    # Account "a" now delivers its old row changed, plus a new row; "b" has a new row.
    changed = old.model_copy(update={"amount": Decimal("99")})
    new_a = old.model_copy(update={"plaid_investment_transaction_id": "tx-a-new"})
    new_b = _item_response("b").transactions[0]
    outcomes["item"] = _response(accounts, [changed, new_a, new_b])

    with pytest.raises(backfill.BackfillIncompleteError) as error:
        _run()

    (failure,) = error.value.failures
    assert isinstance(failure.error, ProviderTransactionConflictError)
    assert failure.error.correction_plan is not None
    (receipt,) = error.value.result.item_receipts
    assert receipt.rows_written == 2
    assert _stored(factory) == {
        "tx-a": Decimal("25"),
        "tx-a-new": Decimal("25"),
        "tx-b": Decimal("25"),
    }
    # "b" gets the new run's attestation; "a" keeps only the first run's.
    assert _attested_accounts(factory) == ["a", "b", "b"]
    assert [row.source_row_count for row in receipt.accounts] == [1]


def test_conflict_without_a_plan_still_rolls_back_the_item(monkeypatch, tmp_path):
    outcomes: dict[str, object] = {"a": _item_response("a")}
    factory, _calls = _isolated_run(monkeypatch, tmp_path, outcomes)
    new_row = (
        _item_response("a")
        .transactions[0]
        .model_copy(update={"plaid_investment_transaction_id": "tx-a-new"})
    )
    outcomes["a"] = _response(_item_response("a").accounts, [new_row])
    drifted = ProviderTransactionConflictError("stored provider attestation has drifted")

    def refuse(*_args: object, **_kwargs: object) -> object:
        raise drifted

    monkeypatch.setattr(
        backfill, "persist_provider_account_attestation_with_correction_approvals", refuse
    )

    with pytest.raises(backfill.BackfillIncompleteError) as error:
        _run()

    assert [failure.error for failure in error.value.failures] == [drifted]
    assert _stored(factory) == {}


def test_provider_error_on_one_item_does_not_block_the_others(monkeypatch, tmp_path):
    login_required = RuntimeError("ITEM_LOGIN_REQUIRED")
    factory, calls = _isolated_run(
        monkeypatch,
        tmp_path,
        {"a": _item_response("a"), "b": login_required, "c": _item_response("c")},
    )

    with pytest.raises(backfill.BackfillIncompleteError) as error:
        _run()

    assert calls == ["a", "b", "c"]
    assert [failure.error for failure in error.value.failures] == [login_required]
    assert set(_stored(factory)) == {"tx-a", "tx-c"}


def test_every_failed_item_is_reported(monkeypatch, tmp_path):
    factory, _calls = _isolated_run(
        monkeypatch, tmp_path, {name: RuntimeError(name) for name in ("a", "b")}
    )
    with pytest.raises(backfill.BackfillIncompleteError, match=r"item\(s\) 1, 2$") as error:
        _run()
    assert len(error.value.failures) == 2
    assert error.value.result.item_receipts == ()
    assert _stored(factory) == {}


def test_run_without_failures_returns_the_result(monkeypatch, tmp_path):
    factory, _calls = _isolated_run(
        monkeypatch, tmp_path, {name: _item_response(name) for name in ("a", "b")}
    )
    assert _run().rows_written == 2
    assert set(_stored(factory)) == {"tx-a", "tx-b"}


def _withdrawal_receipts(factory) -> list[dict[str, object]]:
    with factory() as session:
        return [
            json.loads(receipt or "")
            for receipt in session.scalars(
                select(OperationRun.receipt_json)
                .where(OperationRun.operation == "plaid_withdrawn_transactions")
                .order_by(OperationRun.requested_at)
            )
        ]


def test_withdrawn_rows_are_recorded_once_and_again_when_the_set_changes(monkeypatch, tmp_path):
    accounts = _item_response("a").accounts
    kept, dropped, later = (
        _transaction("a").model_copy(
            update={"plaid_investment_transaction_id": record_id, "date": date(2025, 1, day)}
        )
        for record_id, day in (("tx-kept", 10), ("tx-dropped", 11), ("tx-later", 12))
    )
    at_old_edge = kept.model_copy(
        update={"plaid_investment_transaction_id": "tx-old-edge", "date": date(2025, 1, 3)}
    )
    outcomes: dict[str, object] = {
        "a": _response(accounts, [kept, dropped, later, at_old_edge]),
        "b": _item_response("b"),
    }
    factory, _calls = _isolated_run(monkeypatch, tmp_path, outcomes)
    _run()
    with factory() as session:
        account_id = session.scalars(
            select(Account.account_id).where(Account.plaid_account_id == "a")
        ).one()
        manual = _transaction("a").model_dump(exclude={"plaid_account_id", "plaid_security_id"})
        manual |= {"plaid_investment_transaction_id": "manual-1", "date": date(2025, 1, 15)}
        session.add(InvestmentTransaction(account_id=account_id, origin="manual", **manual))
        session.commit()
    stored = _stored(factory)
    # Plaid now leaves out one row, a row at the retention edge, and the manual row.
    outcomes["a"] = _response(accounts, [kept, later])

    first = backfill.check_withdrawn_transactions(date(2025, 1, 31))
    repeated = backfill.check_withdrawn_transactions(date(2025, 1, 31))
    outcomes["a"] = _response(accounts, [kept])
    changed = backfill.check_withdrawn_transactions(date(2025, 1, 31))

    assert first == backfill.WithdrawalCheckResult(2, 1, 1)
    assert repeated == backfill.WithdrawalCheckResult(2, 1, 0)
    assert changed == backfill.WithdrawalCheckResult(2, 2, 1)
    # Record IDs only, no amounts; one record per change of the set.
    assert _withdrawal_receipts(factory) == [
        {"item_id": 1, "withdrawn": {str(account_id): ["tx-dropped"]}},
        {"item_id": 1, "withdrawn": {str(account_id): ["tx-dropped", "tx-later"]}},
    ]
    assert _stored(factory) == stored


def test_withdrawal_check_failure_on_one_item_keeps_the_others(monkeypatch, tmp_path):
    outcomes: dict[str, object] = {"a": _item_response("a", date=date(2025, 1, 10))}
    factory, _calls = _isolated_run(monkeypatch, tmp_path, outcomes)
    _run()
    with factory() as session:
        session.add(Item(source="plaid", plaid_item_id="b", plaid_access_token_encrypted="b"))
        session.commit()
    outcomes["a"] = _response(_item_response("a").accounts, [])
    outcomes["b"] = _response(
        _item_response("b").accounts, _item_response("b").transactions
    ).model_copy(update={"delivery": None})

    with pytest.raises(ItemsIncompleteError, match=r"withdrawal check failed for item\(s\) 2$"):
        backfill.check_withdrawn_transactions(date(2025, 1, 31))

    assert len(_withdrawal_receipts(factory)) == 1
    assert set(_stored(factory)) == {"tx-a"}

"""24-month investment-transaction backfill for Plaid-sourced Items.

Pulls every transaction Plaid will give us per Item and stores them. The
performance service later uses these (combined with `prices`) to reconstruct
historical portfolio value. Fully idempotent — `INSERT OR IGNORE` semantics
via SQLAlchemy upsert on the natural primary key.

SnapTrade-sourced Items are skipped here — their transactions are written
inline by the SnapTrade sync flow (`/api/snaptrade/sync`), which uses
SnapTrade's own `get_account_activities` (often longer history than Plaid).

Each Item is one transaction. A failed Item rolls back alone, the other Items
commit, and the run then raises `BackfillIncompleteError`. One exception: when a
stored row differs from its delivered row (a conflict with a correction plan),
the stored row stays unchanged and that account gets no attestation, but the
Item's new rows and its other accounts' attestations commit. The run still
reports the conflict as a failed Item.

`check_withdrawn_transactions` is separate and read-only for transactions: it
asks for each Item's full retention range and records stored rows that Plaid no
longer delivers (`services/provider_withdrawals.py`).

Run manually:
    python -m portfolio_tracker.jobs.backfill
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from portfolio_tracker import plaid_client
from portfolio_tracker.crypto import decrypt_token
from portfolio_tracker.db import (
    SessionLocal,
    prepare_immediate_write,
    release_clean_read_transaction,
)
from portfolio_tracker.jobs._helpers import (
    INVESTMENT_ACCOUNT_TYPES,
    ItemFailure,
    ItemsIncompleteError,
    is_investment_account,
    run_each_plaid_item,
    upsert_account,
    upsert_security,
)
from portfolio_tracker.models import (
    Account,
    CashFlowSourceAttestation,
    CashFlowSourceType,
    InvestmentTransaction,
    Item,
)
from portfolio_tracker.provider_delivery import (
    ProviderDeliveryMetadata,
    ProviderPayloadError,
    canonical_normalized_record_set_sha256,
)
from portfolio_tracker.services.capture_store import record_transactions_capture_and_diff
from portfolio_tracker.services.provider_transaction_corrections import (
    ProviderTransactionCorrectionApproval,
)
from portfolio_tracker.services.provider_transaction_provenance import (
    ProviderAccountTransactionCapture,
    ProviderTransactionConflictError,
    persist_provider_account_attestation_with_correction_approvals,
)
from portfolio_tracker.services.provider_withdrawals import (
    record_withdrawn_record_ids,
    withdrawn_record_ids,
)

PLAID_INVESTMENT_TX_RETENTION_DAYS = 730  # 24 months
_ADAPTIVE_ROLLING_WINDOW_DAYS = 35
_ADAPTIVE_OVERLAP_DAYS = 14
_ADAPTIVE_MAX_COVERAGE_LAG_DAYS = 30
_IN_CLAUSE_CHUNK = 900


def _existing_transaction_ids(session: Session, tx_ids: Sequence[str]) -> set[str]:
    unique_ids = list(dict.fromkeys(tx_ids))
    if not unique_ids:
        return set()
    existing: set[str] = set()
    for idx in range(0, len(unique_ids), _IN_CLAUSE_CHUNK):
        chunk = unique_ids[idx : idx + _IN_CLAUSE_CHUNK]
        existing.update(
            session.scalars(
                select(InvestmentTransaction.plaid_investment_transaction_id).where(
                    InvestmentTransaction.plaid_investment_transaction_id.in_(chunk)
                )
            )
        )
    return existing


def _adaptive_item_start_date(session: Session, item_id: int, end_date: date) -> date:
    """Use a 35-day rolling window when every account on the item has recent coverage.

    Falls back to the full 730-day Plaid retention window on cold items,
    unattested accounts, or coverage lags beyond 30 days.
    """
    full_start = end_date - timedelta(days=PLAID_INVESTMENT_TX_RETENTION_DAYS)
    account_ids = list(
        session.scalars(
            select(Account.account_id).where(
                Account.item_id == item_id,
                Account.type.in_(INVESTMENT_ACCOUNT_TYPES),
            )
        )
    )
    if not account_ids:
        return full_start
    coverage_rows = session.execute(
        select(
            CashFlowSourceAttestation.account_id,
            func.max(CashFlowSourceAttestation.coverage_end),
        )
        .where(
            CashFlowSourceAttestation.account_id.in_(account_ids),
            CashFlowSourceAttestation.source_type == CashFlowSourceType.PROVIDER_API.value,
            CashFlowSourceAttestation.approved_at.is_not(None),
            CashFlowSourceAttestation.superseded_at.is_(None),
        )
        .group_by(CashFlowSourceAttestation.account_id)
    ).all()
    if len(coverage_rows) < len(account_ids):
        return full_start
    earliest_covered_end = min(covered_end for _, covered_end in coverage_rows)
    if earliest_covered_end < end_date - timedelta(days=_ADAPTIVE_MAX_COVERAGE_LAG_DAYS):
        return full_start
    rolling_start = min(
        earliest_covered_end - timedelta(days=_ADAPTIVE_OVERLAP_DAYS),
        end_date - timedelta(days=_ADAPTIVE_ROLLING_WINDOW_DAYS),
    )
    return max(full_start, rolling_start)


@dataclass(frozen=True)
class BackfillAccountDeliveryReceipt:
    """An account-local slice of a count-verified provider delivery."""

    account_id: int
    source_row_count: int
    record_set_sha256: str


@dataclass(frozen=True)
class BackfillItemDeliveryReceipt:
    """Non-sensitive evidence retained by callers that need to attest a run."""

    item_id: int
    rows_written: int
    delivery: ProviderDeliveryMetadata
    accounts: tuple[BackfillAccountDeliveryReceipt, ...]
    settlement_dates_moved: int = 0
    # Accounts left unattested because a stored row differs. Each plan is private.
    conflicts: tuple[ProviderTransactionConflictError, ...] = ()


@dataclass(frozen=True)
class BackfillRunResult:
    rows_written: int
    item_receipts: tuple[BackfillItemDeliveryReceipt, ...]

    @property
    def settlement_dates_moved(self) -> int:
        return sum(receipt.settlement_dates_moved for receipt in self.item_receipts)


class BackfillIncompleteError(ItemsIncompleteError):
    """Some Items failed. `result` holds what the other Items committed.

    A conflict keeps its private correction plan on `failure.error.correction_plan`.
    """

    def __init__(self, result: BackfillRunResult, failures: tuple[ItemFailure, ...]) -> None:
        self.result = result
        super().__init__("backfill", failures)


def run_with_delivery_receipts(
    start_date: date | None = None,
    end_date: date | None = None,
    *,
    transaction_correction_approvals: Mapping[str, ProviderTransactionCorrectionApproval]
    | None = None,
) -> BackfillRunResult:
    """Backfill and return count/digest receipts without private transaction values.

    Raises `BackfillIncompleteError` after the last Item when any Item failed.
    """
    run_end = end_date if end_date is not None else date.today()

    with SessionLocal() as session:
        delivered, failures = run_each_plaid_item(
            session,
            lambda item: _backfill_item_with_delivery_receipt(
                session,
                item,
                start_date
                if start_date is not None
                else _adaptive_item_start_date(session, item.item_id, run_end),
                run_end,
                transaction_correction_approvals=transaction_correction_approvals,
            ),
        )
    receipts = tuple(receipt for receipt in delivered if receipt is not None)
    result = BackfillRunResult(
        rows_written=sum(receipt.rows_written for receipt in receipts), item_receipts=receipts
    )
    failures = tuple(
        sorted(
            (
                *failures,
                *(ItemFailure(r.item_id, error) for r in receipts for error in r.conflicts),
            ),
            key=lambda failure: failure.item_id,
        )
    )
    if failures:
        raise BackfillIncompleteError(result, failures) from failures[0].error
    return result


def _backfill_item_with_delivery_receipt(
    session: Session,
    item: Item,
    start_date: date,
    end_date: date,
    *,
    transaction_correction_approvals: Mapping[str, ProviderTransactionCorrectionApproval]
    | None = None,
) -> BackfillItemDeliveryReceipt | None:
    if item.plaid_access_token_encrypted is None:
        return None
    item_id = item.item_id
    access_token = decrypt_token(item.plaid_access_token_encrypted)
    release_clean_read_transaction(session)
    response = plaid_client.get_investment_transactions(access_token, start_date, end_date)
    captured_at = datetime.now(UTC)
    if response.delivery is None or not response.delivery.is_complete:
        raise ProviderPayloadError("Plaid backfill response is missing a complete delivery receipt")
    prepare_immediate_write(session)
    item = session.get_one(Item, item_id)

    plaid_account_to_id: dict[str, int] = {}
    for plaid_account in response.accounts:
        if not is_investment_account(plaid_account):
            continue
        account = upsert_account(session, item.item_id, plaid_account)
        plaid_account_to_id[plaid_account.plaid_account_id] = account.account_id

    plaid_security_to_id: dict[str, int] = {}
    for plaid_security in response.securities:
        security = upsert_security(session, plaid_security)
        plaid_security_to_id[plaid_security.plaid_security_id] = security.security_id

    existing_tx_ids = _existing_transaction_ids(
        session, [tx.plaid_investment_transaction_id for tx in response.transactions]
    )
    txs_by_provider_account: dict[str, list[plaid_client.PlaidInvestmentTransaction]] = {
        provider_account_id: [] for provider_account_id in plaid_account_to_id
    }
    new_txs: list[InvestmentTransaction] = []
    seen_new_ids: set[str] = set()
    for tx in response.transactions:
        account_id = plaid_account_to_id.get(tx.plaid_account_id)
        if account_id is None:
            raise ProviderPayloadError(
                "Plaid transaction references an account outside the validated account set"
            )
        security_id = (
            plaid_security_to_id.get(tx.plaid_security_id)
            if tx.plaid_security_id is not None
            else None
        )
        if tx.plaid_security_id is not None and security_id is None:
            raise ProviderPayloadError(
                "Plaid transaction references a security outside the validated security set"
            )
        txs_by_provider_account[tx.plaid_account_id].append(tx)
        tx_id = tx.plaid_investment_transaction_id
        if tx_id in existing_tx_ids or tx_id in seen_new_ids:
            continue
        seen_new_ids.add(tx_id)
        new_txs.append(
            InvestmentTransaction(
                plaid_investment_transaction_id=tx_id,
                account_id=account_id,
                security_id=security_id,
                date=tx.date,
                name=tx.name,
                quantity=tx.quantity,
                amount=tx.amount,
                price=tx.price,
                fees=tx.fees,
                type=tx.type,
                subtype=tx.subtype,
                currency=tx.currency,
            )
        )
    if new_txs:
        session.add_all(new_txs)
    rows_written = len(new_txs)

    # The provenance writer flushes the normalized transaction parents before
    # inserting FK-dependent Source events and decisions. This is required in
    # production because SessionLocal has autoflush disabled.
    account_receipts: list[BackfillAccountDeliveryReceipt] = []
    conflicts: list[ProviderTransactionConflictError] = []
    settlement_dates_moved = 0
    for provider_account_id, account_id in sorted(plaid_account_to_id.items()):
        account_transactions = txs_by_provider_account[provider_account_id]
        record_transactions_capture_and_diff(
            session,
            provider="plaid",
            account_id=account_id,
            provider_account_id=provider_account_id,
            window_start=start_date,
            window_end=end_date,
            captured_at=captured_at,
            transactions=account_transactions,
            reported_total=len(account_transactions),
            is_complete=True,
        )
        try:
            written = persist_provider_account_attestation_with_correction_approvals(
                session,
                ProviderAccountTransactionCapture(
                    account_id=account_id,
                    provider_account_id=provider_account_id,
                    coverage_start=start_date,
                    coverage_end=end_date,
                    delivery=response.delivery,
                    transactions=tuple(account_transactions),
                    security_ids_by_provider_id=plaid_security_to_id,
                    captured_at=captured_at,
                ),
                transaction_correction_approvals,
            )
        except ProviderTransactionConflictError as error:
            # A plan is raised before the writer changes anything for this account.
            if error.correction_plan is None:
                raise
            conflicts.append(error)
            continue
        settlement_dates_moved += written.settlement_date_move_count
        account_receipts.append(
            BackfillAccountDeliveryReceipt(
                account_id=account_id,
                source_row_count=len(account_transactions),
                record_set_sha256=canonical_normalized_record_set_sha256(
                    [tx.model_dump(mode="json") for tx in account_transactions]
                ),
            )
        )
    return BackfillItemDeliveryReceipt(
        item_id=item.item_id,
        rows_written=rows_written,
        delivery=response.delivery,
        accounts=tuple(account_receipts),
        settlement_dates_moved=settlement_dates_moved,
        conflicts=tuple(conflicts),
    )


@dataclass(frozen=True)
class WithdrawalCheckResult:
    items_checked: int
    withdrawn_rows: int
    items_changed: int


def check_withdrawn_transactions(end_date: date) -> WithdrawalCheckResult:
    """Compare stored rows with each Item's full retention range. Writes no transaction.

    Raises `ItemsIncompleteError` after the last Item when any Item failed.
    """
    start_date = end_date - timedelta(days=PLAID_INVESTMENT_TX_RETENTION_DAYS)

    def check(session: Session, item: Item) -> tuple[int, bool] | None:
        if item.plaid_access_token_encrypted is None:
            return None
        response = plaid_client.get_investment_transactions(
            decrypt_token(item.plaid_access_token_encrypted), start_date, end_date
        )
        withdrawn = withdrawn_record_ids(session, item.item_id, response)
        changed = record_withdrawn_record_ids(session, item.item_id, withdrawn)
        return sum(len(ids) for ids in withdrawn.values()), changed

    with SessionLocal() as session:
        checked, failures = run_each_plaid_item(session, lambda item: check(session, item))
    if failures:
        raise ItemsIncompleteError("withdrawal check", failures) from failures[0].error
    results = [result for result in checked if result is not None]
    return WithdrawalCheckResult(
        items_checked=len(results),
        withdrawn_rows=sum(rows for rows, _ in results),
        items_changed=sum(changed for _, changed in results),
    )


if __name__ == "__main__":
    written = run_with_delivery_receipts().rows_written
    print(f"backfill complete: {written} new transactions stored")

"""24-month investment-transaction backfill for Plaid-sourced Items.

Pulls every transaction Plaid will give us per Item and stores them. The
performance service later uses these (combined with `prices`) to reconstruct
historical portfolio value. Fully idempotent — `INSERT OR IGNORE` semantics
via SQLAlchemy upsert on the natural primary key.

SnapTrade-sourced Items are skipped here — their transactions are written
inline by the SnapTrade sync flow (`/api/snaptrade/sync`), which uses
SnapTrade's own `get_account_activities` (often longer history than Plaid).

Each Item is one transaction. A failed Item rolls back alone, the other Items
commit, and the run then raises `BackfillIncompleteError`.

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
from portfolio_tracker.db import SessionLocal
from portfolio_tracker.jobs._helpers import (
    INVESTMENT_ACCOUNT_TYPES,
    is_investment_account,
    upsert_account,
    upsert_security,
)
from portfolio_tracker.models import (
    Account,
    CashFlowSourceAttestation,
    InvestmentTransaction,
    Item,
    ItemSource,
)
from portfolio_tracker.provider_delivery import (
    ProviderDeliveryMetadata,
    ProviderPayloadError,
    canonical_normalized_record_set_sha256,
)
from portfolio_tracker.services.provider_transaction_corrections import (
    ProviderTransactionCorrectionApproval,
)
from portfolio_tracker.services.provider_transaction_provenance import (
    ProviderAccountTransactionCapture,
    persist_provider_account_attestation_with_correction_approvals,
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


@dataclass(frozen=True)
class BackfillRunResult:
    rows_written: int
    item_receipts: tuple[BackfillItemDeliveryReceipt, ...]

    @property
    def settlement_dates_moved(self) -> int:
        return sum(receipt.settlement_dates_moved for receipt in self.item_receipts)


@dataclass(frozen=True)
class BackfillItemFailure:
    item_id: int
    error: Exception


class BackfillIncompleteError(RuntimeError):
    """Some Items failed. `result` holds what the other Items committed.

    The message names Items only. A conflict keeps its private correction plan on
    `failure.error.correction_plan`.
    """

    def __init__(
        self, result: BackfillRunResult, failures: tuple[BackfillItemFailure, ...]
    ) -> None:
        self.result = result
        self.failures = failures
        super().__init__(
            "backfill failed for item(s) " + ", ".join(str(failure.item_id) for failure in failures)
        )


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
    if end_date is None:
        end_date = date.today()

    rows_written = 0
    receipts: list[BackfillItemDeliveryReceipt] = []
    failures: list[BackfillItemFailure] = []
    with SessionLocal() as session:
        item_ids = session.scalars(
            select(Item.item_id).where(Item.source == ItemSource.PLAID.value).order_by(Item.item_id)
        ).all()
        for item_id in item_ids:
            try:
                item = session.get_one(Item, item_id)
                receipt = _backfill_item_with_delivery_receipt(
                    session,
                    item,
                    start_date
                    if start_date is not None
                    else _adaptive_item_start_date(session, item_id, end_date),
                    end_date,
                    transaction_correction_approvals=transaction_correction_approvals,
                )
                session.commit()
            except Exception as exc:
                session.rollback()
                failures.append(BackfillItemFailure(item_id, exc))
                continue
            if receipt is not None:
                receipts.append(receipt)
                rows_written += receipt.rows_written
    result = BackfillRunResult(rows_written=rows_written, item_receipts=tuple(receipts))
    if failures:
        raise BackfillIncompleteError(result, tuple(failures)) from failures[0].error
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
    access_token = decrypt_token(item.plaid_access_token_encrypted)
    response = plaid_client.get_investment_transactions(access_token, start_date, end_date)
    captured_at = datetime.now(UTC)
    if response.delivery is None or not response.delivery.is_complete:
        raise ProviderPayloadError("Plaid backfill response is missing a complete delivery receipt")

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
    settlement_dates_moved = 0
    for provider_account_id, account_id in sorted(plaid_account_to_id.items()):
        account_transactions = txs_by_provider_account[provider_account_id]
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
    )


if __name__ == "__main__":
    written = run_with_delivery_receipts().rows_written
    print(f"backfill complete: {written} new transactions stored")

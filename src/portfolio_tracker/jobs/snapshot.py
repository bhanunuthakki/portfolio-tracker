"""Daily holdings snapshotter for Plaid-sourced Items.

Pulls /investments/holdings/get for every Plaid Item, writes one row per
(account, security) into `holdings_snapshots`. Idempotent per snapshot_date:
re-running the job for the same day overwrites rows rather than duplicating.

SnapTrade-sourced Items are skipped here — their snapshot is written
inline by the SnapTrade sync flow (`/api/snaptrade/sync`).

Each Item is one transaction. A failed Item rolls back alone, the other Items
commit, and the run then raises `SnapshotIncompleteError`. The daily-value cache
gets no row for a day on which an account is missing.

Run manually:
    python -m portfolio_tracker.jobs.snapshot
"""

from __future__ import annotations

from datetime import UTC, date, datetime
from decimal import Decimal

from sqlalchemy import delete
from sqlalchemy.orm import Session

from portfolio_tracker import plaid_client
from portfolio_tracker.crypto import decrypt_token
from portfolio_tracker.db import (
    SessionLocal,
    prepare_immediate_write,
    release_clean_read_transaction,
)
from portfolio_tracker.jobs._helpers import (
    ItemFailure,
    ItemsIncompleteError,
    is_investment_account,
    run_each_plaid_item,
    upsert_account,
    upsert_security,
)
from portfolio_tracker.models import AccountValuationSourceKind, HoldingSnapshot, Item
from portfolio_tracker.services.account_valuations import (
    NewAccountValuationObservation,
    canonical_account_balance_source_sha256,
    record_account_valuation_observation,
)
from portfolio_tracker.services.capture_store import record_holdings_capture
from portfolio_tracker.services.option_direction import apply_inferred_short_signs
from portfolio_tracker.services.plaid_short_calls import (
    active_short_call_keys,
    correct_short_call,
    load_short_call_overrides,
)


class SnapshotIncompleteError(ItemsIncompleteError):
    """Some Items failed. `rows_written` counts what the other Items committed."""

    def __init__(self, rows_written: int, failures: tuple[ItemFailure, ...]) -> None:
        self.rows_written = rows_written
        super().__init__("snapshot", failures)


def run() -> int:
    """Snapshot every linked Item. Returns the number of holdings rows written.

    Raises `SnapshotIncompleteError` after the last Item when any Item failed.
    """
    snapshot_date = date.today()
    with SessionLocal() as session:
        written, failures = run_each_plaid_item(
            session, lambda item: _snapshot_item(session, item, snapshot_date)
        )
    rows_written = sum(written)

    # Cache the current market day's total in `portfolio_values_daily` so the chart reads
    # don't have to recompute it on every request. Imported lazily to keep
    # snapshot.py free of the performance-service dependency at module load.
    # After a failed Item this still runs: the cache job itself skips a day
    # that misses an account, and a failed inactive Item must not block it.
    from portfolio_tracker.jobs import daily_values

    daily_values.run()

    if failures:
        raise SnapshotIncompleteError(rows_written, failures) from failures[0].error
    return rows_written


def _snapshot_item(session: Session, item: Item, snapshot_date: date) -> int:
    if item.plaid_access_token_encrypted is None:
        return 0
    item_id = item.item_id
    access_token = decrypt_token(item.plaid_access_token_encrypted)
    release_clean_read_transaction(session)
    response = plaid_client.get_holdings(access_token)
    fetched_at = datetime.now(UTC)
    short_calls = active_short_call_keys(load_short_call_overrides(), snapshot_date)
    prepare_immediate_write(session)
    item = session.get_one(Item, item_id)

    plaid_account_to_id: dict[str, int] = {}
    for plaid_account in response.accounts:
        if not is_investment_account(plaid_account):
            continue
        account = upsert_account(session, item.item_id, plaid_account)
        plaid_account_to_id[plaid_account.plaid_account_id] = account.account_id

    holding_account_ids = {holding.plaid_account_id for holding in response.holdings}
    for plaid_account in response.accounts:
        account_id = plaid_account_to_id.get(plaid_account.plaid_account_id)
        total_value = plaid_account.provider_total_value
        if account_id is None or total_value is None:
            continue
        cash_value = plaid_account.provider_available_cash
        balance_currency = plaid_account.provider_balance_currency
        if balance_currency is None:
            # The account compatibility currency can default to USD, but a
            # provider total without its own ISO currency is not certifiable.
            continue
        balance_as_of = plaid_account.provider_balance_as_of
        valuation_date = balance_as_of.date() if balance_as_of is not None else snapshot_date
        source_reference = "investments/holdings/get.accounts[].balances"
        if balance_as_of is not None:
            source_reference += ".last_updated_datetime"
        else:
            # Plaid documents holdings balances as potentially cached. The
            # fetch timestamp is evidence of receipt, not a fabricated balance
            # as-of timestamp when the provider omits last_updated_datetime.
            source_reference += ";cached_as_fetched_no_provider_as_of"
        is_empty = (
            total_value == 0
            and (cash_value is None or cash_value == 0)
            and plaid_account.plaid_account_id not in holding_account_ids
        )
        record_account_valuation_observation(
            session,
            NewAccountValuationObservation(
                account_id=account_id,
                as_of_date=valuation_date,
                as_of_at=balance_as_of,
                total_value=total_value,
                cash_value=cash_value,
                currency=balance_currency,
                source_kind=AccountValuationSourceKind.PROVIDER_API,
                source_provider="plaid",
                source_reference=source_reference,
                source_record_id=plaid_account.plaid_account_id,
                source_payload_sha256=canonical_account_balance_source_sha256(
                    source_provider="plaid",
                    provider_account_id=plaid_account.plaid_account_id,
                    source_reference=source_reference,
                    as_of_date=valuation_date,
                    total_value=total_value,
                    cash_value=cash_value,
                    currency=balance_currency,
                ),
                fetched_at=fetched_at,
                # Completeness describes the delivered account total, not the
                # precision of its effective time. When Plaid omits the
                # provider timestamp, the capture date and source marker keep
                # that temporal uncertainty explicit for certification.
                is_complete=True,
                is_empty=is_empty,
            ),
        )

    plaid_security_to_id: dict[str, int] = {}
    plaid_security_to_ticker: dict[str, str | None] = {}
    for plaid_security in response.securities:
        security = upsert_security(session, plaid_security)
        plaid_security_to_id[plaid_security.plaid_security_id] = security.security_id
        plaid_security_to_ticker[plaid_security.plaid_security_id] = plaid_security.ticker

    account_ids = list(plaid_account_to_id.values())
    if account_ids:
        session.execute(
            delete(HoldingSnapshot)
            .where(HoldingSnapshot.snapshot_date == snapshot_date)
            .where(HoldingSnapshot.account_id.in_(account_ids))
            .where(HoldingSnapshot.origin == "broker")
        )

    rows_written = 0
    holdings_by_provider_account: dict[str, list[plaid_client.PlaidHolding]] = {
        pid: [] for pid in plaid_account_to_id
    }
    for holding in response.holdings:
        account_id = plaid_account_to_id.get(holding.plaid_account_id)
        security_id = plaid_security_to_id.get(holding.plaid_security_id)
        if account_id is None or security_id is None:
            continue
        holding = correct_short_call(
            holding, plaid_security_to_ticker[holding.plaid_security_id], short_calls
        )
        holdings_by_provider_account[holding.plaid_account_id].append(holding)
        institution_value = holding.institution_value
        if institution_value is None and holding.institution_price is not None:
            institution_value = plaid_client.normalize_provider_decimal(
                holding.quantity * holding.institution_price,
                quantum=Decimal("0.000001"),
            )
        session.add(
            HoldingSnapshot(
                snapshot_date=snapshot_date,
                account_id=account_id,
                security_id=security_id,
                quantity=holding.quantity,
                quantity_unit=holding.quantity_unit,
                institution_price=holding.institution_price,
                institution_value=institution_value,
                cost_basis=holding.cost_basis,
                currency=holding.currency,
            )
        )
        rows_written += 1

    # Dual-write immutable capture batches so same-day re-syncs never destroy earlier observations.
    plaid_acct_by_pid = {a.plaid_account_id: a for a in response.accounts}
    for provider_account_id, account_id in sorted(plaid_account_to_id.items()):
        pa = plaid_acct_by_pid.get(provider_account_id)
        record_holdings_capture(
            session,
            provider="plaid",
            account_id=account_id,
            provider_account_id=provider_account_id,
            captured_at=fetched_at,
            holdings=holdings_by_provider_account.get(provider_account_id, ()),
            security_ids_by_provider_id=plaid_security_to_id,
            cash_value=pa.provider_available_cash if pa is not None else None,
            cash_semantics="buying_power",
            total_value=pa.provider_total_value if pa is not None else None,
            is_complete=True,
        )

    session.flush()
    apply_inferred_short_signs(session, snapshot_date, plaid_account_to_id.values())
    item.last_refreshed_at = fetched_at
    return rows_written


if __name__ == "__main__":
    written = run()
    print(f"snapshot complete: {written} holdings rows written for {date.today()}")

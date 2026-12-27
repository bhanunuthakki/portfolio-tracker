"""Domain SnapTrade sync service (decoupled from FastAPI routes and HTTPException).

Features:
  * Domain exceptions (`SnapTradeProfileNotRegisteredError`,
    `SnapTradeRemoteUserConflictError`) instead of FastAPI HTTP exceptions.
  * Per-account network fetch isolation when multiple accounts exist on a
    profile so one failing account does not abort healthy sibling accounts.
  * Dual-write of immutable `RawCaptureBatch`, `HoldingCaptureRow`, and
    `ProviderRecordVersion` diffs alongside the existing normalized tables.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from enum import StrEnum
from typing import Literal

from cryptography.fernet import InvalidToken
from pydantic import BaseModel, Field
from sqlalchemy import delete, select
from sqlalchemy.orm import Session

from portfolio_tracker import snaptrade_client
from portfolio_tracker.crypto import decrypt_token, encrypt_token
from portfolio_tracker.db import prepare_immediate_write, release_clean_read_transaction
from portfolio_tracker.jobs._helpers import upsert_account, upsert_security
from portfolio_tracker.models import (
    INVESTMENT_ACCOUNT_TYPES,
    AccountValuationSourceKind,
    HoldingSnapshot,
    InvestmentTransaction,
    Item,
    ItemSource,
    SnapTradeUser,
)
from portfolio_tracker.plaid_client import PlaidAccount
from portfolio_tracker.provider_delivery import ProviderDeliveryError, ProviderPayloadError
from portfolio_tracker.services.account_valuations import (
    NewAccountValuationObservation,
    canonical_account_balance_source_sha256,
    record_account_valuation_observation,
)
from portfolio_tracker.services.capture_store import (
    record_holdings_capture,
    record_transactions_capture_and_diff,
)
from portfolio_tracker.services.evidence import canonical_sha256
from portfolio_tracker.services.provider_transaction_corrections import (
    ProviderTransactionCorrectionApproval,
)
from portfolio_tracker.services.provider_transaction_provenance import (
    ProviderAccountTransactionCapture,
    ProviderHistoryGap,
    ProviderTransactionConflictError,
    persist_provider_account_attestation_with_correction_approvals,
)
from portfolio_tracker.snaptrade_client import (
    SnapTradeBrokerageAuthorization,
    SnapTradeHoldingsResponse,
    SnapTradeTransactionsResponse,
    SnapTradeUserCredentials,
)

_DEFAULT_LIST_USER_ACCOUNTS = snaptrade_client.list_user_accounts
_IN_CLAUSE_CHUNK = 900


class SnapTradeProfile(StrEnum):
    PRIMARY = "primary"
    SPOUSE = "spouse"


_PROFILE_USER_IDS: dict[SnapTradeProfile, str] = {
    SnapTradeProfile.PRIMARY: "local-primary-snaptrade",
    SnapTradeProfile.SPOUSE: "local-spouse-snaptrade",
}


class SnapTradeProfileNotRegisteredError(RuntimeError):
    """No SnapTrade user credentials are stored locally for the requested profile."""


class SnapTradeRemoteUserConflictError(RuntimeError):
    """Remote SnapTrade user already exists without a local secret."""


class SnapTradeAccountFailureOut(BaseModel):
    """Value-free sanitized failure summary for one isolated SnapTrade account."""

    account_ref: str
    stage: Literal["fetch", "persist"]
    error_type: str
    reason_code: str


class SyncResultOut(BaseModel):
    profile: SnapTradeProfile
    items_synced: int
    accounts_synced: int
    holdings_written: int
    transactions_written: int
    descriptions_preserved: int = 0
    accounts_failed: int = 0
    account_failures: list[SnapTradeAccountFailureOut] = Field(
        default_factory=list[SnapTradeAccountFailureOut]
    )


def _account_ref(snaptrade_account_id: str) -> str:
    return f"acct-{canonical_sha256({'provider_account_id': snaptrade_account_id})[:12]}"


def _failure_reason_code(exc: Exception, stage: Literal["fetch", "persist"]) -> str:
    if isinstance(exc, ProviderTransactionConflictError):
        return "provider_conflict"
    if isinstance(exc, (ProviderPayloadError, ProviderDeliveryError)):
        return "provider_payload_error"
    return f"{stage}_exception"


@dataclass(frozen=True)
class _PrefetchedAccountSync:
    snaptrade_account_id: str
    plaid_shaped_account: PlaidAccount
    holdings_resp: SnapTradeHoldingsResponse
    holdings_fetched_at: datetime
    activities: SnapTradeTransactionsResponse
    activities_captured_at: datetime


@dataclass(frozen=True)
class _PrefetchedAuthSync:
    auth: SnapTradeBrokerageAuthorization
    accounts: tuple[_PrefetchedAccountSync, ...]
    failed_account_ids: tuple[str, ...] = ()


def _existing_transaction_ids(session: Session, tx_ids: list[str]) -> set[str]:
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


def load_credentials(
    session: Session, profile: SnapTradeProfile
) -> SnapTradeUserCredentials | None:
    target_user_id = _PROFILE_USER_IDS[profile]
    record = session.get(SnapTradeUser, target_user_id)
    if record is None:
        return None
    return SnapTradeUserCredentials(
        user_id=target_user_id,
        user_secret=decrypt_token(record.user_secret_encrypted),
    )


def ensure_user_registered(session: Session, profile: SnapTradeProfile) -> SnapTradeUserCredentials:
    existing = load_credentials(session, profile)
    if existing is not None:
        return existing
    target_user_id = _PROFILE_USER_IDS[profile]
    try:
        creds = snaptrade_client.register_user(target_user_id)
    except snaptrade_client.SnapTradeUserAlreadyExistsError as exc:
        raise SnapTradeRemoteUserConflictError(
            "SnapTrade user already exists remotely without a local secret. "
            "Automatic deletion is disabled to protect linked brokerage connections; "
            "restore the local snaptrade_users record or confirm manual recovery."
        ) from exc
    except Exception as exc:
        if snaptrade_client.is_user_already_exists_error(exc):
            raise SnapTradeRemoteUserConflictError(
                "SnapTrade user already exists remotely without a local secret. "
                "Automatic deletion is disabled to protect linked brokerage connections; "
                "restore the local snaptrade_users record or confirm manual recovery."
            ) from None
        raise

    record = SnapTradeUser(
        user_id=creds.user_id,
        user_secret_encrypted=encrypt_token(creds.user_secret),
    )
    session.add(record)
    session.commit()
    return creds


def sync_profile(
    session: Session,
    profile: SnapTradeProfile = SnapTradeProfile.PRIMARY,
    lookback_days: int = 730,
    *,
    transaction_correction_approvals: Mapping[str, ProviderTransactionCorrectionApproval]
    | None = None,
    refresh_daily_values: bool = True,
    run_id: str | None = None,
    isolate_account_errors: bool = False,
    credentials_loader: Callable[[Session, SnapTradeProfile], SnapTradeUserCredentials | None]
    | None = None,
) -> SyncResultOut:
    """Sync one SnapTrade profile with immutable capture dual-writes."""
    loader = credentials_loader or load_credentials
    creds = loader(session, profile)
    if creds is None:
        raise SnapTradeProfileNotRegisteredError(
            f"no SnapTrade user registered for profile={profile.value}; open the portal first"
        )
    # End the credential-read transaction BEFORE network I/O so concurrent writers
    # during provider calls cannot pin a stale snapshot or trigger BUSY_SNAPSHOT.
    release_clean_read_transaction(session)

    authorizations = snaptrade_client.list_brokerage_authorizations(creds)
    today = date.today()
    backfill_start = today - timedelta(days=lookback_days)

    accounts_by_auth: dict[str, list[tuple[str, PlaidAccount]]] | None = (
        snaptrade_client.list_all_user_accounts(creds)
        if snaptrade_client.list_user_accounts is _DEFAULT_LIST_USER_ACCOUNTS
        else None
    )
    prefetched_auths: list[_PrefetchedAuthSync] = []
    accounts_failed = 0
    account_failures: list[SnapTradeAccountFailureOut] = []
    for auth in authorizations:
        raw_accounts = (
            accounts_by_auth.get(auth.authorization_id, [])
            if accounts_by_auth is not None
            else snaptrade_client.list_user_accounts(creds, auth.authorization_id)
        )
        prefetched_accounts: list[_PrefetchedAccountSync] = []
        failed_ids: list[str] = []
        for snaptrade_account_id, plaid_shaped_account in raw_accounts:
            if plaid_shaped_account.type not in INVESTMENT_ACCOUNT_TYPES:
                continue
            try:
                holdings_resp = snaptrade_client.get_holdings(creds, snaptrade_account_id)
                holdings_fetched_at = datetime.now(UTC)
                activities = snaptrade_client.get_account_activities(
                    creds, snaptrade_account_id, backfill_start, today
                )
                activities_captured_at = datetime.now(UTC)
                if activities.delivery is None:
                    raise ProviderPayloadError("SnapTrade activity delivery receipt is missing")
            except Exception as exc:
                if not isolate_account_errors:
                    raise
                failed_ids.append(snaptrade_account_id)
                accounts_failed += 1
                account_failures.append(
                    SnapTradeAccountFailureOut(
                        account_ref=_account_ref(snaptrade_account_id),
                        stage="fetch",
                        error_type=type(exc).__name__,
                        reason_code=_failure_reason_code(exc, "fetch"),
                    )
                )
                continue
            prefetched_accounts.append(
                _PrefetchedAccountSync(
                    snaptrade_account_id=snaptrade_account_id,
                    plaid_shaped_account=plaid_shaped_account,
                    holdings_resp=holdings_resp,
                    holdings_fetched_at=holdings_fetched_at,
                    activities=activities,
                    activities_captured_at=activities_captured_at,
                )
            )
        prefetched_auths.append(
            _PrefetchedAuthSync(
                auth=auth,
                accounts=tuple(prefetched_accounts),
                failed_account_ids=tuple(failed_ids),
            )
        )

    # Acquire BEGIN IMMEDIATE before writing so SQLite busy_timeout mediates
    # concurrent writers instead of failing read-to-write upgrades with BUSY_SNAPSHOT.
    prepare_immediate_write(session)

    items_synced = 0
    accounts_synced = 0
    holdings_written = 0
    transactions_written = 0
    descriptions_preserved = 0
    conflicts: list[ProviderTransactionConflictError] = []

    for auth_sync in prefetched_auths:
        auth = auth_sync.auth
        item = _upsert_item(session, creds, auth)
        items_synced += 1

        item_has_investment_accounts = False
        item_holdings_available = len(auth_sync.failed_account_ids) == 0
        for acct_sync in auth_sync.accounts:
            item_has_investment_accounts = True
            if isolate_account_errors:
                # Stage A: persist account/security identities + immutable raw captures
                # and version diffs in their own savepoint so forensic evidence (such as
                # a restated ProviderRecordVersion) survives even if downstream normalized
                # or attestation writes fail.
                try:
                    with session.begin_nested():
                        staged = _persist_account_captures_stage(
                            session,
                            auth=auth,
                            item=item,
                            acct_sync=acct_sync,
                            today=today,
                            backfill_start=backfill_start,
                            run_id=run_id,
                        )
                except Exception as exc:
                    item_holdings_available = False
                    accounts_failed += 1
                    account_failures.append(
                        SnapTradeAccountFailureOut(
                            account_ref=_account_ref(acct_sync.snaptrade_account_id),
                            stage="persist",
                            error_type=type(exc).__name__,
                            reason_code=_failure_reason_code(exc, "persist"),
                        )
                    )
                    continue

                # Stage B: persist normalized holdings, valuation, new transactions, and
                # attestation (with its own inner savepoint for correctable conflicts so
                # valid holdings & captures commit while the conflict is still reported).
                try:
                    with session.begin_nested():
                        (
                            acct_holdings_ok,
                            acct_holdings_written,
                            acct_txs_written,
                            acct_desc_preserved,
                            conflict_err,
                        ) = _persist_account_normalized_stage(
                            session,
                            staged=staged,
                            today=today,
                            backfill_start=backfill_start,
                            transaction_correction_approvals=transaction_correction_approvals,
                            use_inner_attestation_savepoint=True,
                        )
                except Exception as exc:
                    item_holdings_available = False
                    accounts_failed += 1
                    account_failures.append(
                        SnapTradeAccountFailureOut(
                            account_ref=_account_ref(acct_sync.snaptrade_account_id),
                            stage="persist",
                            error_type=type(exc).__name__,
                            reason_code=_failure_reason_code(exc, "persist"),
                        )
                    )
                    continue

                item_holdings_available = item_holdings_available and acct_holdings_ok
                holdings_written += acct_holdings_written
                transactions_written += acct_txs_written
                descriptions_preserved += acct_desc_preserved
                if conflict_err is not None:
                    accounts_failed += 1
                    account_failures.append(
                        SnapTradeAccountFailureOut(
                            account_ref=_account_ref(acct_sync.snaptrade_account_id),
                            stage="persist",
                            error_type=type(conflict_err).__name__,
                            reason_code=_failure_reason_code(conflict_err, "persist"),
                        )
                    )
                else:
                    accounts_synced += 1
            else:
                staged = _persist_account_captures_stage(
                    session,
                    auth=auth,
                    item=item,
                    acct_sync=acct_sync,
                    today=today,
                    backfill_start=backfill_start,
                    run_id=run_id,
                )
                (
                    acct_holdings_ok,
                    acct_holdings_written,
                    acct_txs_written,
                    acct_desc_preserved,
                    conflict_err,
                ) = _persist_account_normalized_stage(
                    session,
                    staged=staged,
                    today=today,
                    backfill_start=backfill_start,
                    transaction_correction_approvals=transaction_correction_approvals,
                    use_inner_attestation_savepoint=False,
                )
                item_holdings_available = item_holdings_available and acct_holdings_ok
                accounts_synced += 1
                holdings_written += acct_holdings_written
                transactions_written += acct_txs_written
                descriptions_preserved += acct_desc_preserved
                if conflict_err is not None:
                    conflicts.append(conflict_err)

        if item_has_investment_accounts and item_holdings_available:
            item.last_refreshed_at = datetime.now(UTC)

    session.commit()

    if refresh_daily_values:
        from portfolio_tracker.jobs import daily_values

        daily_values.run()
    if conflicts:
        raise conflicts[0]

    return SyncResultOut(
        profile=profile,
        items_synced=items_synced,
        accounts_synced=accounts_synced,
        holdings_written=holdings_written,
        transactions_written=transactions_written,
        descriptions_preserved=descriptions_preserved,
        accounts_failed=accounts_failed,
        account_failures=account_failures,
    )


@dataclass(frozen=True)
class _StagedAccountPersistence:
    account_id: int
    acct_sync: _PrefetchedAccountSync
    holdings_available: bool
    total_value: object
    cash_value: object
    holdings_security_to_id: dict[str, int]
    snaptrade_security_to_id: dict[str, int]
    history_gaps: tuple[ProviderHistoryGap, ...]


def _persist_account_captures_stage(
    session: Session,
    *,
    auth: SnapTradeBrokerageAuthorization,
    item: Item,
    acct_sync: _PrefetchedAccountSync,
    today: date,
    backfill_start: date,
    run_id: str | None,
) -> _StagedAccountPersistence:
    snaptrade_account_id = acct_sync.snaptrade_account_id
    plaid_shaped_account = acct_sync.plaid_shaped_account
    holdings_resp = acct_sync.holdings_resp
    fetched_at = acct_sync.holdings_fetched_at
    activities = acct_sync.activities
    activities_captured_at = acct_sync.activities_captured_at

    account = upsert_account(session, item.item_id, plaid_shaped_account)
    holdings_available = _holdings_are_available(auth, plaid_shaped_account)
    holdings_account = next(
        (
            provider_account
            for provider_account in holdings_resp.accounts
            if provider_account.plaid_account_id == snaptrade_account_id
        ),
        None,
    )
    total_value = plaid_shaped_account.provider_total_value
    cash_value = (
        holdings_account.provider_available_cash
        if holdings_account is not None and holdings_account.provider_available_cash is not None
        else plaid_shaped_account.provider_available_cash
    )

    holdings_security_to_id: dict[str, int] = {}
    for sec in holdings_resp.securities:
        stored_sec = upsert_security(session, sec)
        holdings_security_to_id[sec.plaid_security_id] = stored_sec.security_id
    snaptrade_security_to_id: dict[str, int] = {}
    for sec in activities.securities:
        stored_security = upsert_security(session, sec)
        snaptrade_security_to_id[sec.plaid_security_id] = stored_security.security_id
    session.flush()

    # Append immutable holdings capture (never deletes prior same-day captures).
    record_holdings_capture(
        session,
        provider="snaptrade",
        account_id=account.account_id,
        provider_account_id=snaptrade_account_id,
        captured_at=fetched_at,
        holdings=holdings_resp.holdings if holdings_available else (),
        security_ids_by_provider_id=holdings_security_to_id,
        cash_value=cash_value,
        cash_semantics="settled",
        total_value=total_value,
        is_complete=holdings_available,
        run_id=run_id,
    )

    history_gaps = _transaction_history_gaps(
        auth,
        plaid_shaped_account,
        coverage_start=backfill_start,
        coverage_end=today,
    )

    # Append immutable transaction capture + single-pass restatement/withdrawal diff.
    # Dates inside provider-disclosed history gaps (or disabled/unsynced connections)
    # are excluded from withdrawal closure so gaps never look like broker withdrawals.
    record_transactions_capture_and_diff(
        session,
        provider="snaptrade",
        account_id=account.account_id,
        provider_account_id=snaptrade_account_id,
        window_start=backfill_start,
        window_end=today,
        captured_at=activities_captured_at,
        transactions=activities.transactions,
        reported_total=activities.total_transactions,
        is_complete=bool(activities.delivery and activities.delivery.is_complete),
        run_id=run_id,
        excluded_withdrawal_ranges=[(g.start, g.end) for g in history_gaps],
    )
    session.flush()

    return _StagedAccountPersistence(
        account_id=account.account_id,
        acct_sync=acct_sync,
        holdings_available=holdings_available,
        total_value=total_value,
        cash_value=cash_value,
        holdings_security_to_id=holdings_security_to_id,
        snaptrade_security_to_id=snaptrade_security_to_id,
        history_gaps=history_gaps,
    )


def _persist_account_normalized_stage(
    session: Session,
    *,
    staged: _StagedAccountPersistence,
    today: date,
    backfill_start: date,
    transaction_correction_approvals: Mapping[str, ProviderTransactionCorrectionApproval] | None,
    use_inner_attestation_savepoint: bool,
) -> tuple[bool, int, int, int, ProviderTransactionConflictError | None]:
    acct_sync = staged.acct_sync
    snaptrade_account_id = acct_sync.snaptrade_account_id
    plaid_shaped_account = acct_sync.plaid_shaped_account
    holdings_resp = acct_sync.holdings_resp
    fetched_at = acct_sync.holdings_fetched_at
    activities = acct_sync.activities
    activities_captured_at = acct_sync.activities_captured_at
    holdings_available = staged.holdings_available
    total_value = plaid_shaped_account.provider_total_value
    holdings_account = next(
        (
            provider_account
            for provider_account in holdings_resp.accounts
            if provider_account.plaid_account_id == snaptrade_account_id
        ),
        None,
    )
    cash_value = (
        holdings_account.provider_available_cash
        if holdings_account is not None and holdings_account.provider_available_cash is not None
        else plaid_shaped_account.provider_available_cash
    )

    holdings_written = 0
    transactions_written = 0
    descriptions_preserved = 0

    if total_value is not None:
        source_reference = "account_information.list_user_accounts[].balance.total"
        if cash_value is not None:
            source_reference += "+get_user_holdings.balances[].cash"
        balance_as_of = plaid_shaped_account.provider_holdings_last_successful_sync
        valuation_date = balance_as_of.date() if balance_as_of is not None else today
        if balance_as_of is not None:
            source_reference += ";as_of=sync_status.holdings.last_successful_sync"
        else:
            source_reference += ";cached_as_fetched_no_provider_as_of"
        if not holdings_available:
            source_reference += ";provider_state_unavailable"
        is_empty = (
            holdings_available
            and total_value == 0
            and (cash_value is None or cash_value == 0)
            and not holdings_resp.holdings
        )
        currency = plaid_shaped_account.currency.upper()
        record_account_valuation_observation(
            session,
            NewAccountValuationObservation(
                account_id=staged.account_id,
                as_of_date=valuation_date,
                as_of_at=balance_as_of,
                total_value=total_value,
                cash_value=cash_value,
                currency=currency,
                source_kind=AccountValuationSourceKind.PROVIDER_API,
                source_provider="snaptrade",
                source_reference=source_reference,
                source_record_id=snaptrade_account_id,
                source_payload_sha256=canonical_account_balance_source_sha256(
                    source_provider="snaptrade",
                    provider_account_id=snaptrade_account_id,
                    source_reference=source_reference,
                    as_of_date=valuation_date,
                    total_value=total_value,
                    cash_value=cash_value,
                    currency=currency,
                ),
                fetched_at=fetched_at,
                is_complete=holdings_available,
                is_empty=is_empty,
            ),
        )

    if holdings_available:
        session.execute(
            delete(HoldingSnapshot)
            .where(HoldingSnapshot.snapshot_date == today)
            .where(HoldingSnapshot.account_id == staged.account_id)
            .where(HoldingSnapshot.origin == "broker")
        )

    for h in holdings_resp.holdings if holdings_available else ():
        stored_security_id = staged.holdings_security_to_id.get(h.plaid_security_id)
        if stored_security_id is None:
            continue
        snap = HoldingSnapshot(
            snapshot_date=today,
            account_id=staged.account_id,
            security_id=stored_security_id,
            quantity=h.quantity,
            quantity_unit=h.quantity_unit,
            institution_price=h.institution_price,
            institution_value=h.institution_value,
            cost_basis=h.cost_basis,
            currency=h.currency,
        )
        session.merge(snap)
        holdings_written += 1

    existing_tx_ids = _existing_transaction_ids(
        session,
        [tx.plaid_investment_transaction_id for tx in activities.transactions],
    )
    new_txs: list[InvestmentTransaction] = []
    seen_new_ids: set[str] = set()
    for tx in activities.transactions:
        tx_id = tx.plaid_investment_transaction_id
        if tx_id in existing_tx_ids or tx_id in seen_new_ids:
            continue
        seen_new_ids.add(tx_id)
        security_id: int | None = (
            staged.snaptrade_security_to_id.get(tx.plaid_security_id)
            if tx.plaid_security_id is not None
            else None
        )
        new_txs.append(
            InvestmentTransaction(
                plaid_investment_transaction_id=tx_id,
                account_id=staged.account_id,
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
        transactions_written += len(new_txs)
    session.flush()

    assert activities.delivery is not None
    capture = ProviderAccountTransactionCapture(
        account_id=staged.account_id,
        provider_account_id=snaptrade_account_id,
        coverage_start=backfill_start,
        coverage_end=today,
        delivery=activities.delivery,
        transactions=tuple(activities.transactions),
        security_ids_by_provider_id=staged.snaptrade_security_to_id,
        captured_at=activities_captured_at,
        provider_history_gaps=staged.history_gaps,
    )
    try:
        if use_inner_attestation_savepoint:
            with session.begin_nested():
                attestation_result = persist_provider_account_attestation_with_correction_approvals(
                    session, capture, transaction_correction_approvals
                )
        else:
            attestation_result = persist_provider_account_attestation_with_correction_approvals(
                session, capture, transaction_correction_approvals
            )
    except ProviderTransactionConflictError as error:
        if error.correction_plan is None:
            raise
        # Correctable conflict: preserve valid holdings, valuation, new transactions,
        # and immutable raw captures/restated versions; caller records or raises conflict.
        return holdings_available, holdings_written, transactions_written, 0, error
    descriptions_preserved += attestation_result.preserved_description_count
    session.flush()
    return holdings_available, holdings_written, transactions_written, descriptions_preserved, None


def _upsert_item(
    session: Session,
    creds: SnapTradeUserCredentials,
    auth: snaptrade_client.SnapTradeBrokerageAuthorization,
) -> Item:
    existing = session.execute(
        select(Item).where(Item.snaptrade_authorization_id == auth.authorization_id)
    ).scalar_one_or_none()
    if existing is not None:
        existing.institution_name = auth.brokerage_name
        needs_reencrypt = True
        if existing.snaptrade_user_secret_encrypted is not None:
            try:
                needs_reencrypt = (
                    decrypt_token(existing.snaptrade_user_secret_encrypted) != creds.user_secret
                )
            except InvalidToken:
                needs_reencrypt = True
        if needs_reencrypt:
            existing.snaptrade_user_secret_encrypted = encrypt_token(creds.user_secret)
        return existing
    item = Item(
        source=ItemSource.SNAPTRADE.value,
        institution_name=auth.brokerage_name,
        snaptrade_user_id=creds.user_id,
        snaptrade_user_secret_encrypted=encrypt_token(creds.user_secret),
        snaptrade_authorization_id=auth.authorization_id,
    )
    session.add(item)
    session.flush()
    return item


def _holdings_are_available(
    auth: snaptrade_client.SnapTradeBrokerageAuthorization,
    account: PlaidAccount,
) -> bool:
    return (
        auth.disabled is not True
        and account.provider_account_status != "unavailable"
        and account.provider_holdings_initial_sync_completed is not False
    )


def _transaction_history_gaps(
    auth: snaptrade_client.SnapTradeBrokerageAuthorization,
    account: PlaidAccount,
    *,
    coverage_start: date,
    coverage_end: date,
) -> tuple[ProviderHistoryGap, ...]:
    if (
        auth.disabled is True
        or account.provider_account_status == "unavailable"
        or account.provider_transactions_initial_sync_completed is False
    ):
        return (ProviderHistoryGap(coverage_start, coverage_end),)

    gaps: list[ProviderHistoryGap] = []
    first_known = account.provider_first_transaction_date
    if first_known is not None and first_known > coverage_start:
        gaps.append(
            ProviderHistoryGap(
                coverage_start,
                min(coverage_end, first_known - timedelta(days=1)),
            )
        )
    last_sync = account.provider_transactions_last_successful_sync
    if last_sync is not None and last_sync < coverage_end:
        gaps.append(
            ProviderHistoryGap(
                max(coverage_start, last_sync + timedelta(days=1)),
                coverage_end,
            )
        )
    return _coalesce_history_gaps(tuple(gap for gap in gaps if gap.start <= gap.end))


def _coalesce_history_gaps(
    gaps: tuple[ProviderHistoryGap, ...],
) -> tuple[ProviderHistoryGap, ...]:
    merged: list[ProviderHistoryGap] = []
    for gap in sorted(gaps, key=lambda value: (value.start, value.end)):
        if not merged or gap.start > merged[-1].end + timedelta(days=1):
            merged.append(gap)
            continue
        previous = merged[-1]
        merged[-1] = ProviderHistoryGap(previous.start, max(previous.end, gap.end))
    return tuple(merged)

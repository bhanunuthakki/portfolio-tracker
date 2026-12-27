"""Immutable provider capture store, record-version diffing, and O(Changes) event intervals.

Replaces in-place overwrites and O(Days x History) attestation link explosions with:
  1. Append-only ``RawCaptureBatch`` + ``HoldingCaptureRow`` rows so same-day
     re-syncs never destroy earlier off-session observations.
  2. Single-pass ``ProviderRecordVersion`` diffing (``new``, ``restated``,
     ``withdrawn``) shared across both Plaid and SnapTrade.
  3. ``SourceEventMembershipInterval`` rows (``first_delivery_seq..last_delivery_seq``)
     that represent unchanged deliveries in O(1) instead of duplicating every
     event link on every daily sync.
"""

from __future__ import annotations

import json
from bisect import bisect_left, bisect_right
from collections import defaultdict
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from typing import Any, cast

from sqlalchemy import delete, func, or_, select
from sqlalchemy import inspect as sa_inspect
from sqlalchemy.orm import Session

from portfolio_tracker.models import (
    CashFlowSourceAttestation,
    CashFlowSourceAttestationEventLink,
    CashFlowSourceEvent,
    CashFlowSourceType,
    HoldingCaptureRow,
    ProviderRecordVersion,
    RawCaptureBatch,
    SourceEventMembershipInterval,
)
from portfolio_tracker.plaid_client import PlaidHolding, PlaidInvestmentTransaction
from portfolio_tracker.services.evidence import canonical_json, canonical_sha256
from portfolio_tracker.services.market_day import capture_market_day, captured_in_session

_SENSITIVE_KEY_TOKENS: tuple[str, ...] = (
    "token",
    "secret",
    "password",
    "apikey",
    "api_key",
    "authorization",
    "bearer",
    "cookie",
)
_WITHDRAWAL_EDGE_BUFFER_DAYS = 5


def _sanitize_mapping(obj: Any) -> Any:
    """Recursively strip any credential/token keys before persisting raw payloads."""
    if isinstance(obj, dict):
        obj_dict = cast(dict[object, Any], obj)
        return {
            str(k): _sanitize_mapping(v)
            for k, v in obj_dict.items()
            if not any(tok in str(k).lower() for tok in _SENSITIVE_KEY_TOKENS)
        }
    if isinstance(obj, list):
        obj_list = cast(list[Any], obj)
        return [_sanitize_mapping(item) for item in obj_list]
    return obj


def _normalize_utc(value: datetime) -> datetime:
    return value.replace(tzinfo=UTC) if value.tzinfo is None else value.astimezone(UTC)


@dataclass(frozen=True)
class TransactionVersionDiffResult:
    capture_id: int
    new_versions: int
    restated_versions: int
    withdrawn_versions: int
    unchanged_versions: int


def record_holdings_capture(
    session: Session,
    *,
    provider: str,
    account_id: int | None,
    provider_account_id: str,
    captured_at: datetime,
    holdings: Sequence[PlaidHolding],
    security_ids_by_provider_id: Mapping[str, int],
    cash_value: Decimal | None = None,
    cash_semantics: str = "unknown",
    total_value: Decimal | None = None,
    is_complete: bool = True,
    run_id: str | None = None,
) -> int:
    """Append one immutable holdings capture batch + holding rows. Returns capture_id."""
    ts = _normalize_utc(captured_at)
    mday = capture_market_day(ts)
    in_session = captured_in_session(ts)

    sanitized_rows = [
        _sanitize_mapping(h.model_dump(mode="json"))
        for h in sorted(holdings, key=lambda row: (row.plaid_account_id, row.plaid_security_id))
    ]
    payload_json = canonical_json(sanitized_rows)
    payload_sha = canonical_sha256(sanitized_rows)

    batch = RawCaptureBatch(
        run_id=run_id,
        provider=provider,
        endpoint="holdings",
        account_id=account_id,
        provider_account_id=provider_account_id,
        window_start=None,
        window_end=None,
        captured_at=ts,
        market_day=mday,
        market_day_basis="captured_at",
        in_us_session=in_session,
        is_complete=is_complete,
        reported_total=len(holdings),
        fetched_count=len(holdings),
        cash_micros=cash_value,
        cash_semantics=cash_semantics
        if cash_semantics in {"settled", "buying_power"}
        else "unknown",
        total_value_micros=total_value,
        payload_sha256=payload_sha,
        sanitized_payload_json=payload_json,
    )
    session.add(batch)
    session.flush()

    # Aggregate duplicate security rows within the same capture deterministically
    # so the composite PK (capture_id, security_id) never collides.
    by_sid: dict[int, HoldingCaptureRow] = {}
    for h in holdings:
        sid = security_ids_by_provider_id.get(h.plaid_security_id)
        if sid is None:
            continue
        existing = by_sid.get(sid)
        if existing is None:
            by_sid[sid] = HoldingCaptureRow(
                capture_id=batch.capture_id,
                security_id=sid,
                quantity=h.quantity,
                quantity_unit=h.quantity_unit,
                price_micros=h.institution_price,
                value_micros=h.institution_value,
                cost_basis_micros=h.cost_basis,
                currency=h.currency or "USD",
            )
        else:
            existing.quantity = existing.quantity + h.quantity
            if h.institution_value is not None:
                existing.value_micros = (existing.value_micros or Decimal(0)) + h.institution_value
            if h.cost_basis is not None:
                existing.cost_basis_micros = (
                    existing.cost_basis_micros or Decimal(0)
                ) + h.cost_basis
    if by_sid:
        session.add_all(list(by_sid.values()))
        session.flush()
    return batch.capture_id


def _date_in_ranges(target: date, ranges: Sequence[tuple[date, date]]) -> bool:
    return any(start <= target <= end for start, end in ranges)


def record_transactions_capture_and_diff(
    session: Session,
    *,
    provider: str,
    account_id: int | None,
    provider_account_id: str,
    window_start: date,
    window_end: date,
    captured_at: datetime,
    transactions: Sequence[PlaidInvestmentTransaction],
    reported_total: int | None = None,
    is_complete: bool = True,
    run_id: str | None = None,
    excluded_withdrawal_ranges: Sequence[tuple[date, date]] = (),
) -> TransactionVersionDiffResult:
    """Append one transaction capture batch and diff open ``ProviderRecordVersion`` rows.

    * New record ID -> opens version 1.
    * Existing open version with changed payload hash -> closes old version
      (``closed_reason='restated'``) and opens ``version_seq + 1``.
    * Open version whose transaction date falls inside ``[window_start + 5d, window_end]``
      and is absent from a complete delivery -> closes with ``closed_reason='withdrawn'``.
    * Unchanged open version -> advances ``last_capture_id`` in place (zero new rows).
    """
    ts = _normalize_utc(captured_at)
    mday = capture_market_day(ts)
    in_session = captured_in_session(ts)

    delivered_by_id: dict[str, tuple[str, str, date]] = {}
    ordered_payloads: list[dict[str, Any]] = []
    for tx in sorted(transactions, key=lambda t: (t.date, t.plaid_investment_transaction_id)):
        sanitized = _sanitize_mapping(tx.model_dump(mode="json"))
        ordered_payloads.append(sanitized)
        p_json = canonical_json(sanitized)
        p_sha = canonical_sha256(sanitized)
        delivered_by_id[tx.plaid_investment_transaction_id] = (p_sha, p_json, tx.date)

    batch = RawCaptureBatch(
        run_id=run_id,
        provider=provider,
        endpoint="transactions",
        account_id=account_id,
        provider_account_id=provider_account_id,
        window_start=window_start,
        window_end=window_end,
        captured_at=ts,
        market_day=mday,
        market_day_basis="captured_at",
        in_us_session=in_session,
        is_complete=is_complete,
        reported_total=reported_total if reported_total is not None else len(transactions),
        fetched_count=len(transactions),
        cash_micros=None,
        cash_semantics="unknown",
        total_value_micros=None,
        payload_sha256=canonical_sha256(ordered_payloads),
        sanitized_payload_json=canonical_json(ordered_payloads),
    )
    session.add(batch)
    session.flush()

    open_versions = {
        v.record_id: v
        for v in session.scalars(
            select(ProviderRecordVersion).where(
                ProviderRecordVersion.provider == provider,
                ProviderRecordVersion.provider_account_id == provider_account_id,
                ProviderRecordVersion.record_kind == "transaction",
                ProviderRecordVersion.closed_capture_id.is_(None),
            )
        ).all()
    }
    max_seq_by_id: dict[str, int] = {
        str(rec_id): int(mseq)
        for rec_id, mseq in session.execute(
            select(
                ProviderRecordVersion.record_id,
                func.max(ProviderRecordVersion.version_seq),
            )
            .where(
                ProviderRecordVersion.provider == provider,
                ProviderRecordVersion.provider_account_id == provider_account_id,
                ProviderRecordVersion.record_kind == "transaction",
            )
            .group_by(ProviderRecordVersion.record_id)
        ).all()
        if mseq is not None
    }

    new_count = 0
    restated_count = 0
    unchanged_count = 0
    withdrawn_count = 0
    to_insert: list[ProviderRecordVersion] = []

    for rec_id, (p_sha, p_json, _tx_date) in delivered_by_id.items():
        current = open_versions.get(rec_id)
        if current is None:
            next_seq = max_seq_by_id.get(rec_id, 0) + 1
            to_insert.append(
                ProviderRecordVersion(
                    provider=provider,
                    provider_account_id=provider_account_id,
                    record_kind="transaction",
                    record_id=rec_id,
                    version_seq=next_seq,
                    payload_sha256=p_sha,
                    sanitized_payload_json=p_json,
                    first_capture_id=batch.capture_id,
                    last_capture_id=batch.capture_id,
                    closed_capture_id=None,
                    closed_reason=None,
                )
            )
            new_count += 1
        elif current.payload_sha256 == p_sha:
            current.last_capture_id = batch.capture_id
            unchanged_count += 1
        else:
            current.closed_capture_id = batch.capture_id
            current.closed_reason = "restated"
            next_seq = max(current.version_seq, max_seq_by_id.get(rec_id, 0)) + 1
            to_insert.append(
                ProviderRecordVersion(
                    provider=provider,
                    provider_account_id=provider_account_id,
                    record_kind="transaction",
                    record_id=rec_id,
                    version_seq=next_seq,
                    payload_sha256=p_sha,
                    sanitized_payload_json=p_json,
                    first_capture_id=batch.capture_id,
                    last_capture_id=batch.capture_id,
                    closed_capture_id=None,
                    closed_reason=None,
                )
            )
            restated_count += 1

    if is_complete:
        withdraw_floor = window_start + timedelta(days=_WITHDRAWAL_EDGE_BUFFER_DAYS)
        for rec_id, current in open_versions.items():
            if rec_id in delivered_by_id:
                continue
            try:
                stored_payload = json.loads(current.sanitized_payload_json)
                raw_date = stored_payload.get("date")
                tx_date = date.fromisoformat(str(raw_date)) if raw_date else None
            except (ValueError, TypeError):
                tx_date = None
            if (
                tx_date is not None
                and withdraw_floor <= tx_date <= window_end
                and not _date_in_ranges(tx_date, excluded_withdrawal_ranges)
            ):
                current.closed_capture_id = batch.capture_id
                current.closed_reason = "withdrawn"
                withdrawn_count += 1

    if to_insert:
        session.add_all(to_insert)
    session.flush()
    return TransactionVersionDiffResult(
        capture_id=batch.capture_id,
        new_versions=new_count,
        restated_versions=restated_count,
        withdrawn_versions=withdrawn_count,
        unchanged_versions=unchanged_count,
    )


def canonical_interval_provider(
    *,
    provider: str | None = None,
    source_format: str | None = None,
    source_reference: str | None = None,
    source_type: str | None = None,
) -> str:
    """Resolve one canonical provider key shared by live writes and interval backfill."""
    if provider and provider.strip():
        return provider.strip().lower()
    haystack = f"{source_format or ''} {source_reference or ''}".lower()
    if "plaid" in haystack:
        return "plaid"
    if "snaptrade" in haystack:
        return "snaptrade"
    return (source_type or "unknown").strip().lower()


def update_source_event_membership_intervals(
    session: Session,
    *,
    account_id: int,
    source_provider: str,
    delivery_seq: int,
    event_ids: Sequence[str],
    coverage_start: date | None = None,
    coverage_end: date | None = None,
    event_dates: Mapping[str, date] | None = None,
    excluded_closure_ranges: Sequence[tuple[date, date]] = (),
) -> tuple[int, int]:
    """Maintain exact contiguous-delivery run-length intervals in O(Changes).

    Each ``SourceEventMembershipInterval`` row encodes one contiguous run of
    ``PROVIDER_API`` deliveries ``[first_delivery_seq, last_delivery_seq]`` for
    ``(account_id, canonical_provider, source_event_id)``:
      * Unchanged events present in consecutive deliveries update
        ``last_delivery_seq`` in place (0 new rows).
      * Any open interval absent from the current delivery closes
        (``is_open=False``) at its previous ``last_delivery_seq`` so narrower
        rolling windows and gapped/empty deliveries reconstruct their exact
        ``source_event_set_sha256`` bit-for-bit.
      * Reappearing events open a new interval starting at ``delivery_seq``.
      * Provider restatement/withdrawal detection (including history-gap
        exclusion) is tracked separately in ``ProviderRecordVersion``.

    Returns ``(opened_count, closed_count)``.
    """
    _ = (coverage_start, coverage_end, event_dates, excluded_closure_ranges)
    canon_provider = canonical_interval_provider(provider=source_provider)
    present = set(event_ids)
    open_intervals = {
        row.source_event_id: row
        for row in session.scalars(
            select(SourceEventMembershipInterval).where(
                SourceEventMembershipInterval.account_id == account_id,
                SourceEventMembershipInterval.source_provider == canon_provider,
                SourceEventMembershipInterval.is_open.is_(True),
            )
        ).all()
    }
    now = datetime.now(UTC)
    opened = 0
    closed = 0
    to_add: list[SourceEventMembershipInterval] = []

    for ev_id in sorted(present):
        existing = open_intervals.get(ev_id)
        if existing is None:
            to_add.append(
                SourceEventMembershipInterval(
                    account_id=account_id,
                    source_provider=canon_provider,
                    source_event_id=ev_id,
                    first_delivery_seq=delivery_seq,
                    last_delivery_seq=delivery_seq,
                    is_open=True,
                    updated_at=now,
                )
            )
            opened += 1
        else:
            existing.last_delivery_seq = max(
                existing.last_delivery_seq or delivery_seq, delivery_seq
            )
            existing.updated_at = now

    for ev_id, existing in open_intervals.items():
        if ev_id not in present:
            existing.is_open = False
            existing.updated_at = now
            closed += 1

    if to_add:
        session.add_all(to_add)
    session.flush()
    return opened, closed


def _has_intervals_table(session: Session) -> bool:
    return bool(sa_inspect(session.connection()).has_table("source_event_membership_intervals"))


def _interval_event_pairs(
    session: Session,
    attestations: Sequence[CashFlowSourceAttestation],
) -> set[tuple[int, str]]:
    """Expand ``SourceEventMembershipInterval`` rows into ``(attestation_id, event_id)`` pairs."""
    if not attestations or not _has_intervals_table(session):
        return set()
    seqs_by_pair: dict[tuple[int, str], list[int]] = defaultdict(list)
    for att in attestations:
        if att.source_type != CashFlowSourceType.PROVIDER_API:
            continue
        prov = canonical_interval_provider(
            source_format=att.source_format,
            source_reference=att.source_reference,
            source_type=att.source_type,
        )
        seqs_by_pair[(att.account_id, prov)].append(att.attestation_id)
    if not seqs_by_pair:
        return set()
    for seq_list in seqs_by_pair.values():
        seq_list.sort()
    acct_ids = sorted({acct_id for acct_id, _ in seqs_by_pair})
    min_seq = min(seq_list[0] for seq_list in seqs_by_pair.values())
    max_seq = max(seq_list[-1] for seq_list in seqs_by_pair.values())

    pairs: set[tuple[int, str]] = set()
    for idx in range(0, len(acct_ids), 900):
        acct_chunk = acct_ids[idx : idx + 900]
        rows = session.execute(
            select(
                SourceEventMembershipInterval.account_id,
                SourceEventMembershipInterval.source_provider,
                SourceEventMembershipInterval.source_event_id,
                SourceEventMembershipInterval.first_delivery_seq,
                SourceEventMembershipInterval.last_delivery_seq,
            ).where(
                SourceEventMembershipInterval.account_id.in_(acct_chunk),
                SourceEventMembershipInterval.first_delivery_seq <= max_seq,
                or_(
                    SourceEventMembershipInterval.last_delivery_seq.is_(None),
                    SourceEventMembershipInterval.last_delivery_seq >= min_seq,
                ),
            )
        ).all()
        for acct_id, prov, ev_id, first_seq, last_seq in rows:
            seq_list = seqs_by_pair.get((int(acct_id), str(prov)))
            if not seq_list:
                continue
            lo = bisect_left(seq_list, int(first_seq))
            hi = len(seq_list) if last_seq is None else bisect_right(seq_list, int(last_seq))
            for att_id in seq_list[lo:hi]:
                pairs.add((att_id, str(ev_id)))
    return pairs


def load_attestation_event_pairs(
    session: Session,
    attestations: Sequence[CashFlowSourceAttestation] | Mapping[int, CashFlowSourceAttestation],
) -> list[tuple[int, str]]:
    """Resolve ``(attestation_id, source_event_id)`` membership for attestations.

    Unions O(Changes) ``SourceEventMembershipInterval`` runs (primary store for
    0037+ ``PROVIDER_API`` deliveries) with any uncompacted legacy
    ``CashFlowSourceAttestationEventLink`` rows.
    """
    att_list = (
        list(attestations.values()) if isinstance(attestations, Mapping) else list(attestations)
    )
    if not att_list:
        return []
    pairs = _interval_event_pairs(session, att_list)
    att_ids = sorted({att.attestation_id for att in att_list})
    for idx in range(0, len(att_ids), 900):
        att_chunk = att_ids[idx : idx + 900]
        for att_id, ev_id in session.execute(
            select(
                CashFlowSourceAttestationEventLink.attestation_id,
                CashFlowSourceAttestationEventLink.source_event_id,
            ).where(CashFlowSourceAttestationEventLink.attestation_id.in_(att_chunk))
        ).all():
            pairs.add((int(att_id), str(ev_id)))
    return sorted(pairs)


def load_event_attestation_memberships_for_events(
    session: Session,
    event_ids: Sequence[str],
    account_ids: frozenset[int],
) -> list[tuple[CashFlowSourceEvent, CashFlowSourceAttestation]]:
    """Resolve ``(event, attestation)`` memberships for page-scoped event IDs.

    Unions ``SourceEventMembershipInterval`` matches with any legacy
    ``CashFlowSourceAttestationEventLink`` joins so page queries remain O(page)
    without scanning full provenance history.
    """
    unique_event_ids = sorted(set(event_ids))
    if not unique_event_ids or not account_ids:
        return []

    found: dict[tuple[str, int], tuple[CashFlowSourceEvent, CashFlowSourceAttestation]] = {}

    if _has_intervals_table(session):
        events_by_id: dict[str, CashFlowSourceEvent] = {}
        intervals_by_pair: dict[tuple[int, str], list[tuple[str, int, int | None]]] = defaultdict(
            list
        )
        for idx in range(0, len(unique_event_ids), 900):
            ev_chunk = unique_event_ids[idx : idx + 900]
            for ev in session.scalars(
                select(CashFlowSourceEvent).where(CashFlowSourceEvent.source_event_id.in_(ev_chunk))
            ).all():
                events_by_id[ev.source_event_id] = ev
            for acct_id, prov, ev_id, first_seq, last_seq in session.execute(
                select(
                    SourceEventMembershipInterval.account_id,
                    SourceEventMembershipInterval.source_provider,
                    SourceEventMembershipInterval.source_event_id,
                    SourceEventMembershipInterval.first_delivery_seq,
                    SourceEventMembershipInterval.last_delivery_seq,
                ).where(
                    SourceEventMembershipInterval.source_event_id.in_(ev_chunk),
                    SourceEventMembershipInterval.account_id.in_(account_ids),
                )
            ).all():
                intervals_by_pair[(int(acct_id), str(prov))].append(
                    (
                        str(ev_id),
                        int(first_seq),
                        int(last_seq) if last_seq is not None else None,
                    )
                )
        if intervals_by_pair:
            matched_acct_ids = sorted({acct_id for acct_id, _ in intervals_by_pair})
            atts_by_pair: dict[tuple[int, str], list[CashFlowSourceAttestation]] = defaultdict(list)
            for idx in range(0, len(matched_acct_ids), 900):
                acct_chunk = matched_acct_ids[idx : idx + 900]
                for att in session.scalars(
                    select(CashFlowSourceAttestation)
                    .where(
                        CashFlowSourceAttestation.account_id.in_(acct_chunk),
                        CashFlowSourceAttestation.source_type == CashFlowSourceType.PROVIDER_API,
                    )
                    .order_by(CashFlowSourceAttestation.attestation_id)
                ).all():
                    prov = canonical_interval_provider(
                        source_format=att.source_format,
                        source_reference=att.source_reference,
                        source_type=att.source_type,
                    )
                    if (att.account_id, prov) in intervals_by_pair:
                        atts_by_pair[(att.account_id, prov)].append(att)
            for pair_key, pair_atts in atts_by_pair.items():
                att_ids_sorted = [att.attestation_id for att in pair_atts]
                for ev_id, first_seq, last_seq in intervals_by_pair[pair_key]:
                    ev = events_by_id.get(ev_id)
                    if ev is None:
                        continue
                    lo = bisect_left(att_ids_sorted, first_seq)
                    hi = (
                        len(att_ids_sorted)
                        if last_seq is None
                        else bisect_right(att_ids_sorted, last_seq)
                    )
                    for att in pair_atts[lo:hi]:
                        found[(ev_id, att.attestation_id)] = (ev, att)

    for idx in range(0, len(unique_event_ids), 900):
        ev_chunk = unique_event_ids[idx : idx + 900]
        for ev, att in session.execute(
            select(CashFlowSourceEvent, CashFlowSourceAttestation)
            .join(
                CashFlowSourceAttestationEventLink,
                CashFlowSourceAttestationEventLink.source_event_id
                == CashFlowSourceEvent.source_event_id,
            )
            .join(
                CashFlowSourceAttestation,
                CashFlowSourceAttestation.attestation_id
                == CashFlowSourceAttestationEventLink.attestation_id,
            )
            .where(CashFlowSourceEvent.source_event_id.in_(ev_chunk))
            .where(CashFlowSourceAttestation.account_id.in_(account_ids))
        ).all():
            found[(ev.source_event_id, att.attestation_id)] = (ev, att)

    return [found[k] for k in sorted(found)]


def compact_attestation_event_links_to_intervals(
    session: Session,
    *,
    prune_legacy_links: bool = True,
) -> int:
    """Idempotently rebuild ``source_event_membership_intervals`` and prune legacy links.

    Reconstructs each ``PROVIDER_API`` attestation's exact event set from the
    union of ``CashFlowSourceEvent.attestation_id``, legacy
    ``CashFlowSourceAttestationEventLink`` rows, and any live
    ``SourceEventMembershipInterval`` rows, deterministically replays them in
    ascending ``attestation_id`` order, verifies every ``source_event_set_sha256``
    digest matches interval-only reads, and (when ``prune_legacy_links=True``)
    deletes the redundant legacy link rows.
    """
    from portfolio_tracker.services.cashflow_source_coverage import (
        canonical_source_event_set_sha256,
    )

    if not _has_intervals_table(session):
        return 0
    attestations = session.scalars(
        select(CashFlowSourceAttestation)
        .where(CashFlowSourceAttestation.source_type == CashFlowSourceType.PROVIDER_API)
        .order_by(CashFlowSourceAttestation.attestation_id)
    ).all()
    if not attestations:
        return 0

    events_by_att: dict[int, set[str]] = defaultdict(set)
    for att_id, ev_id in load_attestation_event_pairs(session, attestations):
        events_by_att[att_id].add(ev_id)

    att_ids = [att.attestation_id for att in attestations]
    for idx in range(0, len(att_ids), 900):
        att_chunk = att_ids[idx : idx + 900]
        for att_id, ev_id in session.execute(
            select(
                CashFlowSourceEvent.attestation_id,
                CashFlowSourceEvent.source_event_id,
            ).where(CashFlowSourceEvent.attestation_id.in_(att_chunk))
        ).all():
            events_by_att[int(att_id)].add(str(ev_id))

    touched_pairs: set[tuple[int, str]] = {
        (
            att.account_id,
            canonical_interval_provider(
                source_format=att.source_format,
                source_reference=att.source_reference,
                source_type=att.source_type,
            ),
        )
        for att in attestations
    }
    for acct_id, prov_key in sorted(touched_pairs):
        session.execute(
            delete(SourceEventMembershipInterval).where(
                SourceEventMembershipInterval.account_id == acct_id,
                SourceEventMembershipInterval.source_provider == prov_key,
            )
        )
    session.flush()

    total_opened = 0
    for att in attestations:
        ev_ids = sorted(events_by_att.get(att.attestation_id, set()))
        provider_key = canonical_interval_provider(
            source_format=att.source_format,
            source_reference=att.source_reference,
            source_type=att.source_type,
        )
        opened, _ = update_source_event_membership_intervals(
            session,
            account_id=att.account_id,
            source_provider=provider_key,
            delivery_seq=att.attestation_id,
            event_ids=ev_ids,
        )
        total_opened += opened

    # Verify interval-only reads reproduce every attested source_event_set_sha256
    # before deleting any legacy CashFlowSourceAttestationEventLink rows.
    verified_pairs = _interval_event_pairs(session, attestations)
    rebuilt_by_att: dict[int, set[str]] = defaultdict(set)
    all_rebuilt_ev_ids: set[str] = set()
    for att_id, ev_id in verified_pairs:
        rebuilt_by_att[att_id].add(ev_id)
        all_rebuilt_ev_ids.add(ev_id)

    events_by_id: dict[str, CashFlowSourceEvent] = {}
    ev_id_list = sorted(all_rebuilt_ev_ids)
    for idx in range(0, len(ev_id_list), 900):
        ev_chunk = ev_id_list[idx : idx + 900]
        for ev in session.scalars(
            select(CashFlowSourceEvent).where(CashFlowSourceEvent.source_event_id.in_(ev_chunk))
        ).all():
            events_by_id[ev.source_event_id] = ev

    for att in attestations:
        if att.source_event_set_sha256 is None:
            continue
        rebuilt_evs = tuple(
            events_by_id[ev_id]
            for ev_id in sorted(rebuilt_by_att.get(att.attestation_id, set()))
            if ev_id in events_by_id
        )
        if canonical_source_event_set_sha256(rebuilt_evs) != att.source_event_set_sha256:
            raise RuntimeError(
                f"Interval compaction digest verification failed for attestation {att.attestation_id}"
            )

    if prune_legacy_links:
        for idx in range(0, len(att_ids), 900):
            att_chunk = att_ids[idx : idx + 900]
            session.execute(
                delete(CashFlowSourceAttestationEventLink).where(
                    CashFlowSourceAttestationEventLink.attestation_id.in_(att_chunk)
                )
            )
        session.flush()
    return total_opened

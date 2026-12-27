"""Epoch-published materialized daily account ledger and external-flow projection.

Computes the full default-universe daily ledger once per input change (typically
at the end of ``services/refresh.py``'s atomic Publish phase) and stores it in:
  * ``ledger_publications`` (singleton guard binding exact input fingerprint,
    methodology version, code fingerprint, and date bounds)
  * ``ledger_account_days`` (per-account market-day rows in exact integer micros)
  * ``published_external_flows`` (effective external-flow ledger projection)

Readers verify ``input_fingerprint_sha256`` and ``code_fingerprint`` before
trusting any materialized row; on any mismatch or out-of-range request, reads
fall back seamlessly to a live build and never serve stale data.
"""

from __future__ import annotations

import hashlib
import json
from collections import defaultdict
from collections.abc import Iterable
from dataclasses import dataclass
from datetime import UTC, date, datetime
from decimal import ROUND_HALF_EVEN, Decimal
from typing import Any, cast

from sqlalchemy import delete, func, select
from sqlalchemy.orm import Session

from portfolio_tracker.models import (
    AccountValuationObservation,
    CashFlowReconciliationDecision,
    CashFlowSourceAttestation,
    CashFlowSourceEvent,
    HoldingSnapshot,
    InvestmentTransaction,
    LedgerAccountDay,
    LedgerPublication,
    PublishedExternalFlow,
    Security,
)
from portfolio_tracker.services import external_flow_ledger
from portfolio_tracker.services.capture_store import load_attestation_event_pairs
from portfolio_tracker.services.cashflow_source_coverage import (
    canonical_decision_payload_sha256,
    canonical_source_event_set_sha256,
)
from portfolio_tracker.services.evidence import canonical_sha256
from portfolio_tracker.services.market_day import current_market_day, observation_market_day
from portfolio_tracker.services.owner_rulings import build_zero_value_date_rules
from portfolio_tracker.services.revision import (
    CURRENT_LEDGER_CODE_FINGERPRINT,
    compute_input_fingerprint,
)
from portfolio_tracker.services.splits import load_split_factors

LEDGER_PUBLICATION_METHODOLOGY_VERSION = "4"
_MICROS_QUANT = Decimal("0.000001")


class ProvenanceIntegrityError(RuntimeError):
    """Raised when stored provenance digests fail verification at publish time."""


@dataclass(frozen=True)
class ProvenanceDigestCheckResult:
    attestations_checked: int
    attestations_invalid: int
    decisions_checked: int
    decisions_invalid: int
    receipt_sha256: str

    @property
    def is_valid(self) -> bool:
        return self.attestations_invalid == 0 and self.decisions_invalid == 0


def _q_micros_str(value: Decimal) -> str:
    return str(Decimal(value).quantize(_MICROS_QUANT, rounding=ROUND_HALF_EVEN))


def _account_day_digest16(row: LedgerAccountDay) -> str:
    """Canonical 16-hex-char SHA-256 over all columns of one materialized account-day."""
    return canonical_sha256(
        {
            "v": "ledger_day.v1",
            "account_id": int(row.account_id),
            "market_day": row.market_day.isoformat(),
            "method": str(row.method),
            "value_micros": _q_micros_str(row.value_micros),
            "cash_micros": _q_micros_str(row.cash_micros),
            "error_micros": _q_micros_str(row.error_micros),
            "unbounded": bool(row.unbounded),
            "observation_key": row.observation_key,
            "positions_json": row.positions_json,
            "position_values_json": row.position_values_json,
            "faults_json": row.faults_json,
            "totals_exact_json": row.totals_exact_json,
        }
    )[:16]


def _external_flows_digest_sha256(rows: Iterable[PublishedExternalFlow]) -> str:
    """Canonical SHA-256 over all semantic columns of ``published_external_flows``."""
    ordered = sorted(
        rows,
        key=lambda row: (
            row.effective_date.isoformat(),
            str(row.flow_id),
            -1 if row.account_id is None else int(row.account_id),
            str(row.classification),
            _q_micros_str(row.signed_amount_micros),
            str(row.publication_revision),
            str(row.entry_json),
        ),
    )
    items = [
        {
            "publication_revision": str(row.publication_revision),
            "effective_date": row.effective_date.isoformat(),
            "flow_id": str(row.flow_id),
            "account_id": int(row.account_id) if row.account_id is not None else None,
            "classification": str(row.classification),
            "signed_amount_micros": _q_micros_str(row.signed_amount_micros),
            "entry_json": str(row.entry_json),
        }
        for row in ordered
    ]
    return canonical_sha256(
        {
            "v": "published_external_flows.v1",
            "count": len(items),
            "flows": items,
        }
    )


def _compute_publication_integrity_sha256(
    *,
    input_fingerprint_sha256: str,
    code_fingerprint: str,
    methodology_version: str,
    first_market_day: date | None,
    last_market_day: date | None,
    account_ids_json: str,
    metadata_json: str,
) -> str:
    metadata_sha256 = hashlib.sha256(metadata_json.encode("utf-8")).hexdigest()
    return canonical_sha256(
        {
            "version": "ledger_publication_integrity.v2",
            "input_fingerprint_sha256": input_fingerprint_sha256,
            "code_fingerprint": code_fingerprint,
            "methodology_version": methodology_version,
            "first_market_day": first_market_day.isoformat() if first_market_day else None,
            "last_market_day": last_market_day.isoformat() if last_market_day else None,
            "account_ids_json": account_ids_json,
            "metadata_sha256": metadata_sha256,
        }
    )


@dataclass(frozen=True)
class LedgerPublicationReceipt:
    publication_revision: str
    input_fingerprint_sha256: str
    first_market_day: date | None
    last_market_day: date | None
    account_count: int
    account_days_written: int
    external_flows_written: int
    integrity_receipt_sha256: str
    published_at: datetime


def verify_provenance_digests(session: Session) -> ProvenanceDigestCheckResult:
    """Verify stored attestation event-set and decision digests at publish time.

    Returns structured checked/invalid counts and a value-free receipt SHA-256.
    """
    attestations = {
        a.attestation_id: a for a in session.scalars(select(CashFlowSourceAttestation)).all()
    }
    events_by_id = {
        e.source_event_id: e for e in session.scalars(select(CashFlowSourceEvent)).all()
    }
    events_by_att: dict[int, dict[str, CashFlowSourceEvent]] = defaultdict(dict)
    for ev in events_by_id.values():
        events_by_att[ev.attestation_id][ev.source_event_id] = ev
    for att_id, ev_id in load_attestation_event_pairs(session, attestations):
        ev = events_by_id.get(ev_id)
        if ev is not None:
            events_by_att[att_id][ev_id] = ev

    att_checked = 0
    att_invalid = 0
    for att_id, att in attestations.items():
        if att.source_event_set_sha256 is None:
            continue
        att_checked += 1
        evs = tuple(events_by_att.get(att_id, {}).values())
        if att.source_event_set_sha256 != canonical_source_event_set_sha256(evs):
            att_invalid += 1

    dec_checked = 0
    dec_invalid = 0
    for dec in session.scalars(select(CashFlowReconciliationDecision)).all():
        dec_checked += 1
        if dec.decision_payload_sha256 != canonical_decision_payload_sha256(dec):
            dec_invalid += 1

    receipt_sha256 = canonical_sha256(
        {
            "version": "provenance_integrity_receipt.v1",
            "attestations_checked": att_checked,
            "attestations_invalid": att_invalid,
            "decisions_checked": dec_checked,
            "decisions_invalid": dec_invalid,
        }
    )
    return ProvenanceDigestCheckResult(
        attestations_checked=att_checked,
        attestations_invalid=att_invalid,
        decisions_checked=dec_checked,
        decisions_invalid=dec_invalid,
        receipt_sha256=receipt_sha256,
    )


def _earliest_history_day(session: Session, account_ids: frozenset[int]) -> date | None:
    if not account_ids:
        return None
    candidates: list[date] = []
    min_snap = session.scalar(
        select(func.min(HoldingSnapshot.snapshot_date)).where(
            HoldingSnapshot.account_id.in_(account_ids)
        )
    )
    if min_snap is not None:
        # A snapshot labelled L can carry market day L-1.
        candidates.append(date.fromordinal(max(1, min_snap.toordinal() - 1)))
    min_tx = session.scalar(
        select(func.min(InvestmentTransaction.date)).where(
            InvestmentTransaction.account_id.in_(account_ids)
        )
    )
    if min_tx is not None:
        candidates.append(min_tx)
    for obs in session.scalars(
        select(AccountValuationObservation).where(
            AccountValuationObservation.account_id.in_(account_ids)
        )
    ).all():
        candidates.append(observation_market_day(obs))
    return min(candidates) if candidates else None


def publish_ledger(
    session: Session,
    *,
    start_date: date | None = None,
    end_date: date | None = None,
) -> LedgerPublicationReceipt:
    """Compute and atomically persist the materialized daily ledger + flows.

    Caller owns commit (or uses ``begin_immediate``). Does not mutate any source
    evidence table.
    """
    from portfolio_tracker.services.account_ledger import (
        build_account_ledger,
        ledger_account_ids,
    )

    resolved_end = end_date or current_market_day()
    accts = ledger_account_ids(session, date.min, resolved_end)
    resolved_start = start_date or _earliest_history_day(session, accts) or resolved_end
    if resolved_start > resolved_end:
        resolved_start = resolved_end

    prov_check = verify_provenance_digests(session)
    if not prov_check.is_valid:
        raise ProvenanceIntegrityError(
            "Refusing to publish ledger with invalid provenance digests "
            f"(attestations_invalid={prov_check.attestations_invalid}, "
            f"decisions_invalid={prov_check.decisions_invalid})"
        )
    input_fp = compute_input_fingerprint(session)
    pub_rev = f"rev-{input_fp[:16]}"
    now = datetime.now(UTC)

    ledger = build_account_ledger(
        session,
        resolved_start,
        resolved_end,
        account_ids=accts,
        exclude_index_etfs=False,
        ignore_statements_on_rebuilt=False,
        use_published=False,
    )
    flow_ledger = external_flow_ledger.build_external_flow_ledger(
        session,
        date.min,
        resolved_end,
        account_ids=accts,
    )

    session.execute(delete(LedgerAccountDay))
    session.execute(delete(PublishedExternalFlow))
    session.execute(delete(LedgerPublication))

    day_rows: list[LedgerAccountDay] = []
    day_digests_by_acct: dict[str, str] = {}
    for aid in sorted(ledger.days):
        acct_digests: list[str] = []
        for mday, acct_day in sorted(ledger.days[aid].items()):
            row = LedgerAccountDay(
                account_id=aid,
                market_day=mday,
                method=acct_day.method,
                value_micros=acct_day.value,
                cash_micros=acct_day.cash,
                error_micros=acct_day.error_usd,
                unbounded=acct_day.unbounded,
                observation_key=acct_day.observation_key,
                positions_json=json.dumps(
                    {k: str(v) for k, v in sorted(acct_day.positions.items())},
                    separators=(",", ":"),
                ),
                position_values_json=json.dumps(
                    {k: str(v) for k, v in sorted(acct_day.position_values.items())},
                    separators=(",", ":"),
                ),
                faults_json=json.dumps(
                    [
                        {
                            "account_id": f.account_id,
                            "kind": f.kind,
                            "start_date": f.start_date.isoformat(),
                            "end_date": f.end_date.isoformat(),
                            "amount_usd": str(f.amount_usd),
                            "detail": f.detail,
                        }
                        for f in acct_day.faults
                    ],
                    separators=(",", ":"),
                ),
                totals_exact_json=json.dumps(
                    {
                        "value": str(acct_day.value),
                        "cash": str(acct_day.cash),
                        "error_usd": str(acct_day.error_usd),
                    },
                    separators=(",", ":"),
                ),
            )
            day_rows.append(row)
            acct_digests.append(_account_day_digest16(row))
        day_digests_by_acct[str(aid)] = "".join(acct_digests)
    if day_rows:
        session.add_all(day_rows)

    flow_rows: list[PublishedExternalFlow] = []
    for entry in flow_ledger.entries:
        flow_rows.append(
            PublishedExternalFlow(
                publication_revision=pub_rev,
                effective_date=entry.date,
                flow_id=entry.flow_id,
                account_id=entry.account_id,
                classification=entry.classification,
                signed_amount_micros=entry.signed_external_amount,
                entry_json=json.dumps(
                    {
                        "flow_id": entry.flow_id,
                        "date": entry.date.isoformat(),
                        "source_kind": entry.source_kind,
                        "source_provider": entry.source_provider,
                        "signed_external_amount": str(entry.signed_external_amount),
                        "classification": entry.classification,
                        "classification_source": entry.classification_source,
                        "classification_rule": entry.classification_rule,
                        "currency": entry.currency,
                        "transaction_id": entry.transaction_id,
                        "account_id": entry.account_id,
                    },
                    separators=(",", ":"),
                ),
            )
        )
    if flow_rows:
        session.add_all(flow_rows)

    metadata = {
        "opened_on": {str(aid): d.isoformat() for aid, d in sorted(ledger.opened_on.items())},
        "is_option_key": dict(sorted(ledger.is_option_key.items())),
        "key_name": dict(sorted(ledger.key_name.items())),
        "key_security_ids": {
            k: sorted(sids) for k, sids in sorted(ledger.key_security_ids.items())
        },
        "inferred_drips": [
            {
                "account_id": ev.account_id,
                "date": ev.date.isoformat(),
                "holding_key": ev.holding_key,
                "quantity_delta": str(ev.quantity_delta),
                "capital_flow": str(ev.capital_flow),
            }
            for ev in ledger.inferred_drips
        ],
        "first_own_snapshot": {
            str(aid): (d.isoformat() if d is not None else None)
            for aid, d in sorted(ledger.first_own_snapshot.items())
        },
        "last_own_snapshot": {
            str(aid): (d.isoformat() if d is not None else None)
            for aid, d in sorted(ledger.last_own_snapshot.items())
        },
        "provider_capture_date_only": ledger.provider_capture_date_only,
        "adjustments": [
            {
                "account_id": a.account_id,
                "kind": a.kind,
                "date": a.date.isoformat(),
                "detail": a.detail,
                "source_record_id": a.source_record_id,
            }
            for a in ledger.adjustments
        ],
        "provenance_check": {
            "attestations_checked": prov_check.attestations_checked,
            "attestations_invalid": prov_check.attestations_invalid,
            "decisions_checked": prov_check.decisions_checked,
            "decisions_invalid": prov_check.decisions_invalid,
            "receipt_sha256": prov_check.receipt_sha256,
        },
        "day_row_digests_hex16": day_digests_by_acct,
        "external_flows_count": len(flow_rows),
        "external_flows_digest_sha256": _external_flows_digest_sha256(flow_rows),
    }

    pub_first_day = resolved_start if accts else None
    pub_last_day = resolved_end if accts else None
    account_ids_json = json.dumps(sorted(accts))
    metadata_json = json.dumps(metadata, sort_keys=True, separators=(",", ":"))
    integrity_receipt = _compute_publication_integrity_sha256(
        input_fingerprint_sha256=input_fp,
        code_fingerprint=CURRENT_LEDGER_CODE_FINGERPRINT,
        methodology_version=LEDGER_PUBLICATION_METHODOLOGY_VERSION,
        first_market_day=pub_first_day,
        last_market_day=pub_last_day,
        account_ids_json=account_ids_json,
        metadata_json=metadata_json,
    )

    pub = LedgerPublication(
        singleton_id=1,
        publication_revision=pub_rev,
        input_fingerprint_sha256=input_fp,
        methodology_version=LEDGER_PUBLICATION_METHODOLOGY_VERSION,
        code_fingerprint=CURRENT_LEDGER_CODE_FINGERPRINT,
        first_market_day=pub_first_day,
        last_market_day=pub_last_day,
        account_ids_json=account_ids_json,
        metadata_json=metadata_json,
        integrity_receipt_sha256=integrity_receipt,
        published_at=now,
    )
    session.add(pub)
    session.flush()

    return LedgerPublicationReceipt(
        publication_revision=pub_rev,
        input_fingerprint_sha256=input_fp,
        first_market_day=pub.first_market_day,
        last_market_day=pub.last_market_day,
        account_count=len(accts),
        account_days_written=len(day_rows),
        external_flows_written=len(flow_rows),
        integrity_receipt_sha256=integrity_receipt,
        published_at=now,
    )


def load_published_ledger(
    session: Session,
    *,
    start_date: date,
    end_date: date,
    account_ids: frozenset[int],
    expected_input_fingerprint: str,
) -> Any | None:
    """Hydrate an ``AccountLedger`` from ``ledger_account_days`` if current & in range.

    Returns ``None`` on any fingerprint, code, account-set, or date-range mismatch
    so callers fail closed to a live build.
    """
    from portfolio_tracker.services.account_ledger import (
        AccountDay,
        AccountLedger,
        AdjustmentKind,
        InferredDripEvent,
        LedgerAdjustment,
        LedgerFault,
        LedgerMethod,
        _build_holding_keys,  # pyright: ignore[reportPrivateUsage]
        _build_tx_index,  # pyright: ignore[reportPrivateUsage]
        _detach_security,  # pyright: ignore[reportPrivateUsage]
        _detach_transaction,  # pyright: ignore[reportPrivateUsage]
        _PriceResolver,  # pyright: ignore[reportPrivateUsage]
        is_cash_equivalent_security,
    )

    if not account_ids or end_date < start_date:
        return None

    try:
        pub = session.get(LedgerPublication, 1)
    except Exception:
        return None
    if pub is None:
        return None
    if (
        pub.input_fingerprint_sha256 != expected_input_fingerprint
        or pub.code_fingerprint != CURRENT_LEDGER_CODE_FINGERPRINT
        or pub.methodology_version != LEDGER_PUBLICATION_METHODOLOGY_VERSION
        or pub.first_market_day is None
        or pub.last_market_day is None
        or pub.integrity_receipt_sha256 is None
    ):
        return None

    expected_integrity = _compute_publication_integrity_sha256(
        input_fingerprint_sha256=pub.input_fingerprint_sha256,
        code_fingerprint=pub.code_fingerprint,
        methodology_version=pub.methodology_version,
        first_market_day=pub.first_market_day,
        last_market_day=pub.last_market_day,
        account_ids_json=pub.account_ids_json,
        metadata_json=pub.metadata_json,
    )
    if pub.integrity_receipt_sha256 != expected_integrity:
        return None

    try:
        meta = cast(dict[str, Any], json.loads(pub.metadata_json))
    except ValueError:
        return None
    prov_meta = meta.get("provenance_check")
    if (
        not isinstance(prov_meta, dict)
        or prov_meta.get("attestations_invalid") != 0
        or prov_meta.get("decisions_invalid") != 0
    ):
        return None
    day_digests_raw = meta.get("day_row_digests_hex16")
    if not isinstance(day_digests_raw, dict):
        return None
    day_digests_by_acct = cast(dict[str, str], day_digests_raw)

    expected_flows_count = meta.get("external_flows_count")
    expected_flows_digest = meta.get("external_flows_digest_sha256")
    if (
        isinstance(expected_flows_count, bool)
        or not isinstance(expected_flows_count, int)
        or expected_flows_count < 0
        or not isinstance(expected_flows_digest, str)
        or len(expected_flows_digest) != 64
    ):
        return None

    stored_flows = session.scalars(select(PublishedExternalFlow)).all()
    if (
        len(stored_flows) != expected_flows_count
        or _external_flows_digest_sha256(stored_flows) != expected_flows_digest
    ):
        return None

    published_accts = frozenset(int(a) for a in json.loads(pub.account_ids_json))
    if not account_ids <= published_accts:
        return None
    effective_start = (
        max(start_date, pub.first_market_day) if start_date == date.min else start_date
    )
    if effective_start < pub.first_market_day or end_date > pub.last_market_day:
        return None

    stored_days = session.scalars(
        select(LedgerAccountDay).where(
            LedgerAccountDay.account_id.in_(account_ids),
            LedgerAccountDay.market_day >= effective_start,
            LedgerAccountDay.market_day <= end_date,
        )
    ).all()

    days_map: dict[int, dict[date, AccountDay]] = defaultdict(dict)
    for row in stored_days:
        acct_hex = day_digests_by_acct.get(str(row.account_id))
        day_offset = (row.market_day - pub.first_market_day).days
        if not isinstance(acct_hex, str) or day_offset < 0:
            return None
        expected_row_hex16 = acct_hex[day_offset * 16 : (day_offset + 1) * 16]
        if len(expected_row_hex16) != 16 or _account_day_digest16(row) != expected_row_hex16:
            return None
        pos_raw = cast(dict[str, str], json.loads(row.positions_json))
        val_raw = cast(dict[str, str], json.loads(row.position_values_json))
        faults_raw = cast(list[dict[str, Any]], json.loads(row.faults_json))
        faults = tuple(
            LedgerFault(
                account_id=int(f["account_id"]),
                kind=str(f["kind"]),
                start_date=date.fromisoformat(str(f["start_date"])),
                end_date=date.fromisoformat(str(f["end_date"])),
                amount_usd=Decimal(str(f["amount_usd"])),
                detail=str(f["detail"]),
            )
            for f in faults_raw
        )
        totals_exact: dict[str, str] | None = (
            cast(dict[str, str], json.loads(row.totals_exact_json))
            if row.totals_exact_json
            else None
        )
        exact_cash = (
            Decimal(totals_exact["cash"])
            if totals_exact is not None and "cash" in totals_exact
            else Decimal(row.cash_micros)
        )
        exact_value = (
            Decimal(totals_exact["value"])
            if totals_exact is not None and "value" in totals_exact
            else Decimal(row.value_micros)
        )
        exact_error = (
            Decimal(totals_exact["error_usd"])
            if totals_exact is not None and "error_usd" in totals_exact
            else Decimal(row.error_micros)
        )
        days_map[row.account_id][row.market_day] = AccountDay(
            account_id=row.account_id,
            day=row.market_day,
            positions={k: Decimal(v) for k, v in pos_raw.items()},
            position_values={k: Decimal(v) for k, v in val_raw.items()},
            cash=exact_cash,
            value=exact_value,
            method=cast(LedgerMethod, row.method),
            error_usd=exact_error,
            faults=faults,
            observation_key=row.observation_key,
            unbounded=bool(row.unbounded),
        )

    expected_days = (end_date - effective_start).days + 1
    if any(len(days_map.get(aid, {})) != expected_days for aid in account_ids):
        return None

    opened_on = {
        int(k): date.fromisoformat(str(v))
        for k, v in cast(dict[str, str], meta.get("opened_on", {})).items()
        if int(k) in account_ids
    }
    first_own_snapshot = {
        int(k): (date.fromisoformat(str(v)) if v is not None else None)
        for k, v in cast(dict[str, str | None], meta.get("first_own_snapshot", {})).items()
        if int(k) in account_ids
    }
    last_own_snapshot = {
        int(k): (date.fromisoformat(str(v)) if v is not None else None)
        for k, v in cast(dict[str, str | None], meta.get("last_own_snapshot", {})).items()
        if int(k) in account_ids
    }
    is_option_key = {
        str(k): bool(v) for k, v in cast(dict[str, bool], meta.get("is_option_key", {})).items()
    }
    key_name = {
        str(k): (str(v) if v is not None else None)
        for k, v in cast(dict[str, str | None], meta.get("key_name", {})).items()
    }
    key_security_ids = {
        str(k): frozenset(int(sid) for sid in sids)
        for k, sids in cast(dict[str, list[int]], meta.get("key_security_ids", {})).items()
    }
    inferred_drips = tuple(
        InferredDripEvent(
            account_id=int(ev["account_id"]),
            date=date.fromisoformat(str(ev["date"])),
            holding_key=str(ev["holding_key"]),
            quantity_delta=Decimal(str(ev["quantity_delta"])),
            capital_flow=Decimal(str(ev["capital_flow"])),
        )
        for ev in cast(list[dict[str, Any]], meta.get("inferred_drips", []))
        if int(ev["account_id"]) in account_ids
        and effective_start <= date.fromisoformat(str(ev["date"])) <= end_date
    )
    adjustments = tuple(
        LedgerAdjustment(
            account_id=int(a["account_id"]),
            kind=cast(AdjustmentKind, a["kind"]),
            date=date.fromisoformat(str(a["date"])),
            detail=str(a["detail"]),
            source_record_id=(
                str(a["source_record_id"]) if a.get("source_record_id") is not None else None
            ),
        )
        for a in cast(list[dict[str, Any]], meta.get("adjustments", []))
        if int(a["account_id"]) in account_ids
    )

    # Hydrate lightweight supporting structures needed by bridges & position_alpha
    # without re-running daily valuation loops.
    all_txs = [
        _detach_transaction(tx)
        for tx in session.scalars(
            select(InvestmentTransaction).where(InvestmentTransaction.account_id.in_(account_ids))
        )
    ]
    referenced_sids = {sid for sids in key_security_ids.values() for sid in sids} | {
        tx.security_id for tx in all_txs if tx.security_id is not None
    }
    securities = (
        {
            s.security_id: _detach_security(s)
            for s in session.scalars(
                select(Security).where(Security.security_id.in_(referenced_sids))
            )
        }
        if referenced_sids
        else {}
    )
    cash_ids = frozenset(sid for sid, sec in securities.items() if is_cash_equivalent_security(sec))
    key_for_sid, key_to_sids, _, _ = _build_holding_keys(session, securities)
    split_factors = load_split_factors(session, set(securities) - cash_ids)
    tx_index = _build_tx_index(
        session, account_ids, securities, key_for_sid, cash_ids, split_factors, all_txs
    )
    prices = _PriceResolver(session, securities, key_to_sids, effective_start, end_date)
    date_rules = build_zero_value_date_rules(session, end_date)

    return AccountLedger(
        start_date=start_date,
        end_date=end_date,
        account_ids=account_ids,
        days={aid: dict(days_map[aid]) for aid in account_ids},
        opened_on=opened_on,
        is_option_key=is_option_key,
        key_name=key_name,
        key_security_ids=key_security_ids,
        inferred_drips=inferred_drips,
        date_rules=date_rules,
        first_own_snapshot=first_own_snapshot,
        last_own_snapshot=last_own_snapshot,
        tx_index=tx_index,
        securities=securities,
        prices=prices,
        provider_capture_date_only=bool(meta.get("provider_capture_date_only", False)),
        adjustments=adjustments,
    )

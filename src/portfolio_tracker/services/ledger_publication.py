"""Epoch-published materialized daily account ledger and external-flow projection.

Computes the full default-universe daily ledger once per input change (typically
at the end of ``services/refresh.py``'s atomic Publish phase) and stores it in:
  * ``ledger_publications`` (singleton guard binding exact input fingerprint,
    methodology version, code fingerprint, and date bounds)
  * ``ledger_account_days`` (per-account market-day rows in exact integer micros)
  * ``published_external_flows`` (effective external-flow ledger projection)

Readers trust the materialized rows when ``input_fingerprint_sha256``,
``code_fingerprint``, and ``methodology_version`` all match and the header
receipt is intact. On any mismatch or out-of-range request, reads fall back to
a live build and never serve stale data.
"""

from __future__ import annotations

import hashlib
import json
from collections import defaultdict
from dataclasses import dataclass, fields
from datetime import UTC, date, datetime
from decimal import Decimal
from typing import Any, cast

from sqlalchemy import delete, func, select
from sqlalchemy.orm import Session

from portfolio_tracker.models import (
    AccountValuationObservation,
    HoldingSnapshot,
    InvestmentTransaction,
    LedgerAccountDay,
    LedgerPublication,
    PublishedExternalFlow,
    Security,
)
from portfolio_tracker.services import external_flow_ledger
from portfolio_tracker.services.evidence import canonical_sha256
from portfolio_tracker.services.market_day import current_market_day, observation_market_day
from portfolio_tracker.services.owner_rulings import build_zero_value_date_rules
from portfolio_tracker.services.revision import (
    CURRENT_LEDGER_CODE_FINGERPRINT,
    compute_input_fingerprint,
)
from portfolio_tracker.services.splits import load_split_factors

LEDGER_PUBLICATION_METHODOLOGY_VERSION = "5"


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


def _entry_to_json(entry: external_flow_ledger.ExternalFlowEntry) -> str:
    """Serialize every entry field losslessly; a new field is included automatically."""

    def encode(value: Any) -> Any:
        if isinstance(value, Decimal):
            return str(value)
        if isinstance(value, date):
            return value.isoformat()
        return value

    return json.dumps(
        {f.name: encode(getattr(entry, f.name)) for f in fields(entry)}, separators=(",", ":")
    )


def _entry_from_json(entry_json: str) -> external_flow_ledger.ExternalFlowEntry:
    raw = cast(dict[str, Any], json.loads(entry_json))
    for name in ("signed_external_amount", "amount", "valuation_price"):
        if raw[name] is not None:
            raw[name] = Decimal(raw[name])
    for name in ("date", "valuation_price_date"):
        if raw[name] is not None:
            raw[name] = date.fromisoformat(raw[name])
    for name, value in raw.items():
        if isinstance(value, list):
            raw[name] = tuple(cast(list[Any], value))
    return external_flow_ledger.ExternalFlowEntry(**raw)


def _rule_resolution_from_meta(raw: dict[str, Any]) -> external_flow_ledger.RuleResolution:
    values: dict[str, Any] = {**raw, "event_date": date.fromisoformat(raw["event_date"])}
    return external_flow_ledger.RuleResolution(**values)


def _external_flow_meta(
    session: Session, ledger: external_flow_ledger.ExternalFlowLedger
) -> dict[str, Any]:
    """Describe the full-history flow ledger; an incomplete one is never served."""
    meta: dict[str, Any] = {
        "issues_count": len(ledger.issues),
        "provenance_target_ids": sorted(ledger.provenance_target_ids),
        "provenance_transaction_classifications": [
            [tx_id, classification]
            for tx_id, classification in ledger.provenance_transaction_classifications
        ],
        "rule_resolutions": [
            {
                "source_event_id": resolution.source_event_id,
                "rule": resolution.rule,
                "classification": resolution.classification,
                "record_transaction_id": resolution.record_transaction_id,
                "event_date": resolution.event_date.isoformat(),
            }
            for resolution in ledger.rule_resolutions
        ],
    }
    if ledger.issues:
        return meta
    evidence = external_flow_ledger.full_history_window_evidence(session, ledger)
    meta["window_evidence"] = {
        "classification_dates": {
            tx_id: day.isoformat() for tx_id, day in evidence.classification_dates.items()
        },
        "rule_resolution_dates": [
            [event_day.isoformat(), record_day.isoformat()]
            for event_day, record_day in evidence.rule_resolution_dates
        ],
        "share_transfer_match_spans": [
            [first.isoformat(), last.isoformat()]
            for first, last in evidence.share_transfer_match_spans
        ],
        "rule_windows_stable": evidence.rule_windows_stable,
        "covers_all_events": evidence.covers_all_events,
    }
    return meta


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
        use_published=False,
    )
    flow_meta = _external_flow_meta(session, flow_ledger)

    session.execute(delete(LedgerAccountDay))
    session.execute(delete(PublishedExternalFlow))
    session.execute(delete(LedgerPublication))

    day_rows: list[LedgerAccountDay] = []
    for aid in sorted(ledger.days):
        for mday, acct_day in sorted(ledger.days[aid].items()):
            day_rows.append(
                LedgerAccountDay(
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
            )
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
                entry_json=_entry_to_json(entry),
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
        "external_flow_ledger_meta": flow_meta,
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


def _load_current_publication(
    session: Session, expected_input_fingerprint: str
) -> tuple[LedgerPublication, dict[str, Any]] | None:
    """Return the publication header and metadata only when both are current and intact."""
    try:
        pub = session.get(LedgerPublication, 1)
    except Exception:
        return None
    if (
        pub is None
        or pub.input_fingerprint_sha256 != expected_input_fingerprint
        or pub.code_fingerprint != CURRENT_LEDGER_CODE_FINGERPRINT
        or pub.methodology_version != LEDGER_PUBLICATION_METHODOLOGY_VERSION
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
        return pub, cast(dict[str, Any], json.loads(pub.metadata_json))
    except ValueError:
        return None


def _load_complete_flow_meta(
    session: Session, account_ids: frozenset[int], expected_input_fingerprint: str
) -> tuple[date, dict[str, Any]] | None:
    """Return the last published day and flow metadata for exactly these accounts."""
    if not account_ids:
        return None
    current = _load_current_publication(session, expected_input_fingerprint)
    if current is None:
        return None
    pub, meta = current
    flow_meta = cast(dict[str, Any], meta.get("external_flow_ledger_meta") or {})
    if (
        pub.last_market_day is None
        or account_ids != frozenset(int(a) for a in json.loads(pub.account_ids_json))
        or flow_meta.get("issues_count") != 0
        or not flow_meta["window_evidence"]["rule_windows_stable"]
    ):
        return None
    return pub.last_market_day, flow_meta


def load_published_external_flow_ledger(
    session: Session,
    *,
    start_date: date,
    end_date: date,
    account_ids: frozenset[int],
    expected_input_fingerprint: str,
) -> Any | None:
    """Hydrate the ``ExternalFlowLedger`` for ``(start_date, end_date]`` if current.

    Returns ``None`` when the publication is stale, incomplete, out of range,
    or for another account set, and when a window edge separates rows that the
    live build reads together. Callers then build live.
    """
    if end_date < start_date:
        return None
    current = _load_complete_flow_meta(session, account_ids, expected_input_fingerprint)
    if current is None:
        return None
    last_day, flow_meta = current
    if end_date > last_day:
        return None

    def in_window(day: date) -> bool:
        return start_date < day <= end_date

    def edge_splits(first: date, last: date) -> bool:
        return first <= start_date < last or first <= end_date < last

    evidence = cast(dict[str, Any], flow_meta["window_evidence"])
    rule_dates = [
        (date.fromisoformat(event_day), date.fromisoformat(record_day))
        for event_day, record_day in cast(list[list[str]], evidence["rule_resolution_dates"])
    ]
    match_spans = [
        (date.fromisoformat(first), date.fromisoformat(last))
        for first, last in cast(list[list[str]], evidence["share_transfer_match_spans"])
    ]
    if any(edge_splits(*span) for span in match_spans) or any(
        edge_splits(min(days), max(days)) for days in rule_dates
    ):
        return None

    classification_dates = cast(dict[str, str], evidence["classification_dates"])
    entry_rows = session.scalars(
        select(PublishedExternalFlow.entry_json)
        .where(
            PublishedExternalFlow.effective_date > start_date,
            PublishedExternalFlow.effective_date <= end_date,
        )
        .order_by(PublishedExternalFlow.flow_ord)
    ).all()
    return external_flow_ledger.ExternalFlowLedger(
        start_date=start_date,
        end_date=end_date,
        account_ids=account_ids,
        entries=tuple(_entry_from_json(raw) for raw in entry_rows),
        provenance_target_ids=frozenset(cast(list[str], flow_meta["provenance_target_ids"])),
        provenance_transaction_classifications=tuple(
            (tx_id, classification)
            for tx_id, classification in cast(
                list[list[str]], flow_meta["provenance_transaction_classifications"]
            )
            if in_window(date.fromisoformat(classification_dates[tx_id]))
        ),
        rule_resolutions=tuple(
            _rule_resolution_from_meta(raw)
            for raw, (event_day, _record_day) in zip(
                cast(list[dict[str, Any]], flow_meta["rule_resolutions"]), rule_dates, strict=True
            )
            if in_window(event_day)
        ),
    )


def load_published_provenance_classifications(
    session: Session,
    *,
    account_ids: frozenset[int],
    expected_input_fingerprint: str,
) -> tuple[frozenset[str], dict[str, str]] | None:
    """Return ``(managed_ids, canonical)`` for the undated page classifier.

    Managed transactions take their classification from ``canonical`` and never
    from an override or heuristic. A managed ID absent from ``canonical`` has no
    operative classification.
    """
    current = _load_complete_flow_meta(session, account_ids, expected_input_fingerprint)
    if current is None:
        return None
    _last_day, flow_meta = current
    if not flow_meta["window_evidence"]["covers_all_events"]:
        return None
    canonical = {
        tx_id: classification
        for tx_id, classification in cast(
            list[list[str]], flow_meta["provenance_transaction_classifications"]
        )
    }
    rule_canonical: dict[str, str] = {}
    for resolution in cast(list[dict[str, str]], flow_meta["rule_resolutions"]):
        record_id, classification = (
            resolution["record_transaction_id"],
            resolution["classification"],
        )
        if rule_canonical.setdefault(record_id, classification) != classification:
            return None
    managed_ids = frozenset(cast(list[str], flow_meta["provenance_target_ids"]))
    return managed_ids | rule_canonical.keys(), {**rule_canonical, **canonical}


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

    current = _load_current_publication(session, expected_input_fingerprint)
    if current is None:
        return None
    pub, meta = current
    if pub.first_market_day is None or pub.last_market_day is None:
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

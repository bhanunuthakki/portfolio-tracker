"""Canonical external-cashflow projection for whole-portfolio returns.

The persisted authorities remain the normalized transaction, owner override,
historical price, and holding-snapshot tables.  This module is a derived,
read-only ledger over those authorities; it deliberately adds no second store.

Both Modified Dietz performance and the explanatory ``/api/v1/cash-flows``
resource consume this projection so classification, synthesized share-transfer
valuations, account scope, and window totals cannot drift between them.
"""

from __future__ import annotations

from collections import defaultdict
from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from datetime import date, timedelta
from decimal import Decimal
from typing import Literal, TypeVar, cast

from sqlalchemy import or_, select
from sqlalchemy.orm import Session

from portfolio_tracker.models import (
    Account,
    CashFlowReconciliationDecision,
    CashFlowSourceAttestation,
    CashFlowSourceEvent,
    InvestmentTransaction,
    InvestmentTransactionType,
    Item,
    Price,
    Security,
    TransactionOverride,
)
from portfolio_tracker.services._price_series import SortedPriceSeries
from portfolio_tracker.services._session_cache import get_session_cache
from portfolio_tracker.services.active_items import valued_account_ids
from portfolio_tracker.services.capture_store import (
    load_attestation_event_pairs,
    load_event_attestation_memberships_for_events,
)
from portfolio_tracker.services.cashflow_source_coverage import (
    canonical_decision_payload_sha256,
    canonical_source_event_set_sha256,
    decision_date_basis_matches_source,
)
from portfolio_tracker.services.provider_decision_rules import RuleResolution as RuleResolution
from portfolio_tracker.services.provider_decision_rules import (
    resolve_events as resolve_events_by_rule,
)
from portfolio_tracker.services.revision import get_portfolio_revision
from portfolio_tracker.services.revision_cache import domain_cache
from portfolio_tracker.services.splits import load_split_factors

_TextT = TypeVar("_TextT", bound=str)


def _empty_event_sets() -> set[tuple[int, str, int]]:
    return set()


def _empty_decision_digests() -> set[tuple[str, str]]:
    return set()


FlowClassification = Literal["external_in", "external_out", "internal"]
ClassificationSource = Literal[
    "override",
    "heuristic",
    "derived_share_transfer_net",
    "reconciliation_decision",
]
FlowSourceKind = Literal["transaction", "share_transfer_valuation"]
ValuationPriceSource = Literal["historical_close"]
TransactionOrigin = Literal[
    "aggregator_transaction",
    "statement_supplement",
    "derived_share_transfer",
]
DecisionAuthority = Literal["provider", "brokerage_statement", "owner_approved"]
DecisionConfidence = Literal["exact", "high", "provisional"]
EffectiveDateBasis = Literal[
    "source_activity",
    "source_process",
    "source_settlement",
    "provider_posting",
    "owner_resolved",
]
ExternalFlowIssueCode = Literal[
    "share_transfer_missing_security",
    "share_transfer_missing_ticker",
    "share_transfer_price_unavailable",
    "provenance_current_decision_missing",
    "provenance_current_decision_conflict",
    "provenance_current_decision_unapproved",
    "provenance_current_decision_unresolved",
    "provenance_current_decision_provisional",
    "provenance_target_transaction_missing",
    "provenance_target_transaction_account_mismatch",
    "provenance_target_transaction_economics_mismatch",
    "provenance_transaction_target_conflict",
    "provenance_decision_payload_digest_mismatch",
    "provenance_source_event_set_digest_mismatch",
    "provenance_effective_date_basis_mismatch",
    "provenance_rule_resolution_mismatch",
]

_INTERNAL_TRANSFER_SUBTYPES: frozenset[str] = frozenset(
    {"assignment", "exercise", "merger", "spin off", "split", "stock distribution"}
)
_INFLOW_CASH_SUBTYPES: frozenset[str] = frozenset(
    {"deposit", "contribution", "rollover", "wire", "ach"}
)
_OUTFLOW_CASH_SUBTYPES: frozenset[str] = frozenset({"withdrawal"})
_AMBIGUOUS_CASH_SUBTYPES: frozenset[str] = frozenset({"transfer"})
_SHARE_TRANSFER_SUBTYPES: frozenset[str] = frozenset(
    {"external_asset_transfer_in", "external_asset_transfer_out"}
)


@dataclass(frozen=True)
class ClassificationDecision:
    classification: FlowClassification
    signed_external_amount: Decimal
    source: Literal["override", "heuristic"]
    rule: str


@dataclass(frozen=True)
class ExternalFlowEntry:
    """One explainable event in the derived whole-portfolio flow ledger."""

    flow_id: str
    date: date
    source_kind: FlowSourceKind
    source_provider: str
    signed_external_amount: Decimal
    classification: FlowClassification
    classification_source: ClassificationSource
    classification_rule: str
    currency: str
    transaction_id: str | None = None
    component_transaction_ids: tuple[str, ...] = ()
    account_id: int | None = None
    account_ids: tuple[int, ...] = ()
    account_name: str | None = None
    security_id: int | None = None
    security_ids: tuple[int, ...] = ()
    ticker: str | None = None
    name: str | None = None
    type: str = "cash"
    subtype: str | None = None
    amount: Decimal = Decimal(0)
    valuation_price: Decimal | None = None
    valuation_price_date: date | None = None
    valuation_price_source: ValuationPriceSource | None = None
    transaction_origin: TransactionOrigin = "aggregator_transaction"
    source_event_ids: tuple[str, ...] = ()
    source_attestation_keys: tuple[str, ...] = ()
    active_decision_keys: tuple[str, ...] = ()
    decision_authorities: tuple[DecisionAuthority, ...] = ()
    decision_confidences: tuple[DecisionConfidence, ...] = ()
    assumption_codes: tuple[str, ...] = ()
    effective_date_bases: tuple[EffectiveDateBasis, ...] = ()


@dataclass(frozen=True)
class ExternalFlowIssue:
    code: ExternalFlowIssueCode
    date: date
    security_key: str
    component_transaction_ids: tuple[str, ...]


class IncompleteExternalFlowLedgerError(RuntimeError):
    def __init__(self, issues: tuple[ExternalFlowIssue, ...]) -> None:
        self.issues = issues
        codes = ", ".join(sorted({issue.code for issue in issues}))
        super().__init__(f"external-flow ledger is incomplete: {codes}")


@dataclass(frozen=True)
class ExternalFlowLedger:
    start_date: date
    end_date: date
    account_ids: frozenset[int]
    entries: tuple[ExternalFlowEntry, ...]
    issues: tuple[ExternalFlowIssue, ...] = ()
    # Any transaction ever governed by provenance remains managed even when
    # its current decision is excluded or invalid and therefore emits no row.
    # Transaction read models use this set to avoid falling back to a legacy
    # heuristic that the canonical ledger has explicitly superseded.
    provenance_target_ids: frozenset[str] = frozenset()
    # Valid current provenance classifications, including `excluded` rows that
    # deliberately do not emit a ledger entry.
    provenance_transaction_classifications: tuple[tuple[str, str], ...] = ()
    # Provider-unresolved decisions closed by a deterministic evidence rule
    # (`provider_decision_rules`). They are verified against this ledger and
    # reported so a receipt never presents them as owner-approved.
    rule_resolutions: tuple[RuleResolution, ...] = ()

    def require_complete(self) -> None:
        if self.issues:
            raise IncompleteExternalFlowLedgerError(self.issues)

    @property
    def net_external_cashflow_in(self) -> Decimal:
        self.require_complete()
        return sum(
            (
                entry.signed_external_amount
                for entry in self.entries
                if entry.classification != "internal"
            ),
            Decimal(0),
        )

    @property
    def daily_external_cashflows(self) -> dict[date, Decimal]:
        self.require_complete()
        totals: dict[date, Decimal] = defaultdict(lambda: Decimal(0))
        for entry in self.entries:
            if entry.classification != "internal" and entry.signed_external_amount != 0:
                totals[entry.date] += entry.signed_external_amount
        return dict(totals)


def _name_classification(name: str | None) -> tuple[FlowClassification, str] | None:
    if not name:
        return None
    normalized = name.lower()
    if is_internal_share_description(name):
        return "internal", "name.reinvestment"
    # Owner-approved rule: promotional consideration arrived from outside the
    # book and must not be credited as investment performance. Keep this ahead
    # of portfolio income because brokers may call a bonus an interest payment.
    if "bonus" in normalized or "boost payment" in normalized or "reimbursement" in normalized:
        return "external_in", "name.owner_approved_bonus"
    if "promo" in normalized or "reward" in normalized or "incentive" in normalized:
        return "external_in", "name.owner_approved_bonus"
    if (
        "dividend" in normalized
        or "interest payment" in normalized
        or "credit interest" in normalized
    ):
        return "internal", "name.portfolio_income"
    if "outgoing" in normalized or "withdrawal" in normalized:
        return "external_out", "name.outflow"
    if "incoming" in normalized or "deposit" in normalized:
        return "external_in", "name.inflow"
    return None


def classify_by_name(name: str | None) -> str | None:
    """Return only the classification selected by a transaction-name rule."""
    decision = _name_classification(name)
    return decision[0] if decision is not None else None


def is_internal_share_description(name: str | None) -> bool:
    normalized = (name or "").lower()
    return "reinvestment" in normalized or "drip" in normalized


def is_transfer_shaped_fee(name: str | None) -> bool:
    """Whether a fee row is actually a broker-mislabeled share transfer."""
    normalized = (name or "").lower()
    return "transfer in" in normalized or "transfer out" in normalized


def transaction_name_semantics(
    name: str | None,
) -> tuple[tuple[FlowClassification, str] | None, bool, bool]:
    """All description-derived accounting rules, including their lineage."""
    return (
        _name_classification(name),
        is_internal_share_description(name),
        is_transfer_shaped_fee(name),
    )


def _is_cashflow_eligible_type(tx_type: str) -> bool:
    return tx_type in (
        InvestmentTransactionType.CASH.value,
        InvestmentTransactionType.TRANSFER.value,
    )


def classify_transaction_cashflow(
    tx_type: str,
    tx_subtype: str | None,
    amount: Decimal,
    *,
    override: str | None = None,
    name: str | None = None,
) -> ClassificationDecision | None:
    """Classify one normalized transaction with explicit decision lineage."""
    if override is not None:
        signed = {
            "internal": Decimal(0),
            "external_in": abs(amount),
            "external_out": -abs(amount),
        }.get(override)
        if signed is None:
            return None
        return ClassificationDecision(
            classification=cast(FlowClassification, override),
            signed_external_amount=signed,
            source="override",
            rule=f"transaction_override.{override}",
        )

    if not _is_cashflow_eligible_type(tx_type):
        return None

    name_decision = _name_classification(name)
    if name_decision is not None:
        classification, rule = name_decision
        signed = Decimal(0)
        if classification == "external_in":
            signed = abs(amount)
        elif classification == "external_out":
            signed = -abs(amount)
        return ClassificationDecision(classification, signed, "heuristic", rule)

    subtype = (tx_subtype or "").lower().strip()
    if tx_type == InvestmentTransactionType.TRANSFER.value:
        if subtype in _INTERNAL_TRANSFER_SUBTYPES:
            return ClassificationDecision(
                "internal", Decimal(0), "heuristic", f"subtype.transfer.{subtype}"
            )
        # A transfer described exactly as "contribution" is an employer or
        # payroll contribution into the account. SnapTrade signs it positive,
        # so the Plaid-sign rule below would book it as a withdrawal.
        if (name or "").strip().lower() == "contribution" and amount != 0:
            return ClassificationDecision(
                "external_in", abs(amount), "heuristic", "name.transfer_contribution"
            )
        return ClassificationDecision(
            "external_in" if -amount > 0 else "external_out",
            -amount,
            "heuristic",
            "subtype.transfer.plaid_sign",
        )

    if tx_type == InvestmentTransactionType.CASH.value:
        if subtype in _INFLOW_CASH_SUBTYPES:
            return ClassificationDecision(
                "external_in", abs(amount), "heuristic", f"subtype.cash.{subtype}"
            )
        if subtype in _OUTFLOW_CASH_SUBTYPES:
            return ClassificationDecision(
                "external_out", -abs(amount), "heuristic", f"subtype.cash.{subtype}"
            )
        if subtype in _AMBIGUOUS_CASH_SUBTYPES:
            return ClassificationDecision(
                "external_in" if -amount > 0 else "external_out",
                -amount,
                "heuristic",
                "subtype.cash.transfer.plaid_sign",
            )
        if subtype in _SHARE_TRANSFER_SUBTYPES:
            # The raw rows carry quantities but normally no dollars. Their net
            # dollar effect is represented once by the synthesized ledger row.
            return None
    return None


def effective_classification(
    tx_type: str,
    tx_subtype: str | None,
    override: str | None,
    amount: Decimal | None = None,
    name: str | None = None,
) -> str | None:
    decision = classify_transaction_cashflow(
        tx_type,
        tx_subtype,
        amount if amount is not None else Decimal(1),
        override=override,
        name=name,
    )
    return decision.classification if decision is not None else None


def load_transaction_overrides(session: Session) -> dict[str, str]:
    rows = session.execute(
        select(
            TransactionOverride.plaid_investment_transaction_id,
            TransactionOverride.classification,
        )
    ).all()
    return {tx_id: classification for tx_id, classification in rows}


@dataclass(frozen=True)
class _ShareTransferComponent:
    transaction_id: str
    date: date
    account_id: int
    security_id: int
    ticker: str | None
    quantity: Decimal
    subtype: str
    provider: str
    override: str | None
    name: str | None
    type: str


@dataclass(frozen=True)
class _ManagedDecision:
    event: CashFlowSourceEvent
    attestation: CashFlowSourceAttestation
    decision: CashFlowReconciliationDecision


def _source_event_date(event: CashFlowSourceEvent) -> date:
    """Best available source date for a structured issue."""
    return event.activity_date or event.settlement_date or event.process_date or date.min


@dataclass(frozen=True)
class _AccountProvenanceSnapshot:
    memberships_by_event: dict[
        str, dict[int, tuple[CashFlowSourceEvent, CashFlowSourceAttestation]]
    ]
    events_by_attestation: dict[int, dict[str, CashFlowSourceEvent]]
    attestations: dict[int, CashFlowSourceAttestation]
    all_target_ids: frozenset[str]
    current_by_event: dict[str, tuple[CashFlowReconciliationDecision, ...]]
    invalid_attestation_ids: frozenset[int]
    events: dict[str, tuple[CashFlowSourceEvent, CashFlowSourceAttestation]]


def _load_account_provenance_snapshot(
    session: Session,
    accounts: frozenset[int],
) -> _AccountProvenanceSnapshot | None:
    """Load and cache account-level provenance graph & verified digests per Session."""
    cache = get_session_cache(session)
    cache_key = ("external_flow_ledger", "provenance_snapshot", accounts)
    if cache_key in cache:
        return cast("_AccountProvenanceSnapshot | None", cache[cache_key])

    attestation_rows = (
        session.execute(
            select(CashFlowSourceAttestation).where(
                CashFlowSourceAttestation.account_id.in_(accounts)
            )
        )
        .scalars()
        .all()
    )
    if not attestation_rows:
        cache[cache_key] = None
        return None
    attestations: dict[int, CashFlowSourceAttestation] = {
        att.attestation_id: att for att in attestation_rows
    }
    att_ids = sorted(attestations.keys())

    # Deduplicate ORM hydration: load each unique CashFlowSourceEvent once and
    # resolve interval-based (attestation_id, source_event_id) membership pairs.
    events_by_id: dict[str, CashFlowSourceEvent] = {}
    memberships_by_event: dict[
        str, dict[int, tuple[CashFlowSourceEvent, CashFlowSourceAttestation]]
    ] = defaultdict(dict)
    events_by_attestation: dict[int, dict[str, CashFlowSourceEvent]] = defaultdict(dict)
    for idx in range(0, len(att_ids), 900):
        att_chunk = att_ids[idx : idx + 900]
        for event in session.scalars(
            select(CashFlowSourceEvent).where(CashFlowSourceEvent.attestation_id.in_(att_chunk))
        ).all():
            events_by_id[event.source_event_id] = event
            att = attestations[event.attestation_id]
            memberships_by_event[event.source_event_id][event.attestation_id] = (event, att)
            events_by_attestation[event.attestation_id][event.source_event_id] = event

    linked_pairs = load_attestation_event_pairs(session, attestations)
    missing_ev_ids = sorted({ev_id for _, ev_id in linked_pairs if ev_id not in events_by_id})
    for idx in range(0, len(missing_ev_ids), 900):
        ev_chunk = missing_ev_ids[idx : idx + 900]
        for event in session.scalars(
            select(CashFlowSourceEvent).where(CashFlowSourceEvent.source_event_id.in_(ev_chunk))
        ).all():
            events_by_id[event.source_event_id] = event
    for att_id, ev_id in linked_pairs:
        ev = events_by_id.get(ev_id)
        att = attestations.get(att_id)
        if ev is not None and att is not None:
            memberships_by_event[ev_id][att_id] = (ev, att)
            events_by_attestation[att_id][ev_id] = ev

    if not memberships_by_event:
        cache[cache_key] = None
        return None

    event_id_list = sorted(memberships_by_event.keys())
    decisions: list[CashFlowReconciliationDecision] = []
    for idx in range(0, len(event_id_list), 900):
        chunk = event_id_list[idx : idx + 900]
        decisions.extend(
            session.execute(
                select(CashFlowReconciliationDecision).where(
                    CashFlowReconciliationDecision.source_event_id.in_(chunk)
                )
            )
            .scalars()
            .all()
        )
    all_target_ids = frozenset(
        decision.target_transaction_id
        for decision in decisions
        if decision.target_transaction_id is not None
    )
    current_by_event_lists: dict[str, list[CashFlowReconciliationDecision]] = defaultdict(list)
    for decision in decisions:
        if decision.superseded_at is None:
            current_by_event_lists[decision.source_event_id].append(decision)
    current_by_event = {key: tuple(value) for key, value in current_by_event_lists.items()}

    rev = get_portfolio_revision(session)
    rev_event_sets_key = (
        "cashflow_source_coverage",
        "verified_event_sets",
        rev.engine_id,
        rev.input_fingerprint_sha256,
    )
    verified_event_sets: set[tuple[int, str, int]] = domain_cache.compute_once(
        rev_event_sets_key, _empty_event_sets
    )
    invalid_attestation_ids: set[int] = set()
    for attestation_id, attestation_events in events_by_attestation.items():
        attestation = attestations[attestation_id]
        if attestation.source_event_set_sha256 is None:
            continue
        event_set_key = (
            attestation_id,
            attestation.source_event_set_sha256,
            len(attestation_events),
        )
        if event_set_key in verified_event_sets:
            continue
        if attestation.source_event_set_sha256 != canonical_source_event_set_sha256(
            tuple(attestation_events.values())
        ):
            invalid_attestation_ids.add(attestation_id)
        else:
            verified_event_sets.add(event_set_key)

    events: dict[str, tuple[CashFlowSourceEvent, CashFlowSourceAttestation]] = {}
    for source_event_id, memberships in memberships_by_event.items():
        current_valid = [
            membership
            for membership in memberships.values()
            if membership[1].superseded_at is None
            and membership[1].superseded_by_attestation_id is None
            and membership[1].attestation_id not in invalid_attestation_ids
        ]
        candidates = current_valid or list(memberships.values())
        events[source_event_id] = min(
            candidates,
            key=lambda membership: membership[1].attestation_id,
        )

    snapshot = _AccountProvenanceSnapshot(
        memberships_by_event=dict(memberships_by_event),
        events_by_attestation=dict(events_by_attestation),
        attestations=attestations,
        all_target_ids=all_target_ids,
        current_by_event=current_by_event,
        invalid_attestation_ids=frozenset(invalid_attestation_ids),
        events=events,
    )
    cache[cache_key] = snapshot
    return snapshot


def _provenance_state(
    session: Session,
    accounts: frozenset[int],
    start_date: date,
    end_date: date,
) -> tuple[
    dict[str, tuple[_ManagedDecision, ...]],
    frozenset[str],
    tuple[ExternalFlowIssue, ...],
    tuple[RuleResolution, ...],
]:
    """Resolve append-only source events to exactly one operative decision.

    Every transaction ever targeted by a provenance decision is removed from
    the legacy heuristic path. Only a current, approved, non-provisional,
    resolved decision can put its target back into the effective ledger.
    """
    snapshot = _load_account_provenance_snapshot(session, accounts)
    if snapshot is None:
        return {}, frozenset(), (), ()

    rev = get_portfolio_revision(session)
    rev_dec_key = (
        "cashflow_source_coverage",
        "verified_decision_digests",
        rev.engine_id,
        rev.input_fingerprint_sha256,
    )
    verified_decision_digests: set[tuple[str, str]] = domain_cache.compute_once(
        rev_dec_key, _empty_decision_digests
    )

    managed_groups: dict[str, list[_ManagedDecision]] = defaultdict(list)
    issues: list[ExternalFlowIssue] = []
    rule_resolutions: list[RuleResolution] = []

    for attestation_id in snapshot.invalid_attestation_ids:
        attestation = snapshot.attestations[attestation_id]
        if attestation.coverage_end > start_date and attestation.coverage_start <= end_date:
            issues.append(
                ExternalFlowIssue(
                    "provenance_source_event_set_digest_mismatch",
                    max(start_date + timedelta(days=1), attestation.coverage_start),
                    attestation.attestation_key,
                    (),
                )
            )

    # First pass: collect unresolved provider candidates so we batch-resolve them
    # in 1-2 SQL queries instead of per-event N+1 queries.
    unresolved_triples: list[
        tuple[CashFlowSourceEvent, CashFlowSourceAttestation, CashFlowReconciliationDecision]
    ] = []
    window_candidates: list[
        tuple[
            str,
            CashFlowSourceEvent,
            CashFlowSourceAttestation,
            CashFlowReconciliationDecision,
            date,
            ExternalFlowIssueCode | None,
        ]
    ] = []

    for source_event_id, (event, attestation) in snapshot.events.items():
        if (
            attestation.superseded_at is not None
            or attestation.superseded_by_attestation_id is not None
        ):
            continue
        if attestation.attestation_id in snapshot.invalid_attestation_ids:
            continue
        current = snapshot.current_by_event.get(source_event_id, ())
        issue_date = _source_event_date(event)
        if len(current) != 1:
            code: ExternalFlowIssueCode = (
                "provenance_current_decision_missing"
                if not current
                else "provenance_current_decision_conflict"
            )
            if start_date < issue_date <= end_date:
                issues.append(ExternalFlowIssue(code, issue_date, source_event_id, ()))
            continue
        decision = current[0]
        effective_date = decision.effective_date or issue_date
        if not (start_date < effective_date <= end_date):
            continue
        issue_code: ExternalFlowIssueCode | None = None
        if decision.approved_at is None:
            issue_code = "provenance_current_decision_unapproved"
        else:
            digest_key = (decision.decision_key, decision.decision_payload_sha256)
            if digest_key not in verified_decision_digests:
                if decision.decision_payload_sha256 != canonical_decision_payload_sha256(decision):
                    issue_code = "provenance_decision_payload_digest_mismatch"
                else:
                    verified_decision_digests.add(digest_key)
        if issue_code is None:
            if not decision_date_basis_matches_source(decision, event):
                issue_code = "provenance_effective_date_basis_mismatch"
            elif decision.resolution_kind == "unresolved":
                issue_code = "provenance_current_decision_unresolved"
            elif decision.confidence == "provisional":
                issue_code = "provenance_current_decision_provisional"
        if issue_code == "provenance_current_decision_unresolved":
            unresolved_triples.append((event, attestation, decision))
        window_candidates.append(
            (source_event_id, event, attestation, decision, effective_date, issue_code)
        )

    resolved_by_rule = (
        resolve_events_by_rule(
            session,
            unresolved_triples,
            accounts,
            window_start=start_date,
            window_end=end_date,
        )
        if unresolved_triples
        else {}
    )

    target_owners: dict[str, list[str]] = defaultdict(list)
    for (
        source_event_id,
        event,
        attestation,
        decision,
        effective_date,
        issue_code,
    ) in window_candidates:
        if issue_code == "provenance_current_decision_unresolved":
            resolution = resolved_by_rule.get(source_event_id)
            if resolution is not None:
                rule_resolutions.append(resolution)
                continue
        if issue_code is not None:
            issues.append(
                ExternalFlowIssue(
                    issue_code,
                    effective_date,
                    source_event_id,
                    (),
                )
            )
            continue
        target_id = decision.target_transaction_id
        if target_id is None:
            continue
        target_owners[target_id].append(source_event_id)
        managed_groups[target_id].append(_ManagedDecision(event, attestation, decision))

    for target_id, source_event_ids in target_owners.items():
        if len(source_event_ids) <= 1:
            continue
        decisions_for_target = [row.decision for row in managed_groups[target_id]]
        economic_keys = {
            (
                row.attestation.account_id,
                row.event.currency,
                decision.effective_date,
                decision.classification,
                decision.signed_external_amount,
            )
            for row, decision in zip(managed_groups[target_id], decisions_for_target, strict=True)
        }
        if len(economic_keys) == 1:
            continue
        managed_groups.pop(target_id, None)
        decision = decisions_for_target[0]
        issues.append(
            ExternalFlowIssue(
                "provenance_transaction_target_conflict",
                decision.effective_date
                or _source_event_date(snapshot.events[source_event_ids[0]][0]),
                target_id,
                (target_id,),
            )
        )
    return (
        {
            target_id: tuple(sorted(rows, key=lambda row: row.decision.decision_key))
            for target_id, rows in managed_groups.items()
        },
        snapshot.all_target_ids,
        tuple(issues),
        tuple(rule_resolutions),
    )


def superseded_share_transfer_ids(
    transactions: Sequence[InvestmentTransaction],
) -> frozenset[str]:
    """Provider rows that duplicate an explicit ACATS row for the same move.

    * A sending or receiving broker can report an ACATS share move a second
      time as a bare ``transfer`` row (same day or within five days of the
      explicit ACATS row). The ACATS (``external_asset_transfer_in/out``) row
      owns the movement.
    * A receiving broker can report an incoming ACATS a second time as a
      ``fee`` row that carries the security, the share count and the full
      market value as its amount. When an ACATS row in the same account records
      the same security and share count within five days, the fee row is the
      duplicate. Its amount is not a fee.

    Share walks, cash walks and the flow ledger skip these rows so one move
    counts once. Stored provider rows are unchanged.
    """
    acats_rows = sorted(
        (
            tx
            for tx in transactions
            if tx.type == InvestmentTransactionType.CASH.value
            and tx.security_id is not None
            and (tx.subtype or "").lower().strip() in _SHARE_TRANSFER_SUBTYPES
        ),
        key=lambda t: (t.date, t.plaid_investment_transaction_id),
    )
    if not acats_rows:
        return frozenset()
    by_account_security: dict[tuple[int, int], list[tuple[date, Decimal]]] = defaultdict(list)
    for tx in acats_rows:
        assert tx.security_id is not None
        by_account_security[(tx.account_id, tx.security_id)].append(
            (tx.date, abs(Decimal(tx.quantity or 0)))
        )

    qty_tolerance = Decimal("0.0001")
    superseded: set[str] = set()
    used_transfer_matches: set[tuple[int, int, int]] = set()
    for tx in sorted(transactions, key=lambda t: (t.date, t.plaid_investment_transaction_id)):
        if tx.security_id is None or not tx.quantity:
            continue
        quantity = abs(Decimal(tx.quantity))
        candidates = by_account_security.get((tx.account_id, tx.security_id), ())
        if not candidates:
            continue
        if tx.type == InvestmentTransactionType.TRANSFER.value:
            best_idx: int | None = None
            best_gap = 6
            for idx, (acats_date, acats_qty) in enumerate(candidates):
                if (tx.account_id, tx.security_id, idx) in used_transfer_matches:
                    continue
                gap = abs((acats_date - tx.date).days)
                if gap > 5 or abs(acats_qty - quantity) > qty_tolerance:
                    continue
                if gap < best_gap:
                    best_gap = gap
                    best_idx = idx
            if best_idx is not None:
                used_transfer_matches.add((tx.account_id, tx.security_id, best_idx))
                superseded.add(tx.plaid_investment_transaction_id)
        elif tx.type == InvestmentTransactionType.FEE.value and any(
            abs((acats_date - tx.date).days) <= 5 and abs(acats_qty - quantity) <= qty_tolerance
            for acats_date, acats_qty in candidates
        ):
            superseded.add(tx.plaid_investment_transaction_id)
    return frozenset(superseded)


def _is_share_transfer_candidate(transaction: InvestmentTransaction) -> bool:
    subtype = (transaction.subtype or "").lower().strip()
    if (
        transaction.type == InvestmentTransactionType.CASH.value
        and subtype in _SHARE_TRANSFER_SUBTYPES
    ):
        return transaction.quantity != 0
    return (
        transaction.type == InvestmentTransactionType.TRANSFER.value
        and Decimal(transaction.amount or 0) == 0
        and transaction.quantity != 0
    )


def _sorted_unique(values: Iterable[_TextT]) -> tuple[_TextT, ...]:
    return tuple(sorted(set(values)))


def build_external_flow_ledger(
    session: Session,
    start_date: date,
    end_date: date,
    *,
    account_ids: frozenset[int] | None = None,
) -> ExternalFlowLedger:
    """Build the canonical read-only flow projection for one closed window."""
    accounts = account_ids if account_ids is not None else valued_account_ids(session)
    if not accounts:
        return ExternalFlowLedger(start_date, end_date, frozenset(), ())

    managed_by_target, provenance_target_ids, provenance_issues, rule_resolutions = (
        _provenance_state(session, frozenset(accounts), start_date, end_date)
    )

    rows = session.execute(
        select(InvestmentTransaction, Account, Item, Security)
        .join(Account, Account.account_id == InvestmentTransaction.account_id)
        .join(Item, Item.item_id == Account.item_id)
        .join(Security, Security.security_id == InvestmentTransaction.security_id, isouter=True)
        # Portfolio values are end-of-day observations. A flow on the opening
        # date is already inside V_start, so the canonical return window is
        # (start_date, end_date], not [start_date, end_date].
        .where(
            or_(
                (
                    (InvestmentTransaction.date > start_date)
                    & (InvestmentTransaction.date <= end_date)
                ),
                InvestmentTransaction.plaid_investment_transaction_id.in_(managed_by_target),
            )
        )
        .where(InvestmentTransaction.account_id.in_(accounts))
    ).all()
    overrides = load_transaction_overrides(session)
    entries: list[ExternalFlowEntry] = []
    transfer_components: list[_ShareTransferComponent] = []
    issues: list[ExternalFlowIssue] = list(provenance_issues)
    seen_managed_targets: set[str] = set()
    provenance_classifications: dict[str, str] = {}

    rsu_delivery_ids = frozenset(
        resolution.record_transaction_id
        for resolution in rule_resolutions
        if resolution.rule == "rsu_net_share_delivery"
    )
    superseded = superseded_share_transfer_ids([row[0] for row in rows])
    for transaction, account, item, security in rows:
        transaction_id = transaction.plaid_investment_transaction_id
        managed_group = managed_by_target.get(transaction_id)
        if managed_group is None and transaction_id in superseded:
            # A duplicate of an explicit ACATS row; the ACATS row carries the move.
            continue
        if transaction_id in provenance_target_ids and managed_group is None:
            # Superseded targets and structurally invalid current decisions are
            # never allowed to leak back through legacy heuristic rules.
            continue
        if managed_group is not None:
            seen_managed_targets.add(transaction_id)
            managed = managed_group[0]
            decision = managed.decision
            if any(transaction.account_id != row.attestation.account_id for row in managed_group):
                mismatch = "provenance_target_transaction_account_mismatch"
            elif any(transaction.currency != row.event.currency for row in managed_group):
                mismatch = "provenance_target_transaction_economics_mismatch"
            elif any(
                row.decision.effective_date_basis == "provider_posting"
                and row.decision.effective_date != transaction.date
                for row in managed_group
            ):
                mismatch = "provenance_effective_date_basis_mismatch"
            else:
                mismatch = None
            if mismatch is not None:
                issues.append(
                    ExternalFlowIssue(
                        mismatch,
                        decision.effective_date or transaction.date,
                        managed.event.source_event_id,
                        (transaction_id,),
                    )
                )
                continue
            provenance_classifications[transaction_id] = cast(str, decision.classification)
            if decision.classification == "excluded":
                continue
            classification = cast(FlowClassification, decision.classification)
            signed_amount = Decimal(decision.signed_external_amount or 0)
            origin: TransactionOrigin = (
                "statement_supplement"
                if all(
                    row.decision.resolution_kind == "statement_supplement" for row in managed_group
                )
                else "aggregator_transaction"
            )
            entries.append(
                ExternalFlowEntry(
                    flow_id=f"decision:{decision.decision_key}",
                    date=decision.effective_date or transaction.date,
                    source_kind="transaction",
                    source_provider=(
                        managed.attestation.source_type
                        if origin == "statement_supplement"
                        else item.source
                    ),
                    signed_external_amount=signed_amount,
                    classification=classification,
                    classification_source="reconciliation_decision",
                    classification_rule=(
                        f"reconciliation.{decision.resolution_kind}"
                        if len(managed_group) == 1
                        else "reconciliation.corroborated_source_events"
                    ),
                    currency=transaction.currency,
                    transaction_id=transaction_id,
                    account_id=account.account_id,
                    account_ids=(account.account_id,),
                    account_name=account.name,
                    security_id=security.security_id if security is not None else None,
                    ticker=security.ticker if security is not None else None,
                    name=transaction.name,
                    type=transaction.type,
                    subtype=transaction.subtype,
                    amount=Decimal(transaction.amount or 0),
                    transaction_origin=origin,
                    source_event_ids=tuple(
                        sorted(row.event.source_event_id for row in managed_group)
                    ),
                    source_attestation_keys=_sorted_unique(
                        row.attestation.attestation_key for row in managed_group
                    ),
                    active_decision_keys=tuple(
                        sorted(row.decision.decision_key for row in managed_group)
                    ),
                    decision_authorities=_sorted_unique(
                        cast(DecisionAuthority, row.decision.decision_authority)
                        for row in managed_group
                    ),
                    decision_confidences=_sorted_unique(
                        cast(DecisionConfidence, row.decision.confidence) for row in managed_group
                    ),
                    assumption_codes=_sorted_unique(
                        row.decision.assumption_code
                        for row in managed_group
                        if row.decision.assumption_code
                    ),
                    effective_date_bases=_sorted_unique(
                        cast(EffectiveDateBasis, row.decision.effective_date_basis)
                        for row in managed_group
                        if row.decision.effective_date_basis
                    ),
                )
            )
            continue
        subtype = (transaction.subtype or "").lower().strip()
        override = overrides.get(transaction_id)
        if _is_share_transfer_candidate(transaction) or transaction_id in rsu_delivery_ids:
            component_decision = classify_transaction_cashflow(
                transaction.type,
                transaction.subtype,
                Decimal(0),
                override=override,
                name=transaction.name,
            )
            if component_decision is not None and component_decision.classification == "internal":
                continue
            if transaction.security_id is None:
                issues.append(
                    ExternalFlowIssue(
                        code="share_transfer_missing_security",
                        date=transaction.date,
                        security_key="missing",
                        component_transaction_ids=(transaction_id,),
                    )
                )
                continue
            if security is None or security.ticker is None or not security.ticker.strip():
                issues.append(
                    ExternalFlowIssue(
                        code="share_transfer_missing_ticker",
                        date=transaction.date,
                        security_key=f"security:{transaction.security_id}",
                        component_transaction_ids=(transaction_id,),
                    )
                )
                continue
            assert transaction.security_id is not None
            transfer_components.append(
                _ShareTransferComponent(
                    transaction_id=transaction_id,
                    date=transaction.date,
                    account_id=transaction.account_id,
                    security_id=transaction.security_id,
                    ticker=security.ticker if security is not None else None,
                    quantity=Decimal(transaction.quantity or 0),
                    subtype=subtype,
                    provider=item.source,
                    override=override,
                    name=transaction.name,
                    type=transaction.type,
                )
            )
            continue

        amount = Decimal(transaction.amount or 0)
        decision = classify_transaction_cashflow(
            transaction.type,
            transaction.subtype,
            amount,
            override=override,
            name=transaction.name,
        )
        if decision is None:
            continue
        entries.append(
            ExternalFlowEntry(
                flow_id=f"transaction:{transaction_id}",
                date=transaction.date,
                source_kind="transaction",
                source_provider=item.source,
                signed_external_amount=decision.signed_external_amount,
                classification=decision.classification,
                classification_source=decision.source,
                classification_rule=decision.rule,
                currency=transaction.currency,
                transaction_id=transaction_id,
                account_id=account.account_id,
                account_ids=(account.account_id,),
                account_name=account.name,
                security_id=security.security_id if security is not None else None,
                ticker=security.ticker if security is not None else None,
                name=transaction.name,
                type=transaction.type,
                subtype=transaction.subtype,
                amount=amount,
                transaction_origin="aggregator_transaction",
            )
        )

    for target_id, managed_group in managed_by_target.items():
        if target_id in seen_managed_targets:
            continue
        managed = managed_group[0]
        issues.append(
            ExternalFlowIssue(
                "provenance_target_transaction_missing",
                managed.decision.effective_date or _source_event_date(managed.event),
                managed.event.source_event_id,
                (target_id,),
            )
        )

    synthesized, synthesized_issues = _synthesized_share_transfer_entries(
        session, transfer_components, end_date, rsu_delivery_ids=rsu_delivery_ids
    )
    entries.extend(synthesized)
    issues.extend(synthesized_issues)
    issues.extend(_rule_resolution_mismatches(rule_resolutions, entries, [row[0] for row in rows]))
    entries.sort(key=lambda entry: (entry.date, entry.flow_id), reverse=True)
    return ExternalFlowLedger(
        start_date,
        end_date,
        frozenset(accounts),
        tuple(entries),
        tuple(issues),
        provenance_target_ids,
        tuple(sorted(provenance_classifications.items())),
        rule_resolutions,
    )


def _rule_resolution_mismatches(
    resolutions: tuple[RuleResolution, ...],
    entries: list[ExternalFlowEntry],
    transactions: Sequence[InvestmentTransaction],
) -> list[ExternalFlowIssue]:
    """Fail closed when the ledger does not treat a rule-resolved record as ruled."""
    dates = {tx.plaid_investment_transaction_id: tx.date for tx in transactions}
    issues: list[ExternalFlowIssue] = []
    for resolution in resolutions:
        record = resolution.record_transaction_id
        touching = [
            entry
            for entry in entries
            if entry.classification != "internal"
            and (entry.transaction_id == record or record in entry.component_transaction_ids)
        ]
        if resolution.classification == "internal":
            # A zero-amount entry moves no money, so it agrees with "internal".
            consistent = record in dates and all(
                entry.signed_external_amount == 0 for entry in touching
            )
        else:
            consistent = (
                len(touching) == 1
                and (
                    touching[0].transaction_id == record
                    or record in touching[0].component_transaction_ids
                )
                and touching[0].classification == resolution.classification
            )
        if not consistent:
            issues.append(
                ExternalFlowIssue(
                    "provenance_rule_resolution_mismatch",
                    dates.get(record, resolution.event_date),
                    resolution.source_event_id,
                    (record,),
                )
            )
    return issues


def _batch_verify_attestations(
    session: Session,
    attestations: dict[int, CashFlowSourceAttestation],
    verified_event_sets: set[tuple[int, str, int]],
    invalid_attestation_ids: set[int],
) -> None:
    """Batch-verify event-set SHA-256 digests for a set of candidate attestations."""
    to_check = [
        att
        for att_id, att in attestations.items()
        if att.source_event_set_sha256 is not None and att_id not in invalid_attestation_ids
    ]
    if not to_check:
        return
    check_ids = sorted(att.attestation_id for att in to_check)
    hashes_by_att: dict[int, dict[str, str]] = defaultdict(dict)
    row_sha_by_ev: dict[str, str] = {}
    for idx in range(0, len(check_ids), 900):
        chunk = check_ids[idx : idx + 900]
        for att_id, ev_id, row_sha in session.execute(
            select(
                CashFlowSourceEvent.attestation_id,
                CashFlowSourceEvent.source_event_id,
                CashFlowSourceEvent.source_row_sha256,
            ).where(CashFlowSourceEvent.attestation_id.in_(chunk))
        ).all():
            hashes_by_att[att_id][ev_id] = row_sha
            row_sha_by_ev[ev_id] = row_sha
    linked_pairs = load_attestation_event_pairs(session, to_check)
    missing_sha_ids = sorted({ev_id for _, ev_id in linked_pairs if ev_id not in row_sha_by_ev})
    for idx in range(0, len(missing_sha_ids), 900):
        ev_chunk = missing_sha_ids[idx : idx + 900]
        for ev_id, row_sha in session.execute(
            select(
                CashFlowSourceEvent.source_event_id,
                CashFlowSourceEvent.source_row_sha256,
            ).where(CashFlowSourceEvent.source_event_id.in_(ev_chunk))
        ).all():
            row_sha_by_ev[str(ev_id)] = str(row_sha)
    for att_id, ev_id in linked_pairs:
        row_sha_val = row_sha_by_ev.get(ev_id)
        if row_sha_val is not None:
            hashes_by_att[att_id][ev_id] = row_sha_val
    import hashlib
    import json

    for att in to_check:
        att_id = att.attestation_id
        ev_hashes = hashes_by_att.get(att_id, {})
        event_set_key = (att_id, att.source_event_set_sha256 or "", len(ev_hashes))
        if event_set_key in verified_event_sets:
            continue
        encoded = json.dumps(
            sorted(ev_hashes.values()),
            sort_keys=True,
            separators=(",", ":"),
            ensure_ascii=True,
        ).encode("utf-8")
        digest = hashlib.sha256(encoded).hexdigest()
        if att.source_event_set_sha256 != digest:
            invalid_attestation_ids.add(att_id)
        else:
            verified_event_sets.add(event_set_key)


def _verify_attestation_event_set_sha256(
    session: Session,
    attestation: CashFlowSourceAttestation,
    verified_event_sets: set[tuple[int, str, int]],
    invalid_attestation_ids: set[int],
) -> bool:
    """Verify one attestation's event-set SHA-256 lazily for page-scoped lookups."""
    if attestation.source_event_set_sha256 is None:
        return True
    att_id = attestation.attestation_id
    if att_id in invalid_attestation_ids:
        return False
    _batch_verify_attestations(
        session, {att_id: attestation}, verified_event_sets, invalid_attestation_ids
    )
    return att_id not in invalid_attestation_ids


def effective_transaction_classifications_for_page(
    session: Session,
    transactions: Sequence[InvestmentTransaction],
    *,
    account_ids: frozenset[int],
) -> dict[str, str | None]:
    """Page-scoped canonical classification matching ``build_external_flow_ledger``.

    Queries only overrides, decisions, source events, and attestations linked
    to ``transactions`` instead of scanning and hashing the full multi-year
    provenance history for a single paginated view.
    """
    if not transactions:
        return {}
    tx_by_id = {tx.plaid_investment_transaction_id: tx for tx in transactions}
    page_ids = sorted(tx_by_id.keys())

    overrides: dict[str, str] = {}
    target_decisions: list[CashFlowReconciliationDecision] = []
    record_events: list[CashFlowSourceEvent] = []
    for idx in range(0, len(page_ids), 900):
        chunk = page_ids[idx : idx + 900]
        for ov in session.scalars(
            select(TransactionOverride).where(
                TransactionOverride.plaid_investment_transaction_id.in_(chunk)
            )
        ).all():
            overrides[ov.plaid_investment_transaction_id] = ov.classification
        target_decisions.extend(
            session.scalars(
                select(CashFlowReconciliationDecision).where(
                    CashFlowReconciliationDecision.target_transaction_id.in_(chunk)
                )
            ).all()
        )
        record_events.extend(
            session.scalars(
                select(CashFlowSourceEvent).where(CashFlowSourceEvent.source_record_id.in_(chunk))
            ).all()
        )

    page_event_ids = sorted(
        {d.source_event_id for d in target_decisions} | {e.source_event_id for e in record_events}
    )
    if not page_event_ids or not account_ids:
        return {
            tx.plaid_investment_transaction_id: effective_classification(
                tx.type,
                tx.subtype,
                overrides.get(tx.plaid_investment_transaction_id),
                amount=Decimal(tx.amount or 0),
                name=tx.name,
            )
            for tx in transactions
        }

    memberships_by_event: dict[
        str, dict[int, tuple[CashFlowSourceEvent, CashFlowSourceAttestation]]
    ] = defaultdict(dict)
    for idx in range(0, len(page_event_ids), 900):
        chunk = page_event_ids[idx : idx + 900]
        for event, attestation in session.execute(
            select(CashFlowSourceEvent, CashFlowSourceAttestation)
            .join(
                CashFlowSourceAttestation,
                CashFlowSourceAttestation.attestation_id == CashFlowSourceEvent.attestation_id,
            )
            .where(CashFlowSourceEvent.source_event_id.in_(chunk))
            .where(CashFlowSourceAttestation.account_id.in_(account_ids))
        ).all():
            memberships_by_event[event.source_event_id][attestation.attestation_id] = (
                event,
                attestation,
            )
    for event, attestation in load_event_attestation_memberships_for_events(
        session, page_event_ids, account_ids
    ):
        memberships_by_event[event.source_event_id][attestation.attestation_id] = (
            event,
            attestation,
        )

    in_scope_event_ids = sorted(memberships_by_event.keys())
    if not in_scope_event_ids:
        return {
            tx.plaid_investment_transaction_id: effective_classification(
                tx.type,
                tx.subtype,
                overrides.get(tx.plaid_investment_transaction_id),
                amount=Decimal(tx.amount or 0),
                name=tx.name,
            )
            for tx in transactions
        }

    all_decisions: list[CashFlowReconciliationDecision] = []
    for idx in range(0, len(in_scope_event_ids), 900):
        chunk = in_scope_event_ids[idx : idx + 900]
        all_decisions.extend(
            session.scalars(
                select(CashFlowReconciliationDecision).where(
                    CashFlowReconciliationDecision.source_event_id.in_(chunk)
                )
            ).all()
        )
    provenance_target_ids = frozenset(
        d.target_transaction_id
        for d in all_decisions
        if d.target_transaction_id is not None and d.target_transaction_id in tx_by_id
    )
    current_by_event: dict[str, list[CashFlowReconciliationDecision]] = defaultdict(list)
    for d in all_decisions:
        if d.superseded_at is None:
            current_by_event[d.source_event_id].append(d)

    rev = get_portfolio_revision(session)
    rev_dec_key = (
        "cashflow_source_coverage",
        "verified_decision_digests",
        rev.engine_id,
        rev.input_fingerprint_sha256,
    )
    rev_event_sets_key = (
        "cashflow_source_coverage",
        "verified_event_sets",
        rev.engine_id,
        rev.input_fingerprint_sha256,
    )
    verified_decision_digests: set[tuple[str, str]] = domain_cache.compute_once(
        rev_dec_key, _empty_decision_digests
    )
    verified_event_sets: set[tuple[int, str, int]] = domain_cache.compute_once(
        rev_event_sets_key, _empty_event_sets
    )
    invalid_attestation_ids: set[int] = set()

    # Pre-batch the lowest active attestation per event in 2 bulk SQL queries;
    # only fall back to later active attestations if the first fails tamper check.
    ordered_active_by_event: dict[
        str, list[tuple[CashFlowSourceEvent, CashFlowSourceAttestation]]
    ] = {}
    first_candidates: dict[int, CashFlowSourceAttestation] = {}
    for source_event_id, memberships in memberships_by_event.items():
        ordered_active = sorted(
            (
                m
                for m in memberships.values()
                if m[1].superseded_at is None and m[1].superseded_by_attestation_id is None
            ),
            key=lambda m: m[1].attestation_id,
        )
        ordered_active_by_event[source_event_id] = ordered_active
        if ordered_active:
            first_att = ordered_active[0][1]
            first_candidates[first_att.attestation_id] = first_att
    _batch_verify_attestations(
        session, first_candidates, verified_event_sets, invalid_attestation_ids
    )

    selected_events: dict[str, tuple[CashFlowSourceEvent, CashFlowSourceAttestation]] = {}
    for source_event_id, ordered_active in ordered_active_by_event.items():
        chosen: tuple[CashFlowSourceEvent, CashFlowSourceAttestation] | None = None
        for idx_att, (event, attestation) in enumerate(ordered_active):
            if idx_att == 0:
                if attestation.attestation_id not in invalid_attestation_ids:
                    chosen = (event, attestation)
                    break
            elif _verify_attestation_event_set_sha256(
                session, attestation, verified_event_sets, invalid_attestation_ids
            ):
                chosen = (event, attestation)
                break
        if chosen is not None:
            selected_events[source_event_id] = chosen

    unresolved_triples: list[
        tuple[CashFlowSourceEvent, CashFlowSourceAttestation, CashFlowReconciliationDecision]
    ] = []
    managed_groups: dict[str, list[_ManagedDecision]] = defaultdict(list)
    for source_event_id, (event, attestation) in selected_events.items():
        current = current_by_event.get(source_event_id, ())
        if len(current) != 1:
            continue
        decision = current[0]
        if decision.approved_at is None:
            continue
        digest_key = (decision.decision_key, decision.decision_payload_sha256)
        if digest_key not in verified_decision_digests:
            if decision.decision_payload_sha256 != canonical_decision_payload_sha256(decision):
                continue
            verified_decision_digests.add(digest_key)
        if not decision_date_basis_matches_source(decision, event):
            continue
        if decision.resolution_kind == "unresolved":
            unresolved_triples.append((event, attestation, decision))
            continue
        if decision.confidence == "provisional":
            continue
        target_id = decision.target_transaction_id
        if target_id is not None and target_id in tx_by_id:
            managed_groups[target_id].append(_ManagedDecision(event, attestation, decision))

    rule_resolved_map = (
        resolve_events_by_rule(session, unresolved_triples, account_ids)
        if unresolved_triples
        else {}
    )
    canonical: dict[str, str] = {}
    for target_id, group in managed_groups.items():
        if len(group) > 1:
            economic_keys = {
                (
                    row.attestation.account_id,
                    row.event.currency,
                    row.decision.effective_date,
                    row.decision.classification,
                    row.decision.signed_external_amount,
                )
                for row in group
            }
            if len(economic_keys) > 1:
                continue
        tx = tx_by_id[target_id]
        if any(tx.account_id != row.attestation.account_id for row in group):
            continue
        if any(tx.currency != row.event.currency for row in group):
            continue
        if any(
            row.decision.effective_date_basis == "provider_posting"
            and row.decision.effective_date != tx.date
            for row in group
        ):
            continue
        canonical[target_id] = cast(str, group[0].decision.classification)

    rule_record_ids: set[str] = set()
    for resolution in rule_resolved_map.values():
        if resolution.record_transaction_id in tx_by_id:
            rule_record_ids.add(resolution.record_transaction_id)
            canonical.setdefault(resolution.record_transaction_id, resolution.classification)

    managed_ids = provenance_target_ids | frozenset(rule_record_ids)
    return {
        transaction.plaid_investment_transaction_id: (
            canonical.get(transaction.plaid_investment_transaction_id)
            if transaction.plaid_investment_transaction_id in managed_ids
            else effective_classification(
                transaction.type,
                transaction.subtype,
                overrides.get(transaction.plaid_investment_transaction_id),
                amount=Decimal(transaction.amount or 0),
                name=transaction.name,
            )
        )
        for transaction in transactions
    }


def effective_transaction_classifications(
    session: Session,
    transactions: tuple[InvestmentTransaction, ...],
    *,
    account_ids: frozenset[int],
) -> dict[str, str | None]:
    """Project transaction rows through the canonical cash-flow authority."""
    return effective_transaction_classifications_for_page(
        session, transactions, account_ids=account_ids
    )


def _synthesized_share_transfer_entries(
    session: Session,
    components: list[_ShareTransferComponent],
    end_date: date,
    *,
    rsu_delivery_ids: frozenset[str] = frozenset(),
) -> tuple[list[ExternalFlowEntry], list[ExternalFlowIssue]]:
    grouped: dict[tuple[date, str], list[_ShareTransferComponent]] = defaultdict(list)
    for component in components:
        security_key = (
            component.ticker.strip().upper()
            if component.ticker and component.ticker.strip()
            else f"security:{component.security_id}"
        )
        grouped[(component.date, security_key)].append(component)
    if not grouped:
        return [], []

    security_ids = frozenset(
        component.security_id for group in grouped.values() for component in group
    )
    tickers = {
        component.ticker.strip().upper()
        for group in grouped.values()
        for component in group
        if component.ticker and component.ticker.strip()
    }
    sibling_sids: dict[str, set[int]] = defaultdict(set)
    if tickers:
        for sid, raw_ticker in session.execute(
            select(Security.security_id, Security.ticker).where(Security.ticker.is_not(None))
        ).all():
            norm = (raw_ticker or "").strip().upper()
            if norm in tickers:
                sibling_sids[norm].add(sid)
    all_price_sids = set(security_ids) | {sid for sids in sibling_sids.values() for sid in sids}
    earliest = min(flow_date for flow_date, _ in grouped) - timedelta(days=14)
    eligible_price_rows = session.execute(
        select(Price.security_id, Price.date, Price.close)
        .where(Price.security_id.in_(all_price_sids))
        .where(Price.position_price_trade_eligibility_clause())
        .where(Price.close > 0)
        .where(Price.date >= earliest)
        .where(Price.date <= end_date)
    ).all()
    eligible_raw: dict[int, dict[date, Decimal]] = defaultdict(dict)
    for security_id, price_date, close in eligible_price_rows:
        eligible_raw[security_id][price_date] = Decimal(close)
    prices: dict[int, SortedPriceSeries] = {
        sid: SortedPriceSeries.from_mapping(series) for sid, series in eligible_raw.items()
    }

    split_factors = load_split_factors(session, security_ids)
    out: list[ExternalFlowEntry] = []
    issues: list[ExternalFlowIssue] = []
    for (flow_date, security_key), group in grouped.items():
        net_quantity = Decimal(0)
        owner_override_applied = False
        for component in group:
            if component.override == "internal":
                owner_override_applied = True
                continue
            amount_decision = classify_transaction_cashflow(
                component.type,
                component.subtype,
                Decimal(0),
                override=component.override,
                name=component.name,
            )
            quantity = abs(component.quantity) * split_factors.factor_after(
                component.security_id, flow_date
            )
            if component.override == "external_in" or (
                amount_decision is not None
                and amount_decision.classification == "external_in"
                and amount_decision.rule.startswith("name.")
            ):
                owner_override_applied = owner_override_applied or component.override is not None
                net_quantity += quantity
            elif component.override == "external_out" or (
                amount_decision is not None
                and amount_decision.classification == "external_out"
                and amount_decision.rule.startswith("name.")
            ):
                owner_override_applied = owner_override_applied or component.override is not None
                net_quantity -= quantity
            elif amount_decision is not None and amount_decision.classification == "internal":
                continue
            elif component.subtype == "external_asset_transfer_in":
                net_quantity += quantity
            elif component.subtype == "external_asset_transfer_out":
                net_quantity -= quantity
            else:
                net_quantity += component.quantity * split_factors.factor_after(
                    component.security_id, flow_date
                )
        if net_quantity == 0:
            continue

        price_candidates: list[tuple[date, int, Decimal]] = []
        direct_sids = {component.security_id for component in group}
        ticker_sids = sibling_sids.get(security_key, set())
        for sid_pool, series_map in (
            (direct_sids, prices),
            (ticker_sids, prices),
        ):
            for security_id in sid_pool:
                sorted_series = series_map.get(security_id)
                if sorted_series is None:
                    continue
                entry = sorted_series.last_known_entry_on_or_before(flow_date)
                if entry is not None and (flow_date - entry[0]).days <= 14:
                    price_candidates.append((entry[0], security_id, entry[1]))
            if price_candidates:
                break
        if not price_candidates:
            component_ids = tuple(sorted(component.transaction_id for component in group))
            issues.append(
                ExternalFlowIssue(
                    code="share_transfer_price_unavailable",
                    date=flow_date,
                    security_key=security_key,
                    component_transaction_ids=component_ids,
                )
            )
            continue
        valuation_date, valuation_security_id, valuation_price = max(price_candidates)
        valuation_source: ValuationPriceSource = "historical_close"

        signed_amount = net_quantity * valuation_price
        classification: FlowClassification = "external_in" if signed_amount > 0 else "external_out"
        transaction_ids = tuple(sorted(component.transaction_id for component in group))
        account_ids = tuple(sorted({component.account_id for component in group}))
        providers = sorted({component.provider for component in group})
        ticker = next((component.ticker for component in group if component.ticker), None)
        grouped_security_ids = tuple(sorted({component.security_id for component in group}))
        pure_rsu = bool(transaction_ids) and all(
            tx_id in rsu_delivery_ids for tx_id in transaction_ids
        )
        out.append(
            ExternalFlowEntry(
                flow_id=f"share-transfer:{flow_date.isoformat()}:{security_key}",
                date=flow_date,
                source_kind="share_transfer_valuation",
                source_provider=providers[0] if len(providers) == 1 else "multiple",
                signed_external_amount=signed_amount,
                classification=classification,
                classification_source=(
                    "override" if owner_override_applied else "derived_share_transfer_net"
                ),
                classification_rule=(
                    "rsu.net_share_delivery_valued_at_available_price"
                    if pure_rsu and signed_amount > 0
                    else "share_transfer.net_quantity_valued_at_available_price"
                ),
                currency="USD",
                component_transaction_ids=transaction_ids,
                account_ids=account_ids,
                security_id=valuation_security_id,
                security_ids=grouped_security_ids,
                ticker=ticker,
                name=(
                    f"RSU net share delivery{f' ({ticker})' if ticker else ''}"
                    if pure_rsu and signed_amount > 0
                    else f"Unmatched share transfer{f' ({ticker})' if ticker else ''}"
                ),
                type="derived",
                subtype=(
                    "rsu_net_share_delivery"
                    if pure_rsu and signed_amount > 0
                    else "unmatched_share_transfer"
                ),
                valuation_price=valuation_price,
                valuation_price_date=valuation_date,
                valuation_price_source=valuation_source,
                transaction_origin="derived_share_transfer",
            )
        )
    return out, issues

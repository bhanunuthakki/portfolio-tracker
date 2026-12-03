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
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import date, timedelta
from decimal import Decimal
from typing import Literal, cast

from sqlalchemy import or_, select
from sqlalchemy.orm import Session

from portfolio_tracker.models import (
    Account,
    CashFlowReconciliationDecision,
    CashFlowSourceAttestation,
    CashFlowSourceAttestationEventLink,
    CashFlowSourceEvent,
    InvestmentTransaction,
    InvestmentTransactionType,
    Item,
    Price,
    Security,
    TransactionOverride,
)
from portfolio_tracker.services.active_items import valued_account_ids
from portfolio_tracker.services.cashflow_source_coverage import (
    canonical_decision_payload_sha256,
    canonical_source_event_set_sha256,
    decision_date_basis_matches_source,
)
from portfolio_tracker.services.provider_decision_rules import RuleResolution as RuleResolution
from portfolio_tracker.services.provider_decision_rules import resolve as resolve_by_rule
from portfolio_tracker.services.splits import load_split_factors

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


def signed_cashflow(
    tx_type: str,
    tx_subtype: str | None,
    amount: Decimal,
    override: str | None = None,
    name: str | None = None,
) -> Decimal:
    decision = classify_transaction_cashflow(
        tx_type, tx_subtype, amount, override=override, name=name
    )
    return decision.signed_external_amount if decision is not None else Decimal(0)


def is_external_cashflow(
    tx_type: str,
    tx_subtype: str | None,
    override: str | None = None,
    name: str | None = None,
) -> bool:
    decision = classify_transaction_cashflow(
        tx_type, tx_subtype, Decimal(1), override=override, name=name
    )
    return decision is not None and decision.classification != "internal"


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
    direct_source_rows = session.execute(
        select(CashFlowSourceEvent, CashFlowSourceAttestation)
        .join(
            CashFlowSourceAttestation,
            CashFlowSourceAttestation.attestation_id == CashFlowSourceEvent.attestation_id,
        )
        .where(CashFlowSourceAttestation.account_id.in_(accounts))
    ).all()
    linked_source_rows = session.execute(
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
        .where(CashFlowSourceAttestation.account_id.in_(accounts))
    ).all()
    source_rows = [*direct_source_rows, *linked_source_rows]
    if not source_rows:
        return {}, frozenset(), (), ()

    memberships_by_event: dict[
        str, dict[int, tuple[CashFlowSourceEvent, CashFlowSourceAttestation]]
    ] = defaultdict(dict)
    events_by_attestation: dict[int, dict[str, CashFlowSourceEvent]] = defaultdict(dict)
    attestations: dict[int, CashFlowSourceAttestation] = {}
    for event, attestation in source_rows:
        memberships_by_event[event.source_event_id][attestation.attestation_id] = (
            event,
            attestation,
        )
        events_by_attestation[attestation.attestation_id][event.source_event_id] = event
        attestations[attestation.attestation_id] = attestation
    decisions = (
        session.execute(
            select(CashFlowReconciliationDecision).where(
                CashFlowReconciliationDecision.source_event_id.in_(memberships_by_event)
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
    current_by_event: dict[str, list[CashFlowReconciliationDecision]] = defaultdict(list)
    for decision in decisions:
        if decision.superseded_at is None:
            current_by_event[decision.source_event_id].append(decision)

    managed_groups: dict[str, list[_ManagedDecision]] = defaultdict(list)
    issues: list[ExternalFlowIssue] = []
    rule_resolutions: list[RuleResolution] = []
    invalid_attestation_ids: set[int] = set()
    for attestation_id, attestation_events in events_by_attestation.items():
        attestation = attestations[attestation_id]
        if (
            attestation.source_event_set_sha256 is not None
            and attestation.source_event_set_sha256
            != canonical_source_event_set_sha256(tuple(attestation_events.values()))
        ):
            invalid_attestation_ids.add(attestation_id)
            if attestation.coverage_end > start_date and attestation.coverage_start <= end_date:
                issues.append(
                    ExternalFlowIssue(
                        "provenance_source_event_set_digest_mismatch",
                        max(start_date + timedelta(days=1), attestation.coverage_start),
                        attestation.attestation_key,
                        (),
                    )
                )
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
        # Keep the first still-current evidence membership as the canonical
        # receipt lineage. A later sliding-window capture may corroborate the
        # same stable provider event, but must not churn an otherwise identical
        # performance receipt merely because its requested range changed.
        events[source_event_id] = min(
            candidates,
            key=lambda membership: membership[1].attestation_id,
        )
    target_owners: dict[str, list[str]] = defaultdict(list)
    for source_event_id, (event, attestation) in events.items():
        if (
            attestation.superseded_at is not None
            or attestation.superseded_by_attestation_id is not None
        ):
            continue
        if attestation.attestation_id in invalid_attestation_ids:
            continue
        current = current_by_event[source_event_id]
        issue_date = _source_event_date(event)
        if len(current) != 1:
            code = (
                "provenance_current_decision_missing"
                if not current
                else "provenance_current_decision_conflict"
            )
            # Only fail the requested window for source events whose evidence
            # date can affect it. Targeted rows are still withheld globally.
            if start_date < issue_date <= end_date:
                issues.append(ExternalFlowIssue(code, issue_date, source_event_id, ()))
            continue
        decision = current[0]
        effective_date = decision.effective_date or issue_date
        if not (start_date < effective_date <= end_date):
            continue
        code: ExternalFlowIssueCode | None = None
        if decision.approved_at is None:
            code = "provenance_current_decision_unapproved"
        elif decision.decision_payload_sha256 != canonical_decision_payload_sha256(decision):
            code = "provenance_decision_payload_digest_mismatch"
        elif not decision_date_basis_matches_source(decision, event):
            code = "provenance_effective_date_basis_mismatch"
        elif decision.resolution_kind == "unresolved":
            code = "provenance_current_decision_unresolved"
        elif decision.confidence == "provisional":
            code = "provenance_current_decision_provisional"
        if code == "provenance_current_decision_unresolved":
            resolution = resolve_by_rule(
                session,
                event,
                attestation,
                decision,
                accounts,
                window_start=start_date,
                window_end=end_date,
            )
            if resolution is not None:
                # The record stays on the ordinary transaction path; the
                # ledger verifies below that it is treated as the rule says.
                rule_resolutions.append(resolution)
                continue
        if code is not None:
            issues.append(
                ExternalFlowIssue(
                    code,
                    effective_date,
                    source_event_id,
                    (),
                )
            )
            continue
        target_id = decision.target_transaction_id
        if target_id is None:
            # Internal/excluded source events can close without a transaction;
            # they deliberately contribute no cash flow.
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
                decision.effective_date or _source_event_date(events[source_event_ids[0]][0]),
                target_id,
                (target_id,),
            )
        )
    return (
        {
            target_id: tuple(sorted(rows, key=lambda row: row.decision.decision_key))
            for target_id, rows in managed_groups.items()
        },
        all_target_ids,
        tuple(issues),
        tuple(rule_resolutions),
    )


def superseded_share_transfer_ids(
    transactions: Sequence[InvestmentTransaction],
) -> frozenset[str]:
    """Provider rows that duplicate an explicit ACATS row for the same move.

    * A sending broker can report an outgoing share transfer as a bare
      ``transfer`` row. When an ACATS (``external_asset_transfer_in/out``) row
      records the same account, security, date and share count, the ACATS row
      owns the movement.
    * A receiving broker can report an incoming ACATS a second time as a
      ``fee`` row that carries the security, the share count and the full
      market value as its amount. When an ACATS row in the same account records
      the same security and share count within five days, the fee row is the
      duplicate. Its amount is not a fee.

    Share walks, cash walks and the flow ledger skip these rows so one move
    counts once. Stored provider rows are unchanged.
    """
    acats_rows = [
        tx
        for tx in transactions
        if tx.type == InvestmentTransactionType.CASH.value
        and tx.security_id is not None
        and (tx.subtype or "").lower().strip() in _SHARE_TRANSFER_SUBTYPES
    ]
    if not acats_rows:
        return frozenset()
    exact_keys = {
        (tx.account_id, tx.security_id, tx.date, abs(Decimal(tx.quantity or 0)))
        for tx in acats_rows
    }
    by_position: dict[tuple[int, int, Decimal], list[date]] = defaultdict(list)
    for tx in acats_rows:
        assert tx.security_id is not None
        by_position[(tx.account_id, tx.security_id, abs(Decimal(tx.quantity or 0)))].append(tx.date)
    superseded: set[str] = set()
    for tx in transactions:
        if tx.security_id is None or not tx.quantity:
            continue
        quantity = abs(Decimal(tx.quantity))
        if tx.type == InvestmentTransactionType.TRANSFER.value:
            if (tx.account_id, tx.security_id, tx.date, quantity) in exact_keys:
                superseded.add(tx.plaid_investment_transaction_id)
        elif tx.type == InvestmentTransactionType.FEE.value and any(
            abs((acats_date - tx.date).days) <= 5
            for acats_date in by_position.get((tx.account_id, tx.security_id, quantity), ())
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
                issues.append(
                    ExternalFlowIssue(
                        "provenance_target_transaction_account_mismatch",
                        decision.effective_date or transaction.date,
                        managed.event.source_event_id,
                        (transaction_id,),
                    )
                )
                continue
            if any(transaction.currency != row.event.currency for row in managed_group):
                issues.append(
                    ExternalFlowIssue(
                        "provenance_target_transaction_economics_mismatch",
                        decision.effective_date or transaction.date,
                        managed.event.source_event_id,
                        (transaction_id,),
                    )
                )
                continue
            if any(
                row.decision.effective_date_basis == "provider_posting"
                and row.decision.effective_date != transaction.date
                for row in managed_group
            ):
                issues.append(
                    ExternalFlowIssue(
                        "provenance_effective_date_basis_mismatch",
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
                    source_attestation_keys=tuple(
                        sorted({row.attestation.attestation_key for row in managed_group})
                    ),
                    active_decision_keys=tuple(
                        sorted(row.decision.decision_key for row in managed_group)
                    ),
                    decision_authorities=tuple(
                        sorted(
                            {
                                cast(DecisionAuthority, row.decision.decision_authority)
                                for row in managed_group
                            }
                        )
                    ),
                    decision_confidences=tuple(
                        sorted(
                            {
                                cast(DecisionConfidence, row.decision.confidence)
                                for row in managed_group
                            }
                        )
                    ),
                    assumption_codes=tuple(
                        sorted(
                            {
                                row.decision.assumption_code
                                for row in managed_group
                                if row.decision.assumption_code
                            }
                        )
                    ),
                    effective_date_bases=tuple(
                        sorted(
                            {
                                cast(EffectiveDateBasis, row.decision.effective_date_basis)
                                for row in managed_group
                                if row.decision.effective_date_basis
                            }
                        )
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


def effective_transaction_classifications(
    session: Session,
    transactions: tuple[InvestmentTransaction, ...],
    *,
    account_ids: frozenset[int],
) -> dict[str, str | None]:
    """Project transaction rows through the canonical cash-flow authority.

    Provenance decisions can supersede the legacy override/name/subtype rules,
    including by excluding a row or withholding it after failed validation.
    Build the same ledger consumed by performance over the full persisted date
    domain, then use heuristics only for transactions that have never been
    provenance-managed.
    """
    if not transactions:
        return {}
    ledger = build_external_flow_ledger(
        session,
        date.min,
        date.max,
        account_ids=account_ids,
    )
    canonical = dict(ledger.provenance_transaction_classifications)
    for resolution in ledger.rule_resolutions:
        canonical.setdefault(resolution.record_transaction_id, resolution.classification)
    managed_ids = ledger.provenance_target_ids | frozenset(
        resolution.record_transaction_id for resolution in ledger.rule_resolutions
    )
    overrides = load_transaction_overrides(session)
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
    earliest = min(flow_date for flow_date, _ in grouped) - timedelta(days=14)
    price_rows = session.execute(
        select(Price.security_id, Price.date, Price.close)
        .where(Price.security_id.in_(security_ids))
        .where(Price.position_price_trade_eligibility_clause())
        .where(Price.close > 0)
        .where(Price.date >= earliest)
        .where(Price.date <= end_date)
    ).all()
    prices: dict[int, dict[date, Decimal]] = defaultdict(dict)
    for security_id, price_date, close in price_rows:
        prices[security_id][price_date] = Decimal(close)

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
        for security_id in {component.security_id for component in group}:
            available_prices = prices.get(security_id, {})
            usable_dates = [
                price_date
                for price_date in available_prices
                if flow_date - timedelta(days=14) <= price_date <= flow_date
            ]
            if usable_dates:
                price_date = max(usable_dates)
                price_candidates.append((price_date, security_id, available_prices[price_date]))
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

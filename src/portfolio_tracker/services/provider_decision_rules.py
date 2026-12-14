"""Deterministic resolution of known provider-unresolved cash-flow decisions.

Provider synchronization records a provider-authored ``unresolved`` decision
when a delivered row cannot be classified automatically. Some of these rows
have one unambiguous economic reading that the stored evidence proves. This
module resolves exactly those patterns, and nothing else:

* ``contribution_inflow``: a provider transfer described exactly as
  "contribution" with a positive source amount is an external inflow
  (employer/payroll contribution).
* ``zero_economics``: a row with zero amount and zero quantity moves no money
  and no shares, so it contributes no flow.
* ``paired_in_kind_transfer``: an in-kind share transfer whose equal and
  opposite ACATS leg is recorded in another account of the same return
  universe moved shares inside the portfolio, so it is internal.
* ``rsu_vest_lapse``: a zero-dollar ``lapse`` row in an owner-ruled zero-value
  flow-through vesting account (e.g., Schwab Equity Awards) records gross RSU
  vesting before tax withholding and share delivery, so it contributes no
  external cash flow itself.
* ``rsu_net_share_delivery``: a zero-dollar positive-quantity ``other`` share
  delivery corroborated by an equal-or-larger ``lapse`` of the same security
  in a sibling owner-ruled vesting account at the same institution within seven
  days is a net RSU compensation inflow valued at the delivery-date close.

A rule never overrides an owner or statement decision, never invents an
amount, and requires the provider record to resolve to exactly one stored
transaction in the attested account. Consumers must verify that the canonical
ledger treats the record the way the rule says, and fail closed when it does
not. Every resolution is reported with its rule code.
"""

from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass
from datetime import date, timedelta
from decimal import Decimal
from typing import Literal

from sqlalchemy import select
from sqlalchemy.orm import Session

from portfolio_tracker.models import (
    Account,
    CashFlowReconciliationDecision,
    CashFlowSourceAttestation,
    CashFlowSourceEvent,
    InvestmentTransaction,
)
from portfolio_tracker.services.owner_rulings import zero_value_account_ids

RuleCode = Literal[
    "contribution_inflow",
    "zero_economics",
    "paired_in_kind_transfer",
    "rsu_vest_lapse",
    "rsu_net_share_delivery",
]
RuleClassification = Literal["external_in", "internal"]

_CONTRIBUTION_ASSUMPTIONS = frozenset({"provider_transfer_classification_unresolved"})
_ACTIVITY_TYPE_ASSUMPTIONS = frozenset({"provider_activity_type_unresolved"})
_IN_KIND_ASSUMPTIONS = frozenset(
    {"provider_in_kind_requires_reconciliation", "provider_external_cash_amount_zero"}
)
_ACATS_IN = "external_asset_transfer_in"
_ACATS_OUT = "external_asset_transfer_out"
_PAIR_WINDOW = timedelta(days=5)
_RSU_VEST_WINDOW = timedelta(days=7)
_QUANTITY_TOLERANCE = Decimal("0.000001")


@dataclass(frozen=True)
class RuleResolution:
    source_event_id: str
    rule: RuleCode
    classification: RuleClassification
    record_transaction_id: str
    event_date: date


def _direction(transaction: InvestmentTransaction) -> Literal["in", "out"] | None:
    subtype = (transaction.subtype or "").lower().strip()
    name = (transaction.name or "").lower()
    if subtype == _ACATS_OUT or "outgoing" in name or "transfer out" in name:
        return "out"
    if subtype == _ACATS_IN or "incoming" in name or "transfer in" in name:
        return "in"
    return None


def _has_opposite_leg(
    session: Session, transaction: InvestmentTransaction, universe: frozenset[int]
) -> bool:
    direction = _direction(transaction)
    if direction is None or transaction.security_id is None:
        return False
    quantity = abs(Decimal(transaction.quantity or 0))
    if quantity == 0:
        return False
    opposite_subtype = _ACATS_IN if direction == "out" else _ACATS_OUT
    others = universe - {transaction.account_id}
    if not others:
        return False
    candidates = session.scalars(
        select(InvestmentTransaction)
        .where(InvestmentTransaction.account_id.in_(others))
        .where(InvestmentTransaction.security_id == transaction.security_id)
        .where(InvestmentTransaction.subtype == opposite_subtype)
        .where(InvestmentTransaction.date >= transaction.date - _PAIR_WINDOW)
        .where(InvestmentTransaction.date <= transaction.date + _PAIR_WINDOW)
    ).all()
    return any(
        abs(abs(Decimal(candidate.quantity or 0)) - quantity) <= _QUANTITY_TOLERANCE
        for candidate in candidates
    )


def _is_rsu_lapse_tx(transaction: InvestmentTransaction) -> bool:
    return (transaction.type or "").strip().lower() == "lapse" or (
        transaction.subtype or ""
    ).strip().lower() == "lapse"


def _has_sibling_rsu_lapse(
    session: Session,
    transaction: InvestmentTransaction,
    universe: frozenset[int],
    *,
    ruling_start: date,
    ruling_end: date,
) -> bool:
    if transaction.security_id is None:
        return False
    quantity = Decimal(transaction.quantity or 0)
    if quantity <= 0:
        return False
    account = session.get(Account, transaction.account_id)
    if account is None:
        return False
    window_start = transaction.date - _RSU_VEST_WINDOW
    check_start = min(ruling_start, window_start)
    check_end = max(ruling_end, transaction.date)
    ruled_zero = zero_value_account_ids(session, check_start, check_end)
    if transaction.account_id in ruled_zero:
        return False
    sibling_vest_accounts = session.scalars(
        select(Account.account_id)
        .where(Account.item_id == account.item_id)
        .where(Account.account_id != transaction.account_id)
        .where(Account.account_id.in_(universe & ruled_zero))
    ).all()
    if not sibling_vest_accounts:
        return False
    lapses = [
        row
        for row in session.scalars(
            select(InvestmentTransaction)
            .where(InvestmentTransaction.account_id.in_(sibling_vest_accounts))
            .where(InvestmentTransaction.security_id == transaction.security_id)
            .where(InvestmentTransaction.date >= window_start)
            .where(InvestmentTransaction.date <= transaction.date)
        ).all()
        if _is_rsu_lapse_tx(row)
    ]
    if not lapses:
        return False
    total_lapsed = sum((abs(Decimal(row.quantity or 0)) for row in lapses), Decimal(0))
    # Cap cumulative deliveries across the overlapping vest window so one lapse
    # cannot corroborate multiple deliveries whose combined shares exceed it.
    earliest_lapse = min(row.date for row in lapses)
    latest_lapse = max(row.date for row in lapses)
    recipient_accounts = session.scalars(
        select(Account.account_id)
        .where(Account.item_id == account.item_id)
        .where(Account.account_id.in_(universe - ruled_zero))
    ).all()
    deliveries = session.scalars(
        select(InvestmentTransaction)
        .where(InvestmentTransaction.account_id.in_(recipient_accounts))
        .where(InvestmentTransaction.security_id == transaction.security_id)
        .where(InvestmentTransaction.date >= earliest_lapse)
        .where(InvestmentTransaction.date <= latest_lapse + _RSU_VEST_WINDOW)
    ).all()
    total_delivered = sum(
        (
            Decimal(row.quantity or 0)
            for row in deliveries
            if (row.type or "").strip().lower() == "other"
            and (row.subtype or "").strip().lower() == "other"
            and Decimal(row.amount or 0) == 0
            and Decimal(row.quantity or 0) > 0
        ),
        Decimal(0),
    )
    return (
        total_lapsed + _QUANTITY_TOLERANCE >= quantity
        and total_lapsed + _QUANTITY_TOLERANCE >= total_delivered
    )


def resolve(
    session: Session,
    event: CashFlowSourceEvent,
    attestation: CashFlowSourceAttestation,
    decision: CashFlowReconciliationDecision,
    universe: frozenset[int],
    *,
    window_start: date | None = None,
    window_end: date | None = None,
) -> RuleResolution | None:
    """Return the deterministic resolution for one current unresolved decision."""
    if decision.resolution_kind != "unresolved" or decision.decision_authority != "provider":
        return None
    if decision.superseded_at is not None or not event.source_record_id:
        return None
    transaction = session.get(InvestmentTransaction, event.source_record_id)
    if transaction is None or transaction.account_id != attestation.account_id:
        return None
    amount = Decimal(transaction.amount or 0)
    quantity = Decimal(transaction.quantity or 0)
    source_amount = Decimal(event.source_amount)
    resolved_date = (
        event.activity_date or event.process_date or event.settlement_date or transaction.date
    )
    ruling_start = resolved_date if window_start is None else min(window_start, resolved_date)
    ruling_end = resolved_date if window_end is None else max(window_end, resolved_date)

    def found(rule: RuleCode, classification: RuleClassification) -> RuleResolution:
        return RuleResolution(
            source_event_id=event.source_event_id,
            rule=rule,
            classification=classification,
            record_transaction_id=transaction.plaid_investment_transaction_id,
            event_date=resolved_date,
        )

    if amount == 0 and quantity == 0 and source_amount == 0:
        return found("zero_economics", "internal")
    if (
        decision.assumption_code in _CONTRIBUTION_ASSUMPTIONS
        and (transaction.name or "").strip().lower() == "contribution"
        and amount > 0
        and source_amount > 0
    ):
        return found("contribution_inflow", "external_in")
    if (
        decision.assumption_code in _IN_KIND_ASSUMPTIONS
        and amount == 0
        and quantity != 0
        and _has_opposite_leg(session, transaction, universe)
    ):
        return found("paired_in_kind_transfer", "internal")
    if (
        decision.assumption_code in _ACTIVITY_TYPE_ASSUMPTIONS
        and amount == 0
        and source_amount == 0
        and quantity > 0
        and transaction.security_id is not None
    ):
        if _is_rsu_lapse_tx(transaction) and transaction.account_id in zero_value_account_ids(
            session, ruling_start, ruling_end
        ):
            return found("rsu_vest_lapse", "internal")
        if (
            (transaction.type or "").strip().lower() == "other"
            and (transaction.subtype or "").strip().lower() == "other"
            and _has_sibling_rsu_lapse(
                session,
                transaction,
                universe,
                ruling_start=ruling_start,
                ruling_end=ruling_end,
            )
        ):
            return found("rsu_net_share_delivery", "external_in")
    return None


def _chunked_ids(values: list[str], size: int = 900) -> Iterable[list[str]]:
    for idx in range(0, len(values), size):
        yield values[idx : idx + size]


def resolve_events(
    session: Session,
    rows: Iterable[
        tuple[CashFlowSourceEvent, CashFlowSourceAttestation, CashFlowReconciliationDecision]
    ],
    universe: frozenset[int],
    *,
    window_start: date | None = None,
    window_end: date | None = None,
) -> dict[str, RuleResolution]:
    """Batch-resolve each eligible (event, attestation, current decision) triple.

    Preloads target transactions and ACATS opposite-leg candidates in bulk so
    overlapping rolling attestations never trigger N+1 SQL queries.
    """
    candidates: list[
        tuple[CashFlowSourceEvent, CashFlowSourceAttestation, CashFlowReconciliationDecision]
    ] = []
    seen_event_ids: set[str] = set()
    for event, attestation, decision in rows:
        if event.source_event_id in seen_event_ids:
            continue
        if decision.resolution_kind != "unresolved" or decision.decision_authority != "provider":
            continue
        if decision.superseded_at is not None or not event.source_record_id:
            continue
        seen_event_ids.add(event.source_event_id)
        candidates.append((event, attestation, decision))
    if not candidates:
        return {}

    record_ids = sorted(
        {event.source_record_id for event, _, _ in candidates if event.source_record_id}
    )
    tx_by_id: dict[str, InvestmentTransaction] = {}
    for chunk in _chunked_ids(record_ids):
        for tx in session.scalars(
            select(InvestmentTransaction).where(
                InvestmentTransaction.plaid_investment_transaction_id.in_(chunk)
            )
        ).all():
            tx_by_id[tx.plaid_investment_transaction_id] = tx

    # Identify in-kind candidates needing ACATS opposite-leg lookup and bulk-fetch once.
    in_kind_sids: set[int] = set()
    in_kind_dates: list[date] = []
    for event, attestation, decision in candidates:
        if decision.assumption_code not in _IN_KIND_ASSUMPTIONS:
            continue
        tx = tx_by_id.get(event.source_record_id or "")
        if tx is None or tx.account_id != attestation.account_id or tx.security_id is None:
            continue
        if (
            Decimal(tx.amount or 0) == 0
            and Decimal(tx.quantity or 0) != 0
            and _direction(tx) is not None
        ):
            in_kind_sids.add(tx.security_id)
            in_kind_dates.append(tx.date)

    acats_by_key: dict[tuple[int, str], list[InvestmentTransaction]] = {}
    if in_kind_sids and universe:
        min_date = min(in_kind_dates) - _PAIR_WINDOW
        max_date = max(in_kind_dates) + _PAIR_WINDOW
        for cand in session.scalars(
            select(InvestmentTransaction)
            .where(InvestmentTransaction.account_id.in_(universe))
            .where(InvestmentTransaction.security_id.in_(in_kind_sids))
            .where(InvestmentTransaction.subtype.in_((_ACATS_IN, _ACATS_OUT)))
            .where(InvestmentTransaction.date >= min_date)
            .where(InvestmentTransaction.date <= max_date)
        ).all():
            if cand.security_id is not None and cand.subtype is not None:
                acats_by_key.setdefault((cand.security_id, cand.subtype), []).append(cand)

    resolved: dict[str, RuleResolution] = {}
    for event, attestation, decision in candidates:
        transaction = tx_by_id.get(event.source_record_id or "")
        if transaction is None or transaction.account_id != attestation.account_id:
            continue
        amount = Decimal(transaction.amount or 0)
        quantity = Decimal(transaction.quantity or 0)
        source_amount = Decimal(event.source_amount)
        resolved_date = (
            event.activity_date or event.process_date or event.settlement_date or transaction.date
        )
        ruling_start = resolved_date if window_start is None else min(window_start, resolved_date)
        ruling_end = resolved_date if window_end is None else max(window_end, resolved_date)

        if amount == 0 and quantity == 0 and source_amount == 0:
            resolved[event.source_event_id] = RuleResolution(
                source_event_id=event.source_event_id,
                rule="zero_economics",
                classification="internal",
                record_transaction_id=transaction.plaid_investment_transaction_id,
                event_date=resolved_date,
            )
            continue
        if (
            decision.assumption_code in _CONTRIBUTION_ASSUMPTIONS
            and (transaction.name or "").strip().lower() == "contribution"
            and amount > 0
            and source_amount > 0
        ):
            resolved[event.source_event_id] = RuleResolution(
                source_event_id=event.source_event_id,
                rule="contribution_inflow",
                classification="external_in",
                record_transaction_id=transaction.plaid_investment_transaction_id,
                event_date=resolved_date,
            )
            continue
        if (
            decision.assumption_code in _IN_KIND_ASSUMPTIONS
            and amount == 0
            and quantity != 0
            and transaction.security_id is not None
        ):
            direction = _direction(transaction)
            if direction is not None:
                opposite_subtype = _ACATS_IN if direction == "out" else _ACATS_OUT
                abs_qty = abs(quantity)
                pool = acats_by_key.get((transaction.security_id, opposite_subtype), ())
                if any(
                    cand.account_id != transaction.account_id
                    and abs((cand.date - transaction.date).days) <= _PAIR_WINDOW.days
                    and abs(abs(Decimal(cand.quantity or 0)) - abs_qty) <= _QUANTITY_TOLERANCE
                    for cand in pool
                ):
                    resolved[event.source_event_id] = RuleResolution(
                        source_event_id=event.source_event_id,
                        rule="paired_in_kind_transfer",
                        classification="internal",
                        record_transaction_id=transaction.plaid_investment_transaction_id,
                        event_date=resolved_date,
                    )
                    continue
        if (
            decision.assumption_code in _ACTIVITY_TYPE_ASSUMPTIONS
            and amount == 0
            and source_amount == 0
            and quantity > 0
            and transaction.security_id is not None
        ):
            if _is_rsu_lapse_tx(transaction) and transaction.account_id in zero_value_account_ids(
                session, ruling_start, ruling_end
            ):
                resolved[event.source_event_id] = RuleResolution(
                    source_event_id=event.source_event_id,
                    rule="rsu_vest_lapse",
                    classification="internal",
                    record_transaction_id=transaction.plaid_investment_transaction_id,
                    event_date=resolved_date,
                )
                continue
            if (
                (transaction.type or "").strip().lower() == "other"
                and (transaction.subtype or "").strip().lower() == "other"
                and _has_sibling_rsu_lapse(
                    session,
                    transaction,
                    universe,
                    ruling_start=ruling_start,
                    ruling_end=ruling_end,
                )
            ):
                resolved[event.source_event_id] = RuleResolution(
                    source_event_id=event.source_event_id,
                    rule="rsu_net_share_delivery",
                    classification="external_in",
                    record_transaction_id=transaction.plaid_investment_transaction_id,
                    event_date=resolved_date,
                )
    return resolved


resolve_provider_decisions_batch = resolve_events

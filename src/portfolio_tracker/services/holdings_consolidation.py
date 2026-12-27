"""Shared latest-snapshot loading and holdings consolidation primitives.

Moved out of `api/routes/portfolio.py` so services (`v1_snapshot`, `current_book`)
never import private functions from an API route module.
"""

from __future__ import annotations

from collections import defaultdict
from collections.abc import Mapping
from datetime import date
from decimal import Decimal

from sqlalchemy import select
from sqlalchemy.orm import Session

from portfolio_tracker.models import Account, HoldingSnapshot, Security
from portfolio_tracker.schemas import ConsolidatedHoldingOut, HoldingByAccountOut
from portfolio_tracker.services import cost_basis
from portfolio_tracker.services.active_items import active_account_ids
from portfolio_tracker.services.cost_basis import LotsBasis, OverrideBasis, PositionKey
from portfolio_tracker.services.option_contracts import stored_option


def latest_holding_rows(
    session: Session,
) -> list[tuple[HoldingSnapshot, Account, Security]]:
    """Return all active-account holdings rows at the latest observed snapshot date."""
    accts = active_account_ids(session)
    if not accts:
        return []
    latest_date = session.execute(
        select(HoldingSnapshot.snapshot_date)
        .where(HoldingSnapshot.account_id.in_(accts))
        .order_by(HoldingSnapshot.snapshot_date.desc())
        .limit(1)
    ).scalar_one_or_none()
    if latest_date is None:
        return []
    rows = session.execute(
        select(HoldingSnapshot, Account, Security)
        .join(Account, Account.account_id == HoldingSnapshot.account_id)
        .join(Security, Security.security_id == HoldingSnapshot.security_id)
        .where(HoldingSnapshot.snapshot_date == latest_date)
        .where(HoldingSnapshot.account_id.in_(accts))
        .order_by(Security.ticker, Account.name)
    ).all()
    return [(h, a, s) for h, a, s in rows]


def consolidate_holdings(
    snapshot_date: date,
    rows: list[tuple[HoldingSnapshot, Account, Security]],
    cost_basis_overrides: Mapping[PositionKey, OverrideBasis],
    open_tax_lots: Mapping[PositionKey, LotsBasis] | None = None,
) -> list[ConsolidatedHoldingOut]:
    """Group per-account holdings by security_id and compute weighted cost.

    Weighted average cost per share = sum(cost_basis) / sum(quantity), where
    cost_basis is the TOTAL acquisition cost (price × shares + fees) that
    `services/cost_basis.py` resolves for that holding. When any contributing
    account has no cost basis, the total covers only part of the shares: it is
    still reported, but the weighted average and unrealized P&L are withheld,
    because the uncovered shares would read as pure gain.
    """
    lots_by_key = open_tax_lots or {}
    grouped: dict[int, list[tuple[HoldingSnapshot, Account, Security]]] = defaultdict(list)
    for h, a, s in rows:
        grouped[s.security_id].append((h, a, s))

    out: list[ConsolidatedHoldingOut] = []
    for security_id, group in grouped.items():
        first_security = group[0][2]
        option = stored_option(first_security.option_contract_json, first_security.ticker)
        is_option = option is not None or first_security.type in ("option", "derivative")
        total_quantity = sum((h.quantity for h, _, _ in group), Decimal(0))
        per_account: list[HoldingByAccountOut] = []
        any_value: bool = False
        any_cost: bool = False
        missing_value: bool = False
        missing_cost: bool = False
        unreliable_reason: str | None = None
        total_value = Decimal(0)
        total_cost = Decimal(0)
        currency = "USD"
        for h, a, _ in group:
            key = (a.account_id, security_id)
            basis = cost_basis.resolve_basis(
                quantity=h.quantity,
                market_value=h.institution_value,
                broker_cost_basis=h.cost_basis,
                override=cost_basis_overrides.get(key),
                lots=lots_by_key.get(key),
                is_option=is_option,
            )
            unreliable_reason = unreliable_reason or basis.unreliable_reason
            per_account.append(
                HoldingByAccountOut(
                    account_id=a.account_id,
                    account_name=a.name,
                    quantity=h.quantity,
                    quantity_unit=(
                        "underlying_units"
                        if h.quantity_unit == "underlying_units"
                        else "unknown"
                        if is_option
                        else "shares"
                    ),
                    institution_value=h.institution_value,
                    cost_basis=basis.amount,
                    cost_basis_source=basis.source,
                    cost_basis_unreliable=basis.unreliable,
                    cost_basis_unreliable_reason=basis.unreliable_reason,
                )
            )
            currency = h.currency
            if h.institution_value is not None:
                any_value = True
                total_value += h.institution_value
            elif h.quantity != 0:
                missing_value = True
            if basis.amount is not None:
                any_cost = True
                total_cost += basis.amount
            elif h.quantity != 0 or h.institution_value:
                missing_cost = True
        if any_cost and missing_cost:
            unreliable_reason = cost_basis.PARTIAL_MISSING
        cost_complete = any_cost and not missing_cost
        weighted_avg = (
            (total_cost / total_quantity) if cost_complete and total_quantity > 0 else None
        )
        unrealized = (
            (total_value - total_cost)
            if cost_complete and any_value and not missing_value
            else None
        )
        out.append(
            ConsolidatedHoldingOut(
                snapshot_date=snapshot_date,
                security_id=security_id,
                ticker=first_security.ticker,
                name=first_security.name,
                total_quantity=total_quantity,
                option_contract=option,
                total_value=total_value if any_value else None,
                total_cost_basis=total_cost if any_cost else None,
                weighted_avg_cost_per_share=weighted_avg,
                unrealized_pnl=unrealized,
                accounts=per_account,
                currency=currency,
                has_unreliable_cost_basis=unreliable_reason is not None,
                cost_basis_unreliable_reason=unreliable_reason,
            )
        )
    out.sort(key=lambda h: -(float(h.total_value) if h.total_value is not None else 0))
    return out

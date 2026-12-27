"""Holdings, transactions, positioning, and data-quality endpoints."""

from __future__ import annotations

from collections import defaultdict
from collections.abc import Mapping
from datetime import date
from decimal import Decimal
from typing import Annotated

from fastapi import APIRouter, Depends, Query
from sqlalchemy import select
from sqlalchemy.orm import Session

from portfolio_tracker.db import get_session
from portfolio_tracker.models import (
    Account,
    HoldingSnapshot,
    InvestmentTransaction,
    Security,
)
from portfolio_tracker.schemas import (
    ConsolidatedHoldingOut,
    DataQualityReportOut,
    HoldingByAccountOut,
    InvestmentTransactionOut,
    PositioningOut,
)
from portfolio_tracker.services import cost_basis, data_quality
from portfolio_tracker.services import positioning as positioning_service
from portfolio_tracker.services.active_items import active_account_ids
from portfolio_tracker.services.cost_basis import LotsBasis, OverrideBasis, PositionKey
from portfolio_tracker.services.external_flow_ledger import (
    effective_transaction_classifications,
    load_transaction_overrides,
)
from portfolio_tracker.services.option_contracts import stored_option
from portfolio_tracker.services.v1_common import trailing_window

router = APIRouter(prefix="/api/portfolio", tags=["portfolio"])


@router.get("/holdings", response_model=list[ConsolidatedHoldingOut])
def latest_holdings_consolidated(
    session: Annotated[Session, Depends(get_session)],
) -> list[ConsolidatedHoldingOut]:
    """Return the latest holdings rolled up by security across all accounts.

    Each consolidated row carries a per-account drill-down so the UI can
    expand it. The TWR / performance pipeline continues to operate on the
    raw per-account snapshot rows — this rollup is presentation only.

    Cost basis comes from imported open tax lots, then an override, then the
    broker snapshot — see `services/cost_basis.py`.
    """
    rows = _latest_holding_rows(session)
    if not rows:
        return []
    snapshot_date = rows[0][0].snapshot_date
    return _consolidate_holdings(
        snapshot_date,
        rows,
        cost_basis.load_override_bases(session),
        cost_basis.load_lots_bases(session),
    )


def _latest_holding_rows(
    session: Session,
) -> list[tuple[HoldingSnapshot, Account, Security]]:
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


def _consolidate_holdings(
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


@router.get("/transactions", response_model=list[InvestmentTransactionOut])
def transactions(
    session: Annotated[Session, Depends(get_session)],
    start_date: date | None = Query(default=None),
    end_date: date | None = Query(default=None),
    limit: int = Query(default=500, ge=1, le=5000),
) -> list[InvestmentTransactionOut]:
    start_date, end_date = trailing_window(start_date, end_date, 730)  # 24 months default

    accts = active_account_ids(session)
    if not accts:
        return []
    rows = session.execute(
        select(InvestmentTransaction, Account, Security)
        .join(Account, Account.account_id == InvestmentTransaction.account_id)
        .join(
            Security,
            Security.security_id == InvestmentTransaction.security_id,
            isouter=True,
        )
        .where(InvestmentTransaction.date >= start_date)
        .where(InvestmentTransaction.date <= end_date)
        .where(InvestmentTransaction.account_id.in_(accts))
        .order_by(InvestmentTransaction.date.desc())
        .limit(limit)
    ).all()

    overrides = load_transaction_overrides(session)
    transaction_rows = tuple(t for t, _a, _s in rows)
    effective_classifications = effective_transaction_classifications(
        session,
        transaction_rows,
        account_ids=accts,
    )
    return [
        InvestmentTransactionOut(
            plaid_investment_transaction_id=t.plaid_investment_transaction_id,
            account_id=a.account_id,
            account_name=a.name,
            security_id=s.security_id if s is not None else None,
            ticker=s.ticker if s is not None else None,
            date=t.date,
            name=t.name,
            quantity=t.quantity,
            amount=t.amount,
            price=t.price,
            fees=t.fees,
            type=t.type,
            subtype=t.subtype,
            currency=t.currency,
            override_classification=overrides.get(t.plaid_investment_transaction_id),
            effective_classification=effective_classifications.get(
                t.plaid_investment_transaction_id
            ),
        )
        for t, a, s in rows
    ]


@router.get("/positioning", response_model=PositioningOut)
def positioning_endpoint(
    session: Annotated[Session, Depends(get_session)],
    start_date: date | None = Query(default=None),
    end_date: date | None = Query(default=None),
) -> PositioningOut:
    """Portfolio positioning — how the latest book splits across asset type,
    sector, region, and account tax-treatment, plus concentration stats and a
    per-ticker correlation/beta table vs SPY, QQQ, and the policy mix.

    Breakdowns are value-weighted over current market value. The correlation
    window defaults to the trailing year (the beta default); sector/region
    come from `security_classifications` (yfinance-enriched, user-overridable).
    """
    start_date, end_date = trailing_window(start_date, end_date)
    return positioning_service.compute_positioning(session, start_date, end_date)


@router.get("/data-quality", response_model=DataQualityReportOut)
def data_quality_report(
    session: Annotated[Session, Depends(get_session)],
) -> DataQualityReportOut:
    """Surface every data-quality issue we know about so you can decide
    which need manual fixes (e.g., entering cost basis for SoFi positions)
    and which are inherent limits (e.g., yfinance can't price options)."""
    return data_quality.build_report(session)

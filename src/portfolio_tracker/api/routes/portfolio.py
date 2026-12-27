"""Holdings, transactions, positioning, and data-quality endpoints."""

from __future__ import annotations

from datetime import date
from typing import Annotated

from fastapi import APIRouter, Depends, Query
from sqlalchemy import select
from sqlalchemy.orm import Session

from portfolio_tracker.db import get_session
from portfolio_tracker.models import (
    Account,
    InvestmentTransaction,
    Security,
)
from portfolio_tracker.schemas import (
    ConsolidatedHoldingOut,
    DataQualityReportOut,
    InvestmentTransactionOut,
    PositioningOut,
)
from portfolio_tracker.services import cost_basis, data_quality
from portfolio_tracker.services import positioning as positioning_service
from portfolio_tracker.services.active_items import active_account_ids
from portfolio_tracker.services.external_flow_ledger import (
    effective_transaction_classifications,
    load_transaction_overrides,
)
from portfolio_tracker.services.holdings_consolidation import (
    consolidate_holdings as _consolidate_holdings,
)
from portfolio_tracker.services.holdings_consolidation import (
    latest_holding_rows as _latest_holding_rows,
)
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

"""Holdings, transactions, positioning, and data-quality endpoints."""

from __future__ import annotations

from collections import defaultdict
from datetime import date
from decimal import Decimal
from typing import Annotated

from fastapi import APIRouter, Depends, Query
from sqlalchemy import select
from sqlalchemy.orm import Session

from portfolio_tracker.db import get_session
from portfolio_tracker.models import (
    Account,
    CostBasisOverride,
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
from portfolio_tracker.services import data_quality
from portfolio_tracker.services import positioning as positioning_service
from portfolio_tracker.services.active_items import active_account_ids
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

    Cost basis falls back to `cost_basis_overrides` when the snapshot's
    value is NULL — see `services/overrides.py` for the merge logic.
    """
    rows = _latest_holding_rows(session)
    if not rows:
        return []
    snapshot_date = rows[0][0].snapshot_date
    overrides = _load_cost_basis_overrides(session)
    return _consolidate_holdings(snapshot_date, rows, overrides)


def _load_cost_basis_overrides(
    session: Session,
) -> dict[tuple[int, int], tuple[Decimal, str]]:
    """Map (account_id, security_id) → (total_cost_basis, source).

    `source` is one of `manual` / `inferred_acats` / `inferred_1099` per
    the row's origin marker (see migration 0012). Consumers use it to
    decide whether to badge the row in the UI.
    """
    rows = session.execute(select(CostBasisOverride)).scalars().all()
    return {(o.account_id, o.security_id): (o.total_cost_basis, o.source) for o in rows}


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


# Below this dollar size we don't bother flagging — a $50 position with a
# $1 reported cost basis isn't worth surfacing as a data-quality issue.
_UNRELIABLE_MIN_VALUE = Decimal("1000")
# Reported cost basis must be at least this fraction of market value to be
# considered plausible. Tuned against the observed pattern of broker rows
# returning $15–$100 cost for positions worth thousands.
_UNRELIABLE_COST_RATIO = Decimal("0.05")


def _is_cost_basis_unreliable(
    cost_basis: Decimal | None, institution_value: Decimal | None
) -> bool:
    """Heuristic: broker-reported cost basis is implausibly low vs market value.

    Catches three broken patterns Plaid/SnapTrade emit for ACATS-in or
    outside-retention positions:
      * Cost basis NULL on a non-trivial position (broker omitted it entirely)
      * Cost basis $0 or negative
      * Cost basis < 5% of market value

    Only fires when the position is worth at least $1k so trivial junk doesn't
    add noise.
    """
    if institution_value is None or institution_value < _UNRELIABLE_MIN_VALUE:
        return False
    if cost_basis is None:
        return True
    if cost_basis <= 0:
        return True
    return (cost_basis / institution_value) < _UNRELIABLE_COST_RATIO


def _consolidate_holdings(
    snapshot_date: date,
    rows: list[tuple[HoldingSnapshot, Account, Security]],
    cost_basis_overrides: dict[tuple[int, int], tuple[Decimal, str]],
) -> list[ConsolidatedHoldingOut]:
    """Group per-account holdings by security_id and compute weighted cost.

    Weighted average cost per share = sum(cost_basis) / sum(quantity), where
    cost_basis is Plaid's TOTAL acquisition cost (price × shares + fees) for
    that holding. When the snapshot's cost_basis is NULL, we fall back to
    `cost_basis_overrides[(account_id, security_id)]`. Weighted avg is
    skipped only when ALL contributing accounts are missing both broker
    and override values, OR when total_quantity is 0.
    """
    grouped: dict[int, list[tuple[HoldingSnapshot, Account, Security]]] = defaultdict(list)
    for h, a, s in rows:
        grouped[s.security_id].append((h, a, s))

    out: list[ConsolidatedHoldingOut] = []
    for security_id, group in grouped.items():
        first_security = group[0][2]
        option = stored_option(first_security.option_contract_json, first_security.ticker)
        total_quantity = sum((h.quantity for h, _, _ in group), Decimal(0))
        per_account: list[HoldingByAccountOut] = []
        any_value: bool = False
        any_cost: bool = False
        any_unreliable: bool = False
        total_value = Decimal(0)
        total_cost = Decimal(0)
        currency = "USD"
        for h, a, _ in group:
            override_entry = cost_basis_overrides.get((a.account_id, security_id))
            override_amount = override_entry[0] if override_entry else None
            override_source = override_entry[1] if override_entry else None
            # Override wins when present (including over $0 / wrong broker values).
            # An ACATS-in position often gets `cost_basis=0` from the receiving
            # broker which inflates P&L; the manual / inferred override is the
            # right number.
            if override_amount is not None:
                effective_cost = override_amount
                cost_basis_source: str | None = override_source
                row_unreliable = False  # override is the truth, never unreliable
            else:
                effective_cost = h.cost_basis
                cost_basis_source = None
                row_unreliable = _is_cost_basis_unreliable(effective_cost, h.institution_value)
            if row_unreliable:
                any_unreliable = True
            per_account.append(
                HoldingByAccountOut(
                    account_id=a.account_id,
                    account_name=a.name,
                    quantity=h.quantity,
                    quantity_unit=(
                        "underlying_units"
                        if h.quantity_unit == "underlying_units"
                        else "unknown"
                        if option is not None or first_security.type in ("option", "derivative")
                        else "shares"
                    ),
                    institution_value=h.institution_value,
                    cost_basis=effective_cost,
                    cost_basis_source=cost_basis_source,
                    cost_basis_unreliable=row_unreliable,
                )
            )
            currency = h.currency
            if h.institution_value is not None:
                any_value = True
                total_value += h.institution_value
            if effective_cost is not None:
                any_cost = True
                total_cost += effective_cost
        weighted_avg = (total_cost / total_quantity) if any_cost and total_quantity > 0 else None
        unrealized = (total_value - total_cost) if any_value and any_cost else None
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
                has_unreliable_cost_basis=any_unreliable,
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

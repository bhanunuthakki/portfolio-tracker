"""The versioned `/api/v1` Portfolio Data Service surface.

Consumer-read resources only — operator mutations (link/relink/sync/corrections)
stay on their existing routes and are documented separately per the provider
PRD §7.1. Everything here is additive: no legacy endpoint changes.

Resources:

  * ``GET /api/v1/health``               — process/db/migration/provider health
  * ``GET /api/v1/accounts``             — canonical accounts + detailed Tax treatment
  * ``GET /api/v1/portfolio-snapshot``   — the bulk consumer read model
  * ``GET /api/v1/transactions``         — cursor-paginated normalized transactions
  * ``GET /api/v1/cash-flows``           — return-classified external/internal flows
  * ``GET /api/v1/position-snapshots``   — historical observed holdings
  * ``GET /api/v1/weekly-values``        — retained historical value levels by basis
  * ``GET /api/v1/securities``           — security master + Classification
  * ``GET /api/v1/open-tax-lots``        — imported open lots, reconciled to holdings
  * ``GET /api/v1/data-quality``         — machine-readable data-quality findings
  * ``GET /api/v1/valuation-observations/{key}`` — sanitized valuation provenance
  * ``GET /api/v1/analytics/positioning``— Positioning cuts + equity fraction
  * ``GET /api/v1/analytics/performance``— money-weighted Modified Dietz vs benchmarks
  * ``GET /api/v1/analytics/position-performance`` — fail-closed position comparison
  * ``GET /api/v1/analytics/risk``       — beta/volatility + drawdown together
  * ``GET /api/v1/analytics/beta``       — the regression half alone
  * ``GET /api/v1/analytics/drawdown``   — the loss-shaped half alone
  * ``GET /api/v1/analytics/exit-quality`` — sell-side quality facts

(`GET /api/v1/portfolio/positions` predates this module and lives in
`routes/positions_v1.py`; it is part of the same contract. `/api/v1/sync-runs`
is deferred until the run-log schema migration ships — see v1-overview.md.)
"""

from __future__ import annotations

from datetime import UTC, date, datetime
from decimal import Decimal
from typing import Annotated, Literal, cast

from fastapi import APIRouter, Depends, HTTPException, Path, Query, status
from pydantic import BaseModel
from sqlalchemy import func, select, text
from sqlalchemy.orm import Session

from portfolio_tracker.config import get_settings
from portfolio_tracker.db import get_session
from portfolio_tracker.models import AccountValuationObservation, HoldingSnapshot, Item
from portfolio_tracker.schemas import AccountValuationProvenanceOut, DataQualityReportOut
from portfolio_tracker.services import data_quality as data_quality_service
from portfolio_tracker.services import performance as performance_service
from portfolio_tracker.services.account_valuations import (
    stored_account_valuation_observation_payload,
)
from portfolio_tracker.services.active_items import active_account_ids
from portfolio_tracker.services.after_tax import compute_after_tax
from portfolio_tracker.services.benchmark_estimate import (
    DEFAULT_BENCHMARKS,
    DEFAULT_LOOKBACK_DAYS,
    DEFAULT_MODEL_ERROR_PER_180_DAYS,
    build_benchmark_estimate,
)
from portfolio_tracker.services.beta import compute_beta
from portfolio_tracker.services.brinson import compute_brinson
from portfolio_tracker.services.drawdown import compute_drawdown
from portfolio_tracker.services.exit_quality import compute_exit_quality
from portfolio_tracker.services.policy_write import read_policy
from portfolio_tracker.services.position_alpha import compute_position_alpha
from portfolio_tracker.services.v1_accounts import (
    AccountsV1Result,
    accounts_envelope,
    build_accounts_result,
)
from portfolio_tracker.services.v1_analytics import (
    AfterTaxV1Result,
    AttributionV1Result,
    BenchmarkEstimateV1Result,
    BenchmarkPolicyV1Result,
    BetaV1Result,
    DrawdownV1Result,
    ExitQualityV1Result,
    PerformanceV1Result,
    PositionPerformanceV1Result,
    RiskV1Result,
    after_tax_meta,
    attribution_meta,
    benchmark_estimate_meta,
    benchmark_policy_meta,
    exit_quality_meta,
    performance_meta,
    position_performance_meta,
    risk_meta,
)
from portfolio_tracker.services.v1_common import (
    V1_SCHEMA_VERSION,
    V1Meta,
    is_stale,
    trailing_window,
)
from portfolio_tracker.services.v1_history import (
    DEFAULT_PAGE_SIZE,
    MAX_PAGE_SIZE,
    CashFlowsV1Result,
    PositionSnapshotsV1Result,
    SecuritiesV1Result,
    TransactionsV1Result,
    build_cash_flows_page,
    build_position_snapshots_page,
    build_securities_result,
    build_transactions_page,
)
from portfolio_tracker.services.v1_open_tax_lots import (
    OpenTaxLotsV1Result,
    build_open_tax_lots_result,
)
from portfolio_tracker.services.v1_snapshot import (
    PortfolioSnapshotV1,
    PositioningV1Result,
    build_portfolio_snapshot,
    build_positioning_v1,
)
from portfolio_tracker.services.weekly_values import WeeklyValueHistory, build_weekly_value_history

router = APIRouter(prefix="/api/v1", tags=["v1"])


class ProviderHealthV1(BaseModel):
    """Per-provider link health — counts and times only, never balances."""

    name: str
    configured: bool
    items_linked: int
    items_active: int
    last_successful_sync_at: datetime | None


class HealthV1(BaseModel):
    """``GET /api/v1/health`` — service, database, migration, provider, and
    contract health. Contains no holdings, balances, or account details."""

    status: str  # "ok" | "degraded"
    schema_version: str
    generated_at: datetime
    database_ok: bool
    # Current alembic revision; None when the version table is absent (e.g. a
    # schema created outside alembic) — reported, not guessed.
    migration_version: str | None
    providers: list[ProviderHealthV1]
    active_account_count: int
    latest_snapshot_date: date | None
    is_stale: bool
    links: dict[str, str]


@router.get("/health", response_model=HealthV1)
def health(session: Annotated[Session, Depends(get_session)]) -> HealthV1:
    settings = get_settings()
    database_ok = True
    migration_version: str | None = None
    try:
        migration_version = session.execute(
            text("SELECT version_num FROM alembic_version")
        ).scalar_one_or_none()
    except Exception:
        migration_version = None
    try:
        session.execute(select(1))
    except Exception:
        database_ok = False

    items = session.execute(select(Item)).scalars().all()
    providers: list[ProviderHealthV1] = []
    for name, configured in (
        ("plaid", bool(settings.plaid_client_id)),
        ("snaptrade", settings.snaptrade_client_id is not None),
    ):
        source_items = [i for i in items if i.source == name]
        syncs = [i.last_refreshed_at for i in source_items if i.last_refreshed_at is not None]
        providers.append(
            ProviderHealthV1(
                name=name,
                configured=configured,
                items_linked=len(source_items),
                items_active=sum(1 for i in source_items if i.is_data_active),
                last_successful_sync_at=max(syncs) if syncs else None,
            )
        )

    accts = active_account_ids(session)
    latest_snapshot: date | None = None
    if accts:
        latest_snapshot = session.execute(
            select(func.max(HoldingSnapshot.snapshot_date)).where(
                HoldingSnapshot.account_id.in_(accts)
            )
        ).scalar_one_or_none()
    stale = is_stale(latest_snapshot)
    return HealthV1(
        status="ok" if database_ok and not stale else "degraded",
        schema_version=V1_SCHEMA_VERSION,
        generated_at=datetime.now(UTC),
        database_ok=database_ok,
        migration_version=migration_version,
        providers=providers,
        active_account_count=len(accts),
        latest_snapshot_date=latest_snapshot,
        is_stale=stale,
        links={
            "accounts": "/api/v1/accounts",
            "portfolio_snapshot": "/api/v1/portfolio-snapshot",
            "positions": "/api/v1/portfolio/positions",
            "positioning": "/api/v1/analytics/positioning",
            "openapi": "/openapi.json",
        },
    )


@router.get("/accounts", response_model=AccountsV1Result)
def accounts(session: Annotated[Session, Depends(get_session)]) -> AccountsV1Result:
    """Normalized accounts: canonical identity, inclusion state, detailed Tax
    treatment with evidence, per-account value + observation date, freshness."""
    return build_accounts_result(session)


@router.get("/portfolio-snapshot", response_model=PortfolioSnapshotV1)
def portfolio_snapshot(session: Annotated[Session, Depends(get_session)]) -> PortfolioSnapshotV1:
    """The bulk consumer read model — accounts, positions, five-way tax-bucket
    totals, and the versioned equity fraction in one consistent read."""
    return build_portfolio_snapshot(session)


@router.get("/analytics/positioning", response_model=PositioningV1Result)
def analytics_positioning(
    session: Annotated[Session, Depends(get_session)],
    start_date: date | None = Query(default=None),
    end_date: date | None = Query(default=None),
) -> PositioningV1Result:
    start_date, end_date = trailing_window(start_date, end_date)
    return build_positioning_v1(session, start_date, end_date)


@router.get("/transactions", response_model=TransactionsV1Result)
def transactions_v1(
    session: Annotated[Session, Depends(get_session)],
    start_date: date | None = Query(default=None),
    end_date: date | None = Query(default=None),
    limit: int = Query(default=DEFAULT_PAGE_SIZE, ge=1, le=MAX_PAGE_SIZE),
    cursor: str | None = Query(default=None),
) -> TransactionsV1Result:
    """Cursor-paginated normalized transactions with override + effective
    cashflow classification. Follow `next_cursor` until null — no hidden cap.
    Default window: trailing 730 days (provider retention)."""
    return build_transactions_page(
        session, start_date=start_date, end_date=end_date, limit=limit, cursor=cursor
    )


@router.get("/cash-flows", response_model=CashFlowsV1Result)
def cash_flows_v1(
    session: Annotated[Session, Depends(get_session)],
    start_date: date | None = Query(default=None),
    end_date: date | None = Query(default=None),
    include_internal: bool = Query(
        default=False,
        description="Include internal (zeroed) cashflow events alongside external ones.",
    ),
    limit: int = Query(default=DEFAULT_PAGE_SIZE, ge=1, le=MAX_PAGE_SIZE),
    cursor: str | None = Query(default=None),
) -> CashFlowsV1Result:
    """Canonical whole-portfolio cash-flow ledger for ``(start, end]``.

    Rows include owner overrides, deterministic name/subtype classification,
    and dollar-valued unmatched share transfers. ``net_external_cashflow_in``
    is the total for the full requested window, independent of pagination.
    """
    return build_cash_flows_page(
        session,
        start_date=start_date,
        end_date=end_date,
        include_internal=include_internal,
        limit=limit,
        cursor=cursor,
    )


@router.get("/position-snapshots", response_model=PositionSnapshotsV1Result)
def position_snapshots_v1(
    session: Annotated[Session, Depends(get_session)],
    start_date: date | None = Query(default=None),
    end_date: date | None = Query(default=None),
    limit: int = Query(default=DEFAULT_PAGE_SIZE, ge=1, le=MAX_PAGE_SIZE),
    cursor: str | None = Query(default=None),
) -> PositionSnapshotsV1Result:
    """Historical observed holdings rows with explicit date bounds and origin
    markers (broker vs manual gap-fill). Default window: trailing 90 days."""
    return build_position_snapshots_page(
        session, start_date=start_date, end_date=end_date, limit=limit, cursor=cursor
    )


@router.get("/securities", response_model=SecuritiesV1Result)
def securities_v1(session: Annotated[Session, Depends(get_session)]) -> SecuritiesV1Result:
    """The security master: identifiers, cash-equivalent status, asset type,
    and sector/region Classification with source."""
    return build_securities_result(session)


@router.get("/open-tax-lots", response_model=OpenTaxLotsV1Result)
def open_tax_lots_v1(
    session: Annotated[Session, Depends(get_session)],
    account_id: int | None = Query(default=None),
    ticker: str | None = Query(default=None, min_length=1, max_length=64),
) -> OpenTaxLotsV1Result:
    """Open tax lots imported from broker exports, and whether each position's
    lots still add up to the quantity held. A held position without lots is
    counted, not listed."""
    return build_open_tax_lots_result(session, account_id=account_id, ticker=ticker)


class DataQualityV1Result(BaseModel):
    """``GET /api/v1/data-quality`` — the existing machine-readable findings
    report under the shared envelope."""

    meta: V1Meta
    report: DataQualityReportOut


def build_data_quality_v1(
    session: Session, *, today: date | None = None, generated_at: datetime | None = None
) -> DataQualityV1Result:
    """``today`` / ``generated_at`` pin the clock for fixture generation."""
    accounts = build_accounts_result(session, today=today, generated_at=generated_at)
    report = data_quality_service.build_report(session, today=today)
    if generated_at is not None:
        report = report.model_copy(update={"generated_at": generated_at})
    meta = accounts_envelope(
        accounts,
        as_of=accounts.meta.as_of,
        links={"health": "/api/v1/health", "accounts": "/api/v1/accounts"},
        methodology="data_quality.findings",
        today=today,
        generated_at=generated_at,
    )
    return DataQualityV1Result(meta=meta, report=report)


@router.get("/data-quality", response_model=DataQualityV1Result)
def data_quality_v1(session: Annotated[Session, Depends(get_session)]) -> DataQualityV1Result:
    return build_data_quality_v1(session)


@router.get(
    "/valuation-observations/{observation_key}",
    response_model=AccountValuationProvenanceOut,
)
def valuation_observation_provenance(
    session: Annotated[Session, Depends(get_session)],
    observation_key: Annotated[
        str,
        Path(min_length=64, max_length=64, pattern=r"^[0-9a-f]{64}$"),
    ],
) -> AccountValuationProvenanceOut:
    """Resolve a receipt key to sanitized broker/statement source metadata."""
    observation = session.scalar(
        select(AccountValuationObservation).where(
            AccountValuationObservation.observation_key == observation_key
        )
    )
    if observation is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "valuation observation not found")
    try:
        stored_account_valuation_observation_payload(observation)
    except (TypeError, ValueError) as exc:
        raise HTTPException(
            status.HTTP_409_CONFLICT,
            "valuation observation failed integrity validation",
        ) from exc
    return AccountValuationProvenanceOut(
        observation_key=observation.observation_key,
        account_id=observation.account_id,
        as_of_date=observation.as_of_date,
        as_of_at=observation.as_of_at,
        currency=observation.currency,
        source_kind=cast(
            Literal["provider_api", "brokerage_statement", "provider_export"],
            observation.source_kind,
        ),
        source_provider=observation.source_provider,
        has_source_record_id=observation.source_record_id is not None,
        source_payload_sha256=observation.source_payload_sha256,
        fetched_at=observation.fetched_at,
        is_complete=observation.is_complete,
        is_empty=observation.is_empty,
    )


@router.get("/weekly-values", response_model=WeeklyValueHistory)
def weekly_values(
    session: Annotated[Session, Depends(get_session)],
    start_date: date = Query(default=date.min),
    end_date: date | None = Query(default=None),
) -> WeeklyValueHistory:
    """Latest retained value in each ISO week, separately by valuation basis."""
    resolved_end = end_date or date.today()
    if start_date > resolved_end:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_ENTITY, "start_date is after end_date")
    return build_weekly_value_history(session, start_date, resolved_end)


@router.get("/analytics/benchmark-estimate", response_model=BenchmarkEstimateV1Result)
def analytics_benchmark_estimate(
    session: Annotated[Session, Depends(get_session)],
    end_date: date | None = Query(default=None),
    lookback_days: Annotated[list[int] | None, Query()] = None,
    benchmarks: Annotated[list[str] | None, Query()] = None,
    model_error_per_180_days: float = Query(
        default=float(DEFAULT_MODEL_ERROR_PER_180_DAYS), ge=0, le=0.5
    ),
) -> BenchmarkEstimateV1Result:
    """Lookback returns vs any stored benchmark: the Canonical portfolio return
    status plus a separately labeled Benchmark comparison estimate with a band."""
    days = lookback_days or list(DEFAULT_LOOKBACK_DAYS)
    if len(days) > 12:
        raise HTTPException(
            status.HTTP_422_UNPROCESSABLE_CONTENT, "at most 12 lookback_days windows allowed"
        )
    if any(day <= 0 or day > 3660 for day in days):
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, "lookback_days must be 1..3660")
    requested_benchmarks = benchmarks or list(DEFAULT_BENCHMARKS)
    if len(requested_benchmarks) > 20:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, "at most 20 benchmarks allowed")
    result = build_benchmark_estimate(
        session,
        end_date=end_date,
        lookback_days=days,
        benchmarks=requested_benchmarks,
        model_error_per_180_days=Decimal(str(model_error_per_180_days)),
    )
    return BenchmarkEstimateV1Result(
        meta=benchmark_estimate_meta(session, as_of=result.as_of), result=result
    )


@router.get("/analytics/after-tax", response_model=AfterTaxV1Result)
def analytics_after_tax(
    session: Annotated[Session, Depends(get_session)],
    tax_year: int | None = Query(default=None, ge=1990, le=2100),
    st_rate: float = Query(default=0.37, ge=0, le=1),
    lt_rate: float = Query(default=0.20, ge=0, le=1),
) -> AfterTaxV1Result:
    """After-tax realized gain from imported 1099-B lots at flat owner-supplied
    short-term and long-term rates. The 1099-B stays authoritative for filing."""
    result = compute_after_tax(session, tax_year, Decimal(str(st_rate)), Decimal(str(lt_rate)))
    return AfterTaxV1Result(meta=after_tax_meta(session), after_tax=result)


@router.get("/analytics/attribution", response_model=AttributionV1Result)
def analytics_attribution(
    session: Annotated[Session, Depends(get_session)],
    start_date: date | None = Query(default=None),
    end_date: date | None = Query(default=None),
) -> AttributionV1Result:
    """Brinson-Fachler sector attribution vs SPY (allocation, selection,
    interaction). Approximations are listed in `attribution.notes`. Defaults to a
    trailing 365-day window."""
    resolved_start, resolved_end = trailing_window(start_date, end_date)
    if resolved_start >= resolved_end:
        raise HTTPException(
            status.HTTP_422_UNPROCESSABLE_CONTENT, "start_date must be before end_date"
        )
    result = compute_brinson(session, resolved_start, resolved_end)
    return AttributionV1Result(
        meta=attribution_meta(session, attribution=result), attribution=result
    )


@router.get("/settings/benchmark-policy", response_model=BenchmarkPolicyV1Result)
def settings_benchmark_policy(
    session: Annotated[Session, Depends(get_session)],
) -> BenchmarkPolicyV1Result:
    """Read-only benchmark policy weights used by the policy counterfactual.
    Replacement stays on the operator route `PUT /api/policy`."""
    return BenchmarkPolicyV1Result(meta=benchmark_policy_meta(session), policy=read_policy(session))


@router.get("/analytics/performance", response_model=PerformanceV1Result)
def analytics_performance(
    session: Annotated[Session, Depends(get_session)],
    start_date: date | None = Query(default=None),
    end_date: date | None = Query(default=None),
    include_backfill: bool = Query(default=False),
    reserve_amount: float = Query(default=0.0, ge=0),
    exclude_index_etfs: bool = Query(default=False),
) -> PerformanceV1Result:
    """Money-weighted Modified Dietz + benchmark counterfactuals (same
    calculation as the legacy `/api/portfolio/performance`, now enveloped and
    versioned)."""
    start_date, end_date = performance_service.resolve_performance_window(
        session,
        start_date,
        end_date,
        include_backfill=include_backfill,
    )
    series = performance_service.compute_performance_series(
        session, start_date, end_date, Decimal(str(reserve_amount)), exclude_index_etfs
    )
    return PerformanceV1Result(meta=performance_meta(session, series=series), series=series)


@router.get("/analytics/position-performance", response_model=PositionPerformanceV1Result)
def analytics_position_performance(
    session: Annotated[Session, Depends(get_session)],
    start_date: date | None = Query(default=None),
    end_date: date | None = Query(default=None),
    exclude_broad_index: bool = Query(default=False),
) -> PositionPerformanceV1Result:
    """Split-normalized price/trade alpha; unavailable on unresolved share movement."""
    start_date, end_date = trailing_window(start_date, end_date)
    result = compute_position_alpha(
        session, start_date, end_date, exclude_broad_index=exclude_broad_index
    )
    return PositionPerformanceV1Result(
        meta=position_performance_meta(session, result=result), result=result
    )


@router.get("/analytics/risk", response_model=RiskV1Result)
def analytics_risk(
    session: Annotated[Session, Depends(get_session)],
    start_date: date | None = Query(default=None),
    end_date: date | None = Query(default=None),
    benchmark: str = Query(default="SPY"),
    risk_free_annual: float | None = Query(default=None),
    exclude_index_etfs: bool = Query(default=False),
    reserve_amount: float = Query(default=0.0, ge=0),
) -> RiskV1Result:
    """Beta/alpha/R², Sharpe/Sortino, tracking error, volatility, plus max
    drawdown and recovery — one risk read for consumers."""
    start_date, end_date = performance_service.resolve_performance_window(
        session,
        start_date,
        end_date,
        include_backfill=False,
    )
    beta = compute_beta(
        session,
        start_date,
        end_date,
        benchmark,
        risk_free_annual,
        exclude_index_etfs,
        Decimal(str(reserve_amount)),
    )
    drawdown = compute_drawdown(
        session, start_date, end_date, Decimal(str(reserve_amount)), exclude_index_etfs
    )
    return RiskV1Result(
        meta=risk_meta(session, beta=beta, drawdown=drawdown), beta=beta, drawdown=drawdown
    )


@router.get("/analytics/beta", response_model=BetaV1Result)
def analytics_beta(
    session: Annotated[Session, Depends(get_session)],
    start_date: date | None = Query(default=None),
    end_date: date | None = Query(default=None),
    benchmark: str = Query(default="SPY"),
    risk_free_annual: float | None = Query(default=None),
    exclude_index_etfs: bool = Query(default=False),
    reserve_amount: float = Query(default=0.0, ge=0),
) -> BetaV1Result:
    """Beta/alpha/R², Sharpe/Sortino, tracking error, volatility only.

    The regression half of `/analytics/risk`, split out so a consumer that
    only needs volatility does not also pay for the drawdown walk (and vice
    versa — see `/analytics/drawdown`). `/analytics/risk` still returns both
    together for consumers that want one call.
    """
    start_date, end_date = performance_service.resolve_performance_window(
        session,
        start_date,
        end_date,
        include_backfill=False,
    )
    beta = compute_beta(
        session,
        start_date,
        end_date,
        benchmark,
        risk_free_annual,
        exclude_index_etfs,
        Decimal(str(reserve_amount)),
    )
    return BetaV1Result(meta=risk_meta(session, beta=beta), beta=beta)


@router.get("/analytics/drawdown", response_model=DrawdownV1Result)
def analytics_drawdown(
    session: Annotated[Session, Depends(get_session)],
    start_date: date | None = Query(default=None),
    end_date: date | None = Query(default=None),
    exclude_index_etfs: bool = Query(default=False),
    reserve_amount: float = Query(default=0.0, ge=0),
) -> DrawdownV1Result:
    """Max drawdown, underwater curve, time-to-recovery, and Calmar only.

    The cheap half of `/analytics/risk`: this walk does not run the beta
    regression, so a consumer needing only loss-shaped risk gets it without
    the regression's cost.
    """
    start_date, end_date = performance_service.resolve_performance_window(
        session,
        start_date,
        end_date,
        include_backfill=False,
    )
    drawdown = compute_drawdown(
        session, start_date, end_date, Decimal(str(reserve_amount)), exclude_index_etfs
    )
    return DrawdownV1Result(meta=risk_meta(session, drawdown=drawdown), drawdown=drawdown)


@router.get("/analytics/exit-quality", response_model=ExitQualityV1Result)
def analytics_exit_quality(
    session: Annotated[Session, Depends(get_session)],
    start_date: date | None = Query(default=None),
    end_date: date | None = Query(default=None),
) -> ExitQualityV1Result:
    """Sell-side quality facts: regret vs holding and exit alpha vs SPY."""
    start_date, end_date = trailing_window(start_date, end_date)
    result = compute_exit_quality(session, start_date, end_date)
    return ExitQualityV1Result(meta=exit_quality_meta(session), result=result)

"""The versioned `/api/v1` Portfolio Data Service surface.

Consumer-read resources only — operator mutations (link/relink/sync/corrections)
stay on their existing routes and are documented separately per the provider
PRD §7.1. Everything here is additive: no legacy endpoint changes.

Resources:

  * ``GET /api/v1/health``               — process/db/migration/provider health
  * ``GET /api/v1/revision``             — lightweight portfolio revision token & publication state
  * ``GET /api/v1/bundle``               — multi-resource read pinned to one portfolio revision
  * ``GET /api/v1/sync-runs``            — recent daily refresh and provider sync run logs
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
`routes/positions_v1.py`; it is part of the same contract.)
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
from portfolio_tracker.services import schema_migration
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
from portfolio_tracker.services.revision import get_portfolio_revision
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
from portfolio_tracker.services.v1_revision_bundle import (
    SUPPORTED_BUNDLE_RESOURCES,
    BundleV1Result,
    RevisionV1Result,
    SyncRunsV1Result,
    build_revision_v1,
    build_sync_runs_v1,
    normalize_bundle_includes,
)
from portfolio_tracker.services.v1_snapshot import (
    PortfolioSnapshotV1,
    PositioningV1Result,
    build_portfolio_snapshot,
    build_positioning_v1,
    build_positions,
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
    expected_migration_version: str | None = None
    migration_is_current: bool | None = None
    providers: list[ProviderHealthV1]
    active_account_count: int
    latest_snapshot_date: date | None
    oldest_active_snapshot_date: date | None = None
    is_partial: bool = False
    lagging_account_count: int = 0
    is_stale: bool
    portfolio_revision: str | None = None
    links: dict[str, str]


@router.get("/health", response_model=HealthV1)
def health(session: Annotated[Session, Depends(get_session)]) -> HealthV1:
    settings = get_settings()
    expected_migration: str | None = None
    try:
        expected_migration = schema_migration.head_revision()
    except Exception:
        expected_migration = None

    database_ok = True
    try:
        session.execute(select(1))
    except Exception:
        database_ok = False

    migration_version: str | None = None
    items: list[Item] = []
    accts: frozenset[int] = frozenset()
    latest_snapshot: date | None = None
    oldest_snapshot: date | None = None
    lagging_count = 0
    is_partial_book = False
    portfolio_rev: str | None = None

    if database_ok:
        try:
            migration_version = session.execute(
                text("SELECT version_num FROM alembic_version")
            ).scalar_one_or_none()
        except Exception:
            migration_version = None
        try:
            items = list(session.execute(select(Item)).scalars().all())
            accts = active_account_ids(session)
            if accts:
                per_acct: dict[int, date] = {
                    int(aid): snap_d
                    for aid, snap_d in session.execute(
                        select(
                            HoldingSnapshot.account_id,
                            func.max(HoldingSnapshot.snapshot_date),
                        )
                        .where(HoldingSnapshot.account_id.in_(accts))
                        .group_by(HoldingSnapshot.account_id)
                    ).all()
                    if snap_d is not None
                }
                if per_acct:
                    latest_snapshot = max(per_acct.values())
                    oldest_snapshot = (
                        min(per_acct.values()) if len(per_acct) == len(accts) else None
                    )
                    lagging_count = sum(
                        1 for aid in accts if aid not in per_acct or per_acct[aid] < latest_snapshot
                    )
                    is_partial_book = lagging_count > 0
                else:
                    lagging_count = len(accts)
                    is_partial_book = True
            portfolio_rev = get_portfolio_revision(session).short_revision
        except Exception:
            database_ok = False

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

    stale = is_stale(latest_snapshot)
    migration_is_current = (
        (migration_version == expected_migration)
        if migration_version is not None and expected_migration is not None
        else None
    )
    return HealthV1(
        status="ok" if database_ok and not stale else "degraded",
        schema_version=V1_SCHEMA_VERSION,
        generated_at=datetime.now(UTC),
        database_ok=database_ok,
        migration_version=migration_version,
        expected_migration_version=expected_migration,
        migration_is_current=migration_is_current,
        providers=providers,
        active_account_count=len(accts),
        latest_snapshot_date=latest_snapshot,
        oldest_active_snapshot_date=oldest_snapshot,
        is_partial=is_partial_book,
        lagging_account_count=lagging_count,
        is_stale=stale,
        portfolio_revision=portfolio_rev,
        links={
            "accounts": "/api/v1/accounts",
            "portfolio_snapshot": "/api/v1/portfolio-snapshot",
            "positions": "/api/v1/portfolio/positions",
            "positioning": "/api/v1/analytics/positioning",
            "revision": "/api/v1/revision",
            "bundle": "/api/v1/bundle",
            "sync_runs": "/api/v1/sync-runs",
            "openapi": "/openapi.json",
        },
    )


@router.get("/revision", response_model=RevisionV1Result)
def revision_v1(session: Annotated[Session, Depends(get_session)]) -> RevisionV1Result:
    """Lightweight pollable watermark and completeness signal for downstream apps."""
    return build_revision_v1(session)


@router.get("/sync-runs", response_model=SyncRunsV1Result)
def sync_runs_v1(
    session: Annotated[Session, Depends(get_session)],
    limit: int = Query(default=50, ge=1, le=200),
) -> SyncRunsV1Result:
    """Value-free sync, refresh, and governed operation run history."""
    return build_sync_runs_v1(session, limit=limit)


@router.get("/bundle", response_model=BundleV1Result)
def bundle_v1(
    session: Annotated[Session, Depends(get_session)],
    include: Annotated[list[str] | None, Query()] = None,
) -> BundleV1Result:
    """Revision-coherent multi-resource read inside one shared DB snapshot."""
    requested = normalize_bundle_includes(include)
    unknown = [name for name in requested if name not in SUPPORTED_BUNDLE_RESOURCES]
    if unknown:
        raise HTTPException(
            status.HTTP_400_BAD_REQUEST,
            {
                "code": "INVALID_BUNDLE_INCLUDE",
                "message": f"Unsupported bundle resource(s): {', '.join(sorted(unknown))}",
                "recovery": ("Choose from: " + ", ".join(sorted(SUPPORTED_BUNDLE_RESOURCES))),
            },
        )
    rev = get_portfolio_revision(session)
    accounts_result = build_accounts_result(session)
    resources: dict[str, object] = {}
    for name in requested:
        if name == "revision":
            resources[name] = build_revision_v1(session).model_dump(mode="json")
        elif name == "accounts":
            resources[name] = accounts_result.model_dump(mode="json")
        elif name == "portfolio-snapshot":
            resources[name] = build_portfolio_snapshot(session).model_dump(mode="json")
        elif name == "positions":
            resources[name] = build_positions(session).model_dump(mode="json")
        elif name == "securities":
            resources[name] = build_securities_result(session).model_dump(mode="json")
        elif name == "data-quality":
            resources[name] = build_data_quality_v1(session).model_dump(mode="json")
        elif name == "positioning":
            s_start, s_end = trailing_window(None, None)
            resources[name] = build_positioning_v1(session, s_start, s_end).model_dump(mode="json")
        elif name == "performance":
            p_start, p_end = performance_service.resolve_performance_window(
                session, None, None, include_backfill=False
            )
            series = performance_service.compute_performance_series(
                session, p_start, p_end, Decimal(0), False
            )
            resources[name] = PerformanceV1Result(
                meta=performance_meta(session, series=series), series=series
            ).model_dump(mode="json")
        elif name == "benchmark-estimate":
            est = build_benchmark_estimate(
                session,
                end_date=None,
                lookback_days=list(DEFAULT_LOOKBACK_DAYS),
                benchmarks=list(DEFAULT_BENCHMARKS),
                model_error_per_180_days=DEFAULT_MODEL_ERROR_PER_180_DAYS,
            )
            resources[name] = BenchmarkEstimateV1Result(
                meta=benchmark_estimate_meta(session, as_of=est.as_of), result=est
            ).model_dump(mode="json")
        elif name == "sync-runs":
            resources[name] = build_sync_runs_v1(session).model_dump(mode="json")
        elif name == "open-tax-lots":
            resources[name] = build_open_tax_lots_result(session).model_dump(mode="json")
        elif name == "position-performance":
            pp_start, pp_end = trailing_window(None, None)
            pp_res = compute_position_alpha(session, pp_start, pp_end)
            resources[name] = PositionPerformanceV1Result(
                meta=position_performance_meta(session, result=pp_res), result=pp_res
            ).model_dump(mode="json")
        elif name == "risk":
            r_start, r_end = performance_service.resolve_performance_window(
                session, None, None, include_backfill=False
            )
            r_beta = compute_beta(session, r_start, r_end, "SPY", None, False, Decimal(0))
            r_dd = compute_drawdown(session, r_start, r_end, Decimal(0), False)
            resources[name] = RiskV1Result(
                meta=risk_meta(session, beta=r_beta, drawdown=r_dd),
                beta=r_beta,
                drawdown=r_dd,
            ).model_dump(mode="json")

    meta = accounts_envelope(
        accounts_result,
        as_of=accounts_result.meta.as_of,
        methodology="bundle.revision_coherent",
        methodology_version="1",
        links={
            "revision": "/api/v1/revision",
            "portfolio_snapshot": "/api/v1/portfolio-snapshot",
            "data_quality": "/api/v1/data-quality",
        },
    )
    return BundleV1Result(
        meta=meta,
        revision=rev.short_revision,
        input_fingerprint_sha256=rev.input_fingerprint_sha256,
        included=requested,
        resources=resources,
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
    detail: str = Query(default="full", pattern="^(full|summary)$"),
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
    if detail == "summary" and len(series.points) > 2:
        series = series.model_copy(update={"points": [series.points[0], series.points[-1]]})
    return PerformanceV1Result(meta=performance_meta(session, series=series), series=series)


@router.get("/analytics/position-performance", response_model=PositionPerformanceV1Result)
def analytics_position_performance(
    session: Annotated[Session, Depends(get_session)],
    start_date: date | None = Query(default=None),
    end_date: date | None = Query(default=None),
    exclude_broad_index: bool = Query(default=False),
    detail: str = Query(default="full", pattern="^(full|summary)$"),
) -> PositionPerformanceV1Result:
    """Split-normalized price/trade alpha; unavailable on unresolved share movement."""
    start_date, end_date = trailing_window(start_date, end_date)
    result = compute_position_alpha(
        session, start_date, end_date, exclude_broad_index=exclude_broad_index
    )
    if detail == "summary" and len(result.series) > 2:
        result = result.model_copy(update={"series": [result.series[0], result.series[-1]]})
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

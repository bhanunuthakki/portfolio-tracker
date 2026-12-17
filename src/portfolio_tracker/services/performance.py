"""Portfolio performance vs. benchmarks (money-weighted Modified Dietz).

Reads daily account values, provenance, and the `< 0.1%` of assets dollar error
budget directly from ``services.account_ledger``. Computes cumulative Modified
Dietz returns for the actual portfolio and for money-flow-matched SPY / QQQ /
policy counterfactual books on the exact same external-flow set and denominator.
"""

from __future__ import annotations

from collections import defaultdict
from collections.abc import Iterable
from dataclasses import dataclass
from datetime import date, timedelta
from decimal import Decimal
from hashlib import sha256
from typing import Literal

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from portfolio_tracker.models import (
    Benchmark,
    InvestmentTransaction,
    InvestmentTransactionType,
    Security,
)
from portfolio_tracker.schemas import (
    PerformanceBenchmarkEquation,
    PerformanceBenchmarkPriceInput,
    PerformanceDatedCashflow,
    PerformanceEquationReceipt,
    PerformanceOperativeCashflow,
    PerformancePoint,
    PerformanceSeries,
)
from portfolio_tracker.services import external_flow_ledger
from portfolio_tracker.services.account_ledger import (
    BROAD_INDEX_ETF_TICKERS as _BROAD_INDEX_ETF_TICKERS,
)
from portfolio_tracker.services.account_ledger import (
    LEDGER_ERROR_BUDGET_EXCEEDED,
    BoundaryProvenance,
    assess_portfolio_window,
    earliest_ledger_market_day,
    latest_ledger_market_day,
    ledger_account_ids,
    transaction_quantity_delta,
)
from portfolio_tracker.services.active_items import valued_account_ids
from portfolio_tracker.services.cashflow_source_coverage import (
    assess_cashflow_source_coverage,
    source_coverage_out,
)
from portfolio_tracker.services.market_day import (
    benchmark_source_date,
    snapshot_market_days,
)
from portfolio_tracker.services.market_day import (
    is_us_market_session as _is_us_market_session,
)
from portfolio_tracker.services.policy import load_policy_weights

_ZERO = Decimal(0)
_ABNORMAL_DAILY_RETURN: Decimal = Decimal("0.30")
_NO_PORTFOLIO_VALUES = "no_portfolio_values"
_EXTERNAL_SHARE_MOVEMENT_MISSING_SECURITY = "external_share_movement_missing_security"
_EXTERNAL_SHARE_MOVEMENT_MISSING_TICKER = "external_share_movement_missing_ticker"
_EXTERNAL_SHARE_MOVEMENT_PRICE_UNAVAILABLE = "external_share_movement_price_unavailable"
_NONPOSITIVE_DIETZ_DENOMINATOR = "nonpositive_dietz_denominator"
_PERFORMANCE_WINDOW_TOO_SHORT = "performance_window_too_short"
_SPY_BENCHMARK_PRICE_UNAVAILABLE = "spy_benchmark_price_unavailable"
_QQQ_BENCHMARK_PRICE_UNAVAILABLE = "qqq_benchmark_price_unavailable"
_POLICY_BENCHMARK_PRICE_UNAVAILABLE = "policy_benchmark_price_unavailable"
_PROVIDER_VALUATION_AS_OF_UNASSERTED = "provider_valuation_as_of_unasserted"
_ACCOUNT_HISTORY_REBUILT = "account_history_rebuilt"
_BROKER_ARCHIVE_COVERAGE_NOT_COMPLETE = "broker_archive_coverage_not_complete"
_PROVIDER_CLASSIFICATION_RULE_RESOLVED = "provider_classification_rule_resolved"
_BENCHMARK_QUERY_LOOKBACK_DAYS = 7
_OBSERVED_PROVENANCES = frozenset({"observed_complete_snapshot", "observed_account_valuation"})

performance_account_ids = ledger_account_ids
superseded_share_transfer_ids = external_flow_ledger.superseded_share_transfer_ids
__all__ = [
    "compute_performance_series",
    "modified_dietz_denominator_at",
    "modified_dietz_denominators_are_positive",
    "modified_dietz_series",
    "performance_account_ids",
    "resolve_performance_window",
    "superseded_share_transfer_ids",
    "transaction_quantity_delta",
]


@dataclass(frozen=True)
class _CashflowAssessment:
    cashflows: dict[date, Decimal]
    calculation_reason_codes: tuple[str, ...]
    external_flow_ledger_id: str | None = None
    account_ids: tuple[int, ...] = ()
    entries: tuple[external_flow_ledger.ExternalFlowEntry, ...] = ()
    rule_resolutions: tuple[external_flow_ledger.RuleResolution, ...] = ()


def resolve_performance_window(
    session: Session, start_date: date | None, end_date: date | None, *, include_backfill: bool
) -> tuple[date, date]:
    """Resolve omitted performance boundaries without changing explicit ones."""
    resolved_end = end_date or latest_ledger_market_day(session) or date.today()
    if start_date is not None:
        return start_date, resolved_end
    account_ids = ledger_account_ids(session, date.min, resolved_end)
    if not account_ids:
        return resolved_end - timedelta(days=365), resolved_end
    snap_days = sorted(
        set(snapshot_market_days(session, account_ids, date.min, resolved_end).values())
    )
    if include_backfill:
        earliest_tx = session.scalar(
            select(func.min(InvestmentTransaction.date)).where(
                InvestmentTransaction.account_id.in_(account_ids),
                InvestmentTransaction.date <= resolved_end,
            )
        )
        cands = [d for d in (snap_days[0] if snap_days else None, earliest_tx) if d is not None]
        if cands:
            return max(min(cands), resolved_end - timedelta(days=730)), resolved_end
    if snap_days:
        return snap_days[0], resolved_end
    earliest_obs = earliest_ledger_market_day(session, account_ids=account_ids)
    if earliest_obs is not None and earliest_obs <= resolved_end:
        return earliest_obs, resolved_end
    return resolved_end - timedelta(days=365), resolved_end


def compute_performance_series(
    session: Session,
    start_date: date,
    end_date: date,
    reserve_amount: Decimal = _ZERO,
    exclude_index_etfs: bool = False,
    *,
    include_benchmarks: bool = True,
) -> PerformanceSeries:
    """Build a money-flow-matched return series for ``[start_date, end_date]``."""
    assessment = assess_portfolio_window(
        session, start_date, end_date, exclude_index_etfs=exclude_index_etfs
    )
    account_ids = frozenset(assessment.valuation_account_ids)
    source_coverage = assess_cashflow_source_coverage(
        session, start_date, end_date, account_ids=account_ids, opened_on=assessment.opened_on
    )
    source_coverage_read = source_coverage_out(source_coverage)
    daily_value = assessment.daily_values
    opening_prov = assessment.daily_provenance.get(start_date)
    ending_prov = assessment.daily_provenance.get(end_date)
    cf_assessment = _daily_external_cashflow_assessment(session, start_date, end_date, account_ids)
    daily_cf = dict(cf_assessment.cashflows)
    bench_series = _benchmark_series(session, start_date, end_date)
    bench_basis = _benchmark_return_basis(session, start_date, end_date)
    policy_weights = load_policy_weights(session)
    err_pct = assessment.error_share * Decimal(100) if assessment.error_share is not None else None

    def _series(
        *,
        status: Literal["available", "unavailable"],
        cert: Literal[
            "observed_certified", "source_provisional", "modeled_provisional", "unavailable"
        ],
        reasons: list[str],
        base: Decimal,
        pts: list[PerformancePoint],
        net_cf: Decimal | None,
        unreliable: bool,
        receipt: PerformanceEquationReceipt | None,
    ) -> PerformanceSeries:
        return PerformanceSeries(
            methodology="performance.modified_dietz",
            methodology_version="4",
            calculation_status=status,
            reconstruction_certification=cert,
            calculation_reason_codes=reasons,
            start_date=start_date,
            end_date=end_date,
            base_value=base,
            points=pts,
            earliest_observed_date=assessment.earliest_observed_date,
            net_external_cashflow_in=net_cf,
            source_coverage=source_coverage_read,
            backfill_start_unreliable=unreliable,
            opening_value_provenance=opening_prov,
            ending_value_provenance=ending_prov,
            opening_valuation_observation_keys=list(assessment.opening_observation_keys),
            ending_valuation_observation_keys=list(assessment.ending_observation_keys),
            valuation_account_ids=list(assessment.valuation_account_ids),
            rebuilt_accounts=list(assessment.rebuilt_accounts),
            error_usd=assessment.error_usd,
            error_pct_of_assets=err_pct,
            notes=list(assessment.notes),
            equation_receipt=receipt,
        )

    blocking: set[str] = set(cf_assessment.calculation_reason_codes)
    if start_date >= end_date:
        blocking.add(_PERFORMANCE_WINDOW_TOO_SHORT)
    if not daily_value:
        blocking.add(_NO_PORTFOLIO_VALUES)
    if not assessment.within_budget and (
        daily_value or assessment.unbounded or assessment.error_usd > 0
    ):
        blocking.add(LEDGER_ERROR_BUDGET_EXCEEDED)

    req_policy = {t for t, w in policy_weights.items() if w > 0}
    if (
        start_date >= end_date
        or not daily_value
        or start_date not in daily_value
        or end_date not in daily_value
        or not assessment.within_budget
    ):
        prelim = sorted(
            {start_date, end_date, *daily_value}
            | {d for d in daily_cf if start_date < d <= end_date}
        )
        if include_benchmarks:
            if _resolved_price_inputs(bench_series.get("SPY", {}), prelim) is None:
                blocking.add(_SPY_BENCHMARK_PRICE_UNAVAILABLE)
            if _resolved_price_inputs(bench_series.get("QQQ", {}), prelim) is None:
                blocking.add(_QQQ_BENCHMARK_PRICE_UNAVAILABLE)
            if any(
                _resolved_price_inputs(bench_series.get(t, {}), prelim) is None for t in req_policy
            ):
                blocking.add(_POLICY_BENCHMARK_PRICE_UNAVAILABLE)
        return _series(
            status="unavailable",
            cert="unavailable",
            reasons=sorted(blocking),
            base=daily_value.get(start_date, _ZERO),
            pts=_unavailable_points(daily_value, sorted(daily_value)),
            net_cf=None,
            unreliable=(not _is_observed_value(opening_prov)),
            receipt=None,
        )

    sorted_dates = sorted(daily_value)
    if exclude_index_etfs:
        index_sids = _broad_index_security_ids(session)
        if index_sids:
            for fdate, amt in _daily_internal_index_cashflows(
                session, start_date, end_date, index_sids
            ).items():
                daily_cf[fdate] = daily_cf.get(fdate, _ZERO) + amt

    daily_cf = _cashflows_within_valuation_period(sorted_dates, daily_cf)
    base_val, end_val = daily_value[sorted_dates[0]], daily_value[sorted_dates[-1]]
    reserve = min(max(_ZERO, reserve_amount), base_val)
    base_adj = base_val - reserve
    val_adj = {d: v - reserve for d, v in daily_value.items()} if reserve > 0 else daily_value

    req_dates = sorted(set(sorted_dates) | set(daily_cf))
    spy_px = (
        _resolved_price_inputs(bench_series.get("SPY", {}), req_dates)
        if include_benchmarks
        else None
    )
    qqq_px = (
        _resolved_price_inputs(bench_series.get("QQQ", {}), req_dates)
        if include_benchmarks
        else None
    )
    pol_px: dict[str, dict[date, tuple[date, Decimal]]] = {}
    if include_benchmarks:
        for t in req_policy:
            if (resolved := _resolved_price_inputs(bench_series.get(t, {}), req_dates)) is not None:
                pol_px[t] = resolved
        if spy_px is None:
            blocking.add(_SPY_BENCHMARK_PRICE_UNAVAILABLE)
        if qqq_px is None:
            blocking.add(_QQQ_BENCHMARK_PRICE_UNAVAILABLE)
        if req_policy and set(pol_px) != req_policy:
            blocking.add(_POLICY_BENCHMARK_PRICE_UNAVAILABLE)

    dietz_state = None
    if not cf_assessment.calculation_reason_codes:
        dietz_state = _modified_dietz_window_state(sorted_dates, daily_cf, base_adj)
        if base_adj <= 0 or any(denom <= 0 for _, denom in dietz_state.values()):
            blocking.add(_NONPOSITIVE_DIETZ_DENOMINATOR)

    unreliable = not _is_observed_value(opening_prov) or _is_start_value_unreliable(
        base_val, end_val
    )
    if blocking:
        return _series(
            status="unavailable",
            cert="unavailable",
            reasons=sorted(blocking),
            base=base_adj,
            pts=_unavailable_points(val_adj, sorted_dates),
            net_cf=None,
            unreliable=unreliable,
            receipt=None,
        )

    assert dietz_state is not None
    spy_eq = (
        _money_flow_matched_value(sorted_dates, base_adj, daily_cf, bench_series.get("SPY", {}))
        if include_benchmarks and spy_px
        else {}
    )
    qqq_eq = (
        _money_flow_matched_value(sorted_dates, base_adj, daily_cf, bench_series.get("QQQ", {}))
        if include_benchmarks and qqq_px
        else {}
    )
    pol_eq = (
        _policy_matched_value(sorted_dates, base_adj, daily_cf, bench_series, policy_weights)
        if include_benchmarks and policy_weights and not (req_policy - set(pol_px))
        else {}
    )
    port_ret = _modified_dietz_from_state(sorted_dates, val_adj, base_adj, dietz_state)
    spy_ret = (
        _modified_dietz_from_state(sorted_dates, spy_eq, base_adj, dietz_state) if spy_eq else {}
    )
    qqq_ret = (
        _modified_dietz_from_state(sorted_dates, qqq_eq, base_adj, dietz_state) if qqq_eq else {}
    )
    pol_ret = (
        _modified_dietz_from_state(sorted_dates, pol_eq, base_adj, dietz_state) if pol_eq else {}
    )

    pts = [
        PerformancePoint(
            date=d,
            portfolio_value=val_adj[d],
            portfolio_return_pct=port_ret[d],
            spy_return_pct=spy_ret.get(d),
            qqq_return_pct=qqq_ret.get(d),
            policy_return_pct=pol_ret.get(d),
            spy_equivalent_value=spy_eq.get(d),
            qqq_equivalent_value=qqq_eq.get(d),
            policy_equivalent_value=pol_eq.get(d),
        )
        for d in sorted_dates
    ]

    receipt: PerformanceEquationReceipt | None = None
    if include_benchmarks:
        assert spy_px is not None and qqq_px is not None
        receipt = _build_equation_receipt(
            start_date=start_date,
            end_date=end_date,
            sorted_dates=sorted_dates,
            daily_value=val_adj,
            daily_cashflow=daily_cf,
            base_value=base_adj,
            portfolio_return_pct=port_ret[end_date],
            spy_equivalent=spy_eq,
            spy_return_pct=spy_ret[end_date],
            spy_price_inputs=spy_px,
            qqq_equivalent=qqq_eq,
            qqq_return_pct=qqq_ret[end_date],
            qqq_price_inputs=qqq_px,
            policy_equivalent=pol_eq,
            policy_return_pct=pol_ret.get(end_date),
            policy_price_inputs=pol_px,
            cashflow_assessment=cf_assessment,
            valuation_observation_keys={
                start_date: assessment.opening_observation_keys,
                end_date: assessment.ending_observation_keys,
            },
            benchmark_return_basis=bench_basis,
            reserve=reserve,
            exclude_index_etfs=exclude_index_etfs,
        )

    both_obs = _is_observed_value(opening_prov) and _is_observed_value(ending_prov)
    certs: set[str] = set()
    if assessment.provider_capture_date_only:
        certs.add(_PROVIDER_VALUATION_AS_OF_UNASSERTED)
    if assessment.rebuilt_accounts:
        certs.add(_ACCOUNT_HISTORY_REBUILT)
    if not source_coverage.broker_archive_is_complete:
        certs.add(_BROKER_ARCHIVE_COVERAGE_NOT_COMPLETE)
    if cf_assessment.rule_resolutions:
        certs.add(_PROVIDER_CLASSIFICATION_RULE_RESOLVED)
    cert: Literal["observed_certified", "source_provisional", "modeled_provisional"] = (
        "modeled_provisional"
        if not both_obs
        else (
            "observed_certified"
            if not certs and assessment.error_usd == 0 and source_coverage.is_complete
            else "source_provisional"
        )
    )
    return _series(
        status="available",
        cert=cert,
        reasons=sorted(certs),
        base=base_adj,
        pts=pts,
        net_cf=sum(daily_cf.values(), _ZERO),
        unreliable=unreliable,
        receipt=receipt,
    )


def _unavailable_points(values: dict[date, Decimal], dates: list[date]) -> list[PerformancePoint]:
    return [
        PerformancePoint(
            date=d,
            portfolio_value=values[d],
            portfolio_return_pct=None,
            spy_return_pct=None,
            qqq_return_pct=None,
            policy_return_pct=None,
            spy_equivalent_value=None,
            qqq_equivalent_value=None,
            policy_equivalent_value=None,
        )
        for d in dates
    ]


def _stable_input_id(namespace: str, rows: Iterable[tuple[object, ...]]) -> str:
    digest = sha256(namespace.encode("utf-8"))
    for row in rows:
        digest.update(b"\x1e")
        for value in row:
            encoded = str(value).encode("utf-8")
            digest.update(len(encoded).to_bytes(8, "big"))
            digest.update(encoded)
    return f"sha256:{digest.hexdigest()}"


def _is_observed_value(provenance: BoundaryProvenance | None) -> bool:
    return provenance in _OBSERVED_PROVENANCES


def _is_start_value_unreliable(base_value: Decimal, end_value: Decimal) -> bool:
    return base_value <= 0 or end_value <= 0 or (base_value / end_value) < Decimal("0.25")


def _price_input_id(
    benchmark: str,
    resolved_prices: dict[date, tuple[date, Decimal]],
    basis_by_date: dict[date, str] | None = None,
) -> str:
    b = basis_by_date or {}
    return _stable_input_id(
        f"performance-benchmark-price:{benchmark}",
        (
            (td, sd, px, b.get(sd, "raw_price_fallback"))
            for td, (sd, px) in sorted(resolved_prices.items())
        ),
    )


def _price_input_rows(
    ticker: str,
    resolved_prices: dict[date, tuple[date, Decimal]],
    basis_by_date: dict[date, str] | None = None,
) -> list[PerformanceBenchmarkPriceInput]:
    b = basis_by_date or {}
    return [
        PerformanceBenchmarkPriceInput(
            ticker=ticker,
            target_date=td,
            source_date=sd,
            close=px,
            resolution="same_day_close" if td == sd else "previous_market_close",
            return_basis="total_return_adjusted"
            if b.get(sd) == "total_return_adjusted"
            else "raw_price_fallback",
        )
        for td, (sd, px) in sorted(resolved_prices.items())
    ]


def _build_benchmark_equation(
    *,
    benchmark: str,
    ending_value: Decimal,
    opening_value: Decimal,
    net_external_cashflow: Decimal,
    portfolio_gain: Decimal,
    portfolio_return_pct: Decimal,
    return_pct: Decimal,
    price_input_id: str,
    price_inputs: list[PerformanceBenchmarkPriceInput],
) -> PerformanceBenchmarkEquation:
    gain = ending_value - opening_value - net_external_cashflow
    return PerformanceBenchmarkEquation(
        benchmark=benchmark,
        ending_value=ending_value,
        investment_gain=gain,
        return_pct=return_pct,
        dollar_alpha=portfolio_gain - gain,
        percentage_point_alpha=portfolio_return_pct - return_pct,
        equation_residual=ending_value - opening_value - net_external_cashflow - gain,
        price_input_id=price_input_id,
        price_inputs=price_inputs,
    )


def _build_equation_receipt(
    *,
    start_date: date,
    end_date: date,
    sorted_dates: list[date],
    daily_value: dict[date, Decimal],
    daily_cashflow: dict[date, Decimal],
    base_value: Decimal,
    portfolio_return_pct: Decimal,
    spy_equivalent: dict[date, Decimal],
    spy_return_pct: Decimal,
    spy_price_inputs: dict[date, tuple[date, Decimal]],
    qqq_equivalent: dict[date, Decimal],
    qqq_return_pct: Decimal,
    qqq_price_inputs: dict[date, tuple[date, Decimal]],
    policy_equivalent: dict[date, Decimal],
    policy_return_pct: Decimal | None,
    policy_price_inputs: dict[str, dict[date, tuple[date, Decimal]]],
    cashflow_assessment: _CashflowAssessment,
    valuation_observation_keys: dict[date, tuple[str, ...]],
    benchmark_return_basis: dict[str, dict[date, str]],
    reserve: Decimal,
    exclude_index_etfs: bool,
) -> PerformanceEquationReceipt:
    net_cf = sum(daily_cashflow.values(), _ZERO)
    end_val = daily_value[end_date]
    port_gain = end_val - base_value - net_cf
    denom = modified_dietz_denominator_at(start_date, end_date, daily_cashflow, base_value)
    val_input_id = _stable_input_id(
        "performance-portfolio-valuations",
        ((d, daily_value[d], *valuation_observation_keys.get(d, ())) for d in sorted_dates),
    )
    flow_ledger_id = _stable_input_id(
        "performance-external-flow-window",
        [
            (
                cashflow_assessment.external_flow_ledger_id or "derived-daily-flow-projection",
                reserve,
                exclude_index_etfs,
            ),
            *sorted(daily_cashflow.items()),
        ],
    )

    def _single_bench(
        sym: str, eq: dict[date, Decimal], ret: Decimal, px_in: dict[date, tuple[date, Decimal]]
    ) -> PerformanceBenchmarkEquation:
        basis = benchmark_return_basis.get(sym, {})
        return _build_benchmark_equation(
            benchmark=sym,
            ending_value=eq[end_date],
            opening_value=base_value,
            net_external_cashflow=net_cf,
            portfolio_gain=port_gain,
            portfolio_return_pct=portfolio_return_pct,
            return_pct=ret,
            price_input_id=_price_input_id(sym, px_in, basis),
            price_inputs=_price_input_rows(sym, px_in, basis),
        )

    spy = _single_bench("SPY", spy_equivalent, spy_return_pct, spy_price_inputs)
    qqq = _single_bench("QQQ", qqq_equivalent, qqq_return_pct, qqq_price_inputs)
    policy: PerformanceBenchmarkEquation | None = None
    if policy_equivalent and policy_return_pct is not None:
        pol_id = _stable_input_id(
            "performance-benchmark-price:policy",
            (
                (t, td, sd, px, benchmark_return_basis.get(t, {}).get(sd, "raw_price_fallback"))
                for t, res in sorted(policy_price_inputs.items())
                for td, (sd, px) in sorted(res.items())
            ),
        )
        policy = _build_benchmark_equation(
            benchmark="policy",
            ending_value=policy_equivalent[end_date],
            opening_value=base_value,
            net_external_cashflow=net_cf,
            portfolio_gain=port_gain,
            portfolio_return_pct=portfolio_return_pct,
            return_pct=policy_return_pct,
            price_input_id=pol_id,
            price_inputs=[
                row
                for t, res in sorted(policy_price_inputs.items())
                for row in _price_input_rows(t, res, benchmark_return_basis.get(t, {}))
            ],
        )

    op_flows = [
        PerformanceOperativeCashflow(
            flow_id=e.flow_id,
            date=e.date,
            amount=e.signed_external_amount,
            transaction_id=e.transaction_id,
            transaction_origin=e.transaction_origin,
            source_event_ids=list(e.source_event_ids),
            source_attestation_keys=list(e.source_attestation_keys),
            active_decision_keys=list(e.active_decision_keys),
            decision_authorities=list(e.decision_authorities),
            decision_confidences=list(e.decision_confidences),
            assumption_codes=list(e.assumption_codes),
            effective_date_bases=list(e.effective_date_bases),
        )
        for e in sorted(cashflow_assessment.entries, key=lambda i: (i.date, i.flow_id))
        if e.classification != "internal" and e.signed_external_amount != 0
    ]
    op_by_date: dict[date, Decimal] = defaultdict(lambda: _ZERO)
    for f in op_flows:
        op_by_date[f.date] += f.amount
    for fdate, amt in sorted(daily_cashflow.items()):
        if (res := amt - op_by_date[fdate]) != 0:
            op_flows.append(
                PerformanceOperativeCashflow(
                    flow_id=f"calculation-adjustment:index-etf-carve:{fdate.isoformat()}",
                    date=fdate,
                    amount=res,
                    transaction_id=None,
                    transaction_origin="calculation_adjustment",
                    source_event_ids=[],
                    source_attestation_keys=[],
                    active_decision_keys=[],
                    decision_authorities=[],
                    decision_confidences=[],
                    assumption_codes=["exclude_index_etfs_internal_flow"],
                    effective_date_bases=["provider_posting"],
                )
            )
    ids_by_date: dict[date, list[str]] = defaultdict(list)
    for f in op_flows:
        ids_by_date[f.date].append(f.flow_id)
    calc_id = _stable_input_id(
        "performance-equation-receipt-v2",
        [
            (
                start_date,
                end_date,
                flow_ledger_id,
                val_input_id,
                spy.price_input_id,
                qqq.price_input_id,
                policy.price_input_id if policy is not None else "no-policy",
                base_value,
                net_cf,
                end_val,
                port_gain,
                denom,
                portfolio_return_pct,
            )
        ],
    )
    return PerformanceEquationReceipt(
        calculation_id=calc_id,
        external_flow_ledger_id=flow_ledger_id,
        portfolio_valuation_input_id=val_input_id,
        opening_valuation_observation_keys=list(valuation_observation_keys.get(start_date, ())),
        ending_valuation_observation_keys=list(valuation_observation_keys.get(end_date, ())),
        included_account_ids=list(cashflow_assessment.account_ids),
        requested_start_date=start_date,
        requested_end_date=end_date,
        benchmark_price_resolution_policy="same_day_or_previous_us_market_close",
        opening_value=base_value,
        dated_external_cashflows=[
            PerformanceDatedCashflow(date=d, amount=a, flow_ids=sorted(ids_by_date[d]))
            for d, a in sorted(daily_cashflow.items())
        ],
        operative_external_cashflows=op_flows,
        net_external_cashflow_in=net_cf,
        ending_value=end_val,
        investment_gain=port_gain,
        modified_dietz_denominator=denom,
        portfolio_return_pct=portfolio_return_pct,
        portfolio_equation_residual=end_val - base_value - net_cf - port_gain,
        spy=spy,
        qqq=qqq,
        policy=policy,
    )


def _broad_index_security_ids(session: Session) -> frozenset[int]:
    return frozenset(
        session.scalars(
            select(Security.security_id).where(Security.ticker.in_(_BROAD_INDEX_ETF_TICKERS))
        )
    )


def _daily_internal_index_cashflows(
    session: Session, start_date: date, end_date: date, security_ids: frozenset[int]
) -> dict[date, Decimal]:
    accts: frozenset[int] = valued_account_ids(session) if security_ids else frozenset()
    if not accts:
        return {}
    rows = session.scalars(
        select(InvestmentTransaction).where(
            InvestmentTransaction.security_id.in_(security_ids),
            InvestmentTransaction.account_id.in_(accts),
            InvestmentTransaction.date.between(start_date, end_date),
        )
    ).all()
    totals: dict[date, Decimal] = defaultdict(lambda: _ZERO)
    for tx in rows:
        mag = abs(Decimal(tx.amount))
        if tx.type == InvestmentTransactionType.SELL.value:
            totals[tx.date] += mag
        elif tx.type == InvestmentTransactionType.BUY.value:
            totals[tx.date] -= mag
    return dict(totals)


def _daily_external_cashflow_assessment(
    session: Session, start_date: date, end_date: date, account_ids: frozenset[int] | None = None
) -> _CashflowAssessment:
    ledger = external_flow_ledger.build_external_flow_ledger(
        session, start_date, end_date, account_ids=account_ids
    )
    issue_map = {
        "share_transfer_missing_security": _EXTERNAL_SHARE_MOVEMENT_MISSING_SECURITY,
        "share_transfer_missing_ticker": _EXTERNAL_SHARE_MOVEMENT_MISSING_TICKER,
        "share_transfer_price_unavailable": _EXTERNAL_SHARE_MOVEMENT_PRICE_UNAVAILABLE,
    }
    reasons = tuple(
        sorted({issue_map.get(i.code, f"external_flow_{i.code}") for i in ledger.issues})
    )
    lid = _stable_input_id(
        "performance-external-flow-ledger",
        [
            (ledger.start_date, ledger.end_date, *sorted(ledger.account_ids)),
            *(
                (
                    e.flow_id,
                    e.date,
                    e.signed_external_amount,
                    e.classification,
                    e.classification_source,
                    e.classification_rule,
                    e.valuation_price,
                    e.valuation_price_date,
                    e.transaction_origin,
                    *e.source_event_ids,
                    *e.active_decision_keys,
                )
                for e in sorted(ledger.entries, key=lambda i: (i.date, i.flow_id))
            ),
        ],
    )
    return _CashflowAssessment(
        cashflows=ledger.daily_external_cashflows if not reasons else {},
        calculation_reason_codes=reasons,
        external_flow_ledger_id=lid,
        account_ids=tuple(sorted(ledger.account_ids)),
        entries=ledger.entries,
        rule_resolutions=ledger.rule_resolutions,
    )


def _daily_external_cashflows(  # pyright: ignore[reportUnusedFunction]
    session: Session, start_date: date, end_date: date
) -> dict[date, Decimal]:
    return _daily_external_cashflow_assessment(session, start_date, end_date).cashflows


def _policy_matched_value(
    sorted_dates: list[date],
    base_value: Decimal,
    daily_cashflow: dict[date, Decimal],
    benchmark_series: dict[str, dict[date, Decimal]],
    weights: dict[str, Decimal],
) -> dict[date, Decimal]:
    if not sorted_dates or not weights:
        return {}
    initial_lot = _build_lot_renormalized(base_value, weights, benchmark_series, sorted_dates[0])
    if not initial_lot:
        return {}
    lots = [initial_lot]
    cf_events = sorted(_cashflows_within_valuation_period(sorted_dates, daily_cashflow).items())
    cf_idx = 0
    out: dict[date, Decimal] = {}
    for d in sorted_dates:
        while cf_idx < len(cf_events) and cf_events[cf_idx][0] <= d:
            cf_lot = _build_lot_renormalized(
                cf_events[cf_idx][1], weights, benchmark_series, cf_events[cf_idx][0]
            )
            if not cf_lot:
                return {}
            lots.append(cf_lot)
            cf_idx += 1
        px_today = {t: _benchmark_price(benchmark_series.get(t, {}), d) for t in weights}
        total = sum(
            (q * px for lot in lots for t, q in lot.items() if (px := px_today.get(t)) is not None),
            _ZERO,
        )
        if total > 0:
            out[d] = total
    return out


def _build_lot_renormalized(
    capital: Decimal,
    weights: dict[str, Decimal],
    benchmark_series: dict[str, dict[date, Decimal]],
    on_date: date,
) -> dict[str, Decimal]:
    priceable = [
        (t, w, px)
        for t, w in weights.items()
        if (px := _benchmark_price(benchmark_series.get(t, {}), on_date)) is not None
    ]
    surv = sum((w for _, w, _ in priceable), _ZERO)
    return (
        {t: (capital * (w / surv)) / px for t, w, px in priceable}
        if priceable and surv != 0
        else {}
    )


def _money_flow_matched_value(
    sorted_dates: list[date],
    base_value: Decimal,
    daily_cashflow: dict[date, Decimal],
    benchmark_closes: dict[date, Decimal],
) -> dict[date, Decimal]:
    if not sorted_dates:
        return {}
    val_px: dict[date, Decimal] = {}
    for d in sorted_dates:
        if (px := _benchmark_price(benchmark_closes, d)) is None:
            return {}
        val_px[d] = px
    shares = base_value / val_px[sorted_dates[0]]
    cf_events = sorted(_cashflows_within_valuation_period(sorted_dates, daily_cashflow).items())
    cf_idx = 0
    out: dict[date, Decimal] = {}
    for d in sorted_dates:
        while cf_idx < len(cf_events) and cf_events[cf_idx][0] <= d:
            if (cf_px := _benchmark_price(benchmark_closes, cf_events[cf_idx][0])) is None:
                return {}
            shares += cf_events[cf_idx][1] / cf_px
            cf_idx += 1
        out[d] = shares * val_px[d]
    return out


def _cashflows_within_valuation_period(
    sorted_dates: list[date], daily_cashflow: dict[date, Decimal]
) -> dict[date, Decimal]:
    if not sorted_dates:
        return {}
    lo, hi = sorted_dates[0], sorted_dates[-1]
    return {d: a for d, a in daily_cashflow.items() if lo < d <= hi and a != 0}


def _modified_dietz_window_state(
    sorted_dates: list[date], daily_cashflow: dict[date, Decimal], base_value: Decimal
) -> dict[date, tuple[Decimal, Decimal]]:
    if not sorted_dates:
        return {}
    start = sorted_dates[0]
    cfs = sorted((d, c) for d, c in daily_cashflow.items() if c != 0 and d > start)
    state: dict[date, tuple[Decimal, Decimal]] = {}
    for cur in sorted_dates[1:]:
        pdays = (cur - start).days
        if pdays <= 0:
            state[cur] = (_ZERO, _ZERO)
            continue
        pdec, cum, w_cf = Decimal(pdays), _ZERO, _ZERO
        for cf_d, cf_a in cfs:
            if cf_d > cur:
                break
            cum += cf_a
            w_cf += cf_a * (Decimal((cur - cf_d).days) / pdec)
        state[cur] = (cum, base_value + w_cf)
    return state


def _modified_dietz_from_state(
    sorted_dates: list[date],
    daily_value: dict[date, Decimal],
    base_value: Decimal,
    state: dict[date, tuple[Decimal, Decimal]],
) -> dict[date, Decimal]:
    if not sorted_dates:
        return {}
    start, out, hundred = sorted_dates[0], {sorted_dates[0]: _ZERO}, Decimal(100)
    for cur in sorted_dates[1:]:
        if (cur - start).days <= 0:
            out[cur] = _ZERO
        elif (v_now := daily_value.get(cur)) is not None:
            cum, denom = state[cur]
            out[cur] = _ZERO if denom <= 0 else ((v_now - base_value - cum) / denom) * hundred
    return out


def modified_dietz_series(
    sorted_dates: list[date],
    daily_value: dict[date, Decimal],
    daily_cashflow: dict[date, Decimal],
    base_value: Decimal,
) -> dict[date, Decimal]:
    """Cumulative Modified Dietz return % at each date."""
    return _modified_dietz_from_state(
        sorted_dates,
        daily_value,
        base_value,
        _modified_dietz_window_state(sorted_dates, daily_cashflow, base_value),
    )


def modified_dietz_denominators_are_positive(
    sorted_dates: list[date], daily_cashflow: dict[date, Decimal], base_value: Decimal
) -> bool:
    if not sorted_dates or base_value <= 0:
        return False
    start = sorted_dates[0]
    return all(
        modified_dietz_denominator_at(start, d, daily_cashflow, base_value) > 0
        for d in sorted_dates[1:]
    )


def modified_dietz_denominator_at(
    start_date: date, end_date: date, daily_cashflow: dict[date, Decimal], base_value: Decimal
) -> Decimal:
    pdays = (end_date - start_date).days
    if pdays <= 0:
        return _ZERO
    w_cf = sum(
        (
            a * (Decimal((end_date - d).days) / Decimal(pdays))
            for d, a in sorted(daily_cashflow.items())
            if start_date < d <= end_date and a != 0
        ),
        _ZERO,
    )
    return base_value + w_cf


def _benchmark_price_point(
    series: dict[date, Decimal], target_date: date
) -> tuple[date, Decimal] | None:
    src = target_date if _is_us_market_session(target_date) else benchmark_source_date(target_date)
    px = series.get(src)
    return (src, px) if px is not None and px > 0 else None


def _benchmark_price(series: dict[date, Decimal], target_date: date) -> Decimal | None:
    res = _benchmark_price_point(series, target_date)
    return res[1] if res is not None else None


def _resolved_price_inputs(
    series: dict[date, Decimal], required_dates: Iterable[date]
) -> dict[date, tuple[date, Decimal]] | None:
    resolved: dict[date, tuple[date, Decimal]] = {}
    for d in required_dates:
        if (pt := _benchmark_price_point(series, d)) is None:
            return None
        resolved[d] = pt
    return resolved


def _benchmark_series(
    session: Session, start_date: date, end_date: date
) -> dict[str, dict[date, Decimal]]:
    rows = session.execute(
        select(
            Benchmark.symbol,
            Benchmark.date,
            func.coalesce(Benchmark.total_return_close, Benchmark.close),
        ).where(
            Benchmark.date.between(
                start_date - timedelta(days=_BENCHMARK_QUERY_LOOKBACK_DAYS), end_date
            )
        )
    ).all()
    out: dict[str, dict[date, Decimal]] = defaultdict(dict)
    for sym, bdate, close in rows:
        out[sym][bdate] = Decimal(close)
    return dict(out)


def _benchmark_return_basis(
    session: Session, start_date: date, end_date: date
) -> dict[str, dict[date, str]]:
    rows = session.execute(
        select(Benchmark.symbol, Benchmark.date, Benchmark.total_return_close).where(
            Benchmark.date.between(
                start_date - timedelta(days=_BENCHMARK_QUERY_LOOKBACK_DAYS), end_date
            )
        )
    ).all()
    out: dict[str, dict[date, str]] = defaultdict(dict)
    for sym, bdate, tr in rows:
        out[sym][bdate] = "total_return_adjusted" if tr is not None else "raw_price_fallback"
    return dict(out)

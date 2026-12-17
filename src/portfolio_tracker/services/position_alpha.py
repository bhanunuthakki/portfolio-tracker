"""Split-normalized invested-position price/trade performance backed by account_ledger.

Reads daily per-ticker quantities, market values, normalized transactions, and
resolved prices directly from ``services.account_ledger``, applying the same
``< 0.1%`` of assets dollar error budget as whole-portfolio performance.
Unpriced thinly-traded options are excluded before flow and budget evaluation
and reported in ``excluded_positions``.
"""

from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass
from datetime import date, timedelta
from decimal import Decimal
from typing import Literal, TypedDict

from pydantic import BaseModel, Field
from sqlalchemy import select
from sqlalchemy.orm import Session

from portfolio_tracker.models import (
    Benchmark,
    InvestmentTransaction,
    InvestmentTransactionType,
    Price,
    Security,
)
from portfolio_tracker.services import external_flow_ledger
from portfolio_tracker.services._price_series import SortedPriceSeries
from portfolio_tracker.services.account_ledger import (
    BROAD_INDEX_ETF_TICKERS as _BROAD_INDEX_TICKERS,
)
from portfolio_tracker.services.account_ledger import (
    FAULT_TOLERANCE_SHARE,
    LEDGER_ERROR_BUDGET_EXCEEDED,
    AccountLedger,
    assess_portfolio_window,
    build_account_ledger,
    is_option_security,
    ledger_account_ids,
)
from portfolio_tracker.services.option_contracts import option_from_occ
from portfolio_tracker.services.performance import modified_dietz_denominator_at
from portfolio_tracker.services.policy import load_policy_weights

_ZERO = Decimal(0)
_CASH_EQUIV_TICKERS: frozenset[str] = frozenset(
    {"SGOV", "FDRXX", "SHV", "SPAXX", "CUR:USD", "VMFXX", "USD", "USD CASH"}
)

CalculationStatus = Literal["available", "unavailable"]

_NO_ACTIVE_ACCOUNTS = "no_active_accounts"
_NO_INVESTED_POSITION_CAPITAL = "no_invested_position_capital"
_NONPOSITIVE_DIETZ_DENOMINATOR = "nonpositive_dietz_denominator"
_PRIMARY_BENCHMARK_PRICE_UNAVAILABLE = "primary_benchmark_price_unavailable"
_OPTION_PRICE_UNAVAILABLE = "option_price_unavailable"
_OPTION_PRICE_UNAVAILABLE_NOTE = (
    "Excluded from both the actual and benchmark legs: this option has no eligible "
    "close within 14 days on at least one day it was held in the window."
)
_MAX_ASOF_PRICE_AGE_DAYS = 14


@dataclass(frozen=True)
class _PositionEvent:
    date: date
    ticker: str
    quantity_delta: Decimal
    capital_flow: Decimal


class PositionAlphaRow(BaseModel):
    ticker: str
    name: str | None
    value_at_start: Decimal
    bought_in_window: Decimal
    sold_in_window: Decimal
    value_at_end: Decimal
    actual_pl: Decimal | None
    spy_counterfactual_pl: Decimal | None
    qqq_counterfactual_pl: Decimal | None
    policy_counterfactual_pl: Decimal | None
    alpha: Decimal | None
    alpha_vs_qqq: Decimal | None
    alpha_vs_policy: Decimal | None
    incomplete: bool


class PositionAlphaTimePoint(BaseModel):
    date: date
    portfolio_value: Decimal
    spy_counterfactual_value: Decimal | None
    qqq_counterfactual_value: Decimal | None
    policy_counterfactual_value: Decimal | None
    position_cashflow: Decimal = _ZERO
    portfolio_return_pct: Decimal | None = None
    spy_return_pct: Decimal | None = None
    qqq_return_pct: Decimal | None = None
    policy_return_pct: Decimal | None = None


class PositionMatchedReturns(BaseModel):
    dietz_denominator: Decimal | None = None
    portfolio_return_pct: Decimal | None = None
    spy_return_pct: Decimal | None = None
    qqq_return_pct: Decimal | None = None
    policy_return_pct: Decimal | None = None
    alpha_vs_spy_pct: Decimal | None = None
    alpha_vs_qqq_pct: Decimal | None = None
    alpha_vs_policy_pct: Decimal | None = None


class PositionAlphaExclusion(BaseModel):
    ticker: str
    name: str | None
    reason_code: Literal["option_price_unavailable"]
    note: str


class PositionAlphaResult(BaseModel):
    methodology: Literal["position_alpha.split_normalized_price_trade_modified_dietz"]
    methodology_version: Literal["4"]
    start_date: date
    end_date: date
    calculation_status: CalculationStatus
    calculation_reason_codes: list[str]
    rows: list[PositionAlphaRow]
    total_actual_pl: Decimal | None
    total_spy_pl: Decimal | None
    total_qqq_pl: Decimal | None
    total_policy_pl: Decimal | None
    total_alpha: Decimal | None
    total_alpha_vs_qqq: Decimal | None
    total_alpha_vs_policy: Decimal | None
    series: list[PositionAlphaTimePoint] = []
    v_start: Decimal = _ZERO
    v_end: Decimal = _ZERO
    has_policy: bool = False
    matched_returns: PositionMatchedReturns = Field(default_factory=PositionMatchedReturns)
    excluded_positions: list[PositionAlphaExclusion] = []
    error_usd: Decimal = _ZERO
    error_pct_of_assets: Decimal | None = None
    notes: list[str] = Field(default_factory=list[str])


class _TickerAgg(TypedDict):
    name: str | None
    buys: list[tuple[date, Decimal]]
    sells: list[tuple[date, Decimal]]


def _new_ticker_agg() -> _TickerAgg:
    return {"name": None, "buys": [], "sells": []}


def _fmt_usd(amount: Decimal) -> str:
    return f"${abs(amount):,.2f}"


def _unavailable_result(
    start_date: date,
    end_date: date,
    reason_codes: list[str],
    *,
    excluded_positions: list[PositionAlphaExclusion] | None = None,
    has_policy: bool = False,
    error_usd: Decimal = _ZERO,
    error_pct_of_assets: Decimal | None = None,
    notes: list[str] | None = None,
) -> PositionAlphaResult:
    return PositionAlphaResult(
        methodology="position_alpha.split_normalized_price_trade_modified_dietz",
        methodology_version="4",
        excluded_positions=excluded_positions or [],
        start_date=start_date,
        end_date=end_date,
        calculation_status="unavailable",
        calculation_reason_codes=reason_codes,
        rows=[],
        total_actual_pl=None,
        total_spy_pl=None,
        total_qqq_pl=None,
        total_policy_pl=None,
        total_alpha=None,
        total_alpha_vs_qqq=None,
        total_alpha_vs_policy=None,
        has_policy=has_policy,
        error_usd=error_usd,
        error_pct_of_assets=error_pct_of_assets,
        notes=notes or [],
    )


def _pair_internal_share_transfers(
    active_txs: list[tuple[InvestmentTransaction, Security | None, str, Decimal]],
    excluded_keys: set[str],
) -> set[int]:
    indices: list[int] = []
    for idx, (tx, _, key, _) in enumerate(active_txs):
        if key in excluded_keys:
            continue
        sub = (tx.subtype or "").lower().strip()
        tx_type = (tx.type or "").lower().strip()
        if (
            tx_type == InvestmentTransactionType.TRANSFER.value
            or sub in {"external_asset_transfer_in", "external_asset_transfer_out"}
        ) and not external_flow_ledger.is_internal_share_description(tx.name):
            indices.append(idx)

    paired: set[int] = set()
    tol = Decimal("0.0001")
    for pos, idx_a in enumerate(indices):
        if idx_a in paired:
            continue
        tx_a, _, key_a, qty_a = active_txs[idx_a]
        for idx_b in indices[pos + 1 :]:
            if idx_b in paired:
                continue
            tx_b, _, key_b, qty_b = active_txs[idx_b]
            if (
                key_a == key_b
                and tx_a.account_id != tx_b.account_id
                and abs((tx_a.date - tx_b.date).days) <= 5
                and abs(qty_a + qty_b) <= tol
            ):
                paired.update((idx_a, idx_b))
                break
    return paired


def _normalize_position_events(
    ledger: AccountLedger,
    active_txs: list[tuple[InvestmentTransaction, Security | None, str, Decimal]],
    excluded_keys: set[str],
    start_date: date,
    end_date: date,
    *,
    exclude_broad_index: bool,
) -> tuple[list[_PositionEvent], Decimal, list[str]]:
    paired = _pair_internal_share_transfers(active_txs, excluded_keys)
    events: list[_PositionEvent] = []
    fault_notes: list[str] = []
    unpriced_usd = _ZERO
    prices = ledger.prices

    def _close_on(key: str, on_date: date) -> Decimal | None:
        return (
            prices.close_for_key(key, on_date, max_age_days=_MAX_ASOF_PRICE_AGE_DAYS)[0]
            if prices
            else None
        )

    for idx, (tx, sec, key, norm_qty) in enumerate(active_txs):
        if key in excluded_keys or idx in paired:
            continue
        tx_type, sub = (tx.type or "").lower().strip(), (tx.subtype or "").lower().strip()
        opt = (sec is not None and is_option_security(sec)) or ledger.is_option_key.get(key, False)
        amt = abs(Decimal(tx.amount or 0))

        if tx_type in (InvestmentTransactionType.BUY.value, InvestmentTransactionType.SELL.value):
            sign = Decimal(1) if tx_type == InvestmentTransactionType.BUY.value else Decimal(-1)
            if amt > 0:
                flow = sign * amt
            else:
                px = _close_on(key, tx.date)
                flow = sign * abs(norm_qty) * px if px is not None else _ZERO
                if px is None:
                    unpriced_usd += abs(Decimal(tx.price or 0) * abs(norm_qty))
        elif (
            tx_type == InvestmentTransactionType.CASH.value and sub == "rei"
        ) or external_flow_ledger.is_internal_share_description(tx.name):
            px = _close_on(key, tx.date) if amt == 0 else None
            flow = amt if amt > 0 else (abs(norm_qty) * px if px is not None else _ZERO)
        else:
            px = _close_on(key, tx.date)
            if px is not None:
                flow = norm_qty * px
            elif amt > 0:
                flow = amt if norm_qty > 0 else -amt
            else:
                flow = _ZERO
                if not opt:
                    est_px = _close_on(key, end_date) or _close_on(key, start_date) or _ZERO
                    err = abs(norm_qty * est_px)
                    if err > 0:
                        unpriced_usd += err
                        fault_notes.append(
                            f"Account #{tx.account_id} on {tx.date.isoformat()}: unpriced share movement on {key} (~{_fmt_usd(err)})."
                        )
        events.append(_PositionEvent(tx.date, key, norm_qty, flow))

    for drip in ledger.inferred_drips:
        if not (start_date < drip.date <= end_date):
            continue
        k = drip.holding_key
        if (
            k in _CASH_EQUIV_TICKERS
            or (exclude_broad_index and k in _BROAD_INDEX_TICKERS)
            or k in excluded_keys
        ):
            continue
        events.append(_PositionEvent(drip.date, k, drip.quantity_delta, drip.capital_flow))

    return events, unpriced_usd, fault_notes


def compute_position_alpha(
    session: Session,
    start_date: date,
    end_date: date,
    exclude_broad_index: bool = False,
    *,
    include_counterfactuals: bool = True,
) -> PositionAlphaResult:
    """Build the per-ticker windowed alpha breakdown for ``[start_date, end_date]``."""
    accts = ledger_account_ids(session, start_date, end_date)
    if not accts:
        return _unavailable_result(start_date, end_date, [_NO_ACTIVE_ACCOUNTS])
    if start_date >= end_date:
        return _unavailable_result(start_date, end_date, [_NO_INVESTED_POSITION_CAPITAL])

    ledger = build_account_ledger(session, start_date, end_date, account_ids=accts)
    assessment = assess_portfolio_window(session, start_date, end_date, account_ids=accts)
    tx_index, securities, prices = ledger.tx_index, ledger.securities or {}, ledger.prices

    def _skip(key: str) -> bool:
        return key in _CASH_EQUIV_TICKERS or (exclude_broad_index and key in _BROAD_INDEX_TICKERS)

    q_start_raw, v_start_raw = ledger.daily_positions(start_date)
    q_end_raw, v_end_raw = ledger.daily_positions(end_date)
    qty_at_start = {k: q for k, q in q_start_raw.items() if not _skip(k)}
    qty_at_end = {k: q for k, q in q_end_raw.items() if not _skip(k)}
    val_at_start = {k: v for k, v in v_start_raw.items() if not _skip(k)}
    val_at_end = {k: v for k, v in v_end_raw.items() if not _skip(k)}

    pos_accts = frozenset(
        aid
        for aid in accts
        if ledger.first_own_snapshot.get(aid) is not None
        or any(d.positions for d in ledger.days.get(aid, {}).values())
    )
    active_txs: list[tuple[InvestmentTransaction, Security | None, str, Decimal]] = []
    if tx_index is not None:
        for aid in sorted(pos_accts):
            for td, tx, _c, norm_qty, key in tx_index.by_account.get(aid, ()):
                if (
                    not (start_date < td <= end_date)
                    or norm_qty is None
                    or norm_qty == 0
                    or key is None
                ):
                    continue
                if _skip(key):
                    continue
                sec = securities.get(tx.security_id) if tx.security_id is not None else None
                active_txs.append((tx, sec, key, norm_qty))

    candidate_keys = set(qty_at_start) | set(qty_at_end) | {k for _, _, k, _ in active_txs}
    for drip in ledger.inferred_drips:
        if start_date < drip.date <= end_date and not _skip(drip.holding_key):
            candidate_keys.add(drip.holding_key)

    key_names = dict(ledger.key_name)
    for _, sec, key, _ in active_txs:
        if sec is not None and (key not in key_names or (key_names[key] is None and sec.name)):
            key_names[key] = sec.name

    # Exclude unpriced options BEFORE normalizing trade flows or checking error budget.
    excluded_keys: set[str] = set()
    excluded_positions: list[PositionAlphaExclusion] = []
    for key in sorted(candidate_keys):
        if not (ledger.is_option_key.get(key, False) or option_from_occ(key) is not None):
            continue
        check_dates = {
            *(
                d
                for d, q in (
                    (start_date, qty_at_start.get(key, _ZERO)),
                    (end_date, qty_at_end.get(key, _ZERO)),
                )
                if q != 0
            ),
            *(tx.date for tx, _, tx_k, _ in active_txs if tx_k == key),
        }
        if any(
            prices is None
            or prices.close_for_key(
                key, d, max_age_days=_MAX_ASOF_PRICE_AGE_DAYS, eligible_only=True
            )[0]
            is None
            for d in check_dates
        ):
            excluded_keys.add(key)
            excluded_positions.append(
                PositionAlphaExclusion(
                    ticker=key,
                    name=key_names.get(key),
                    reason_code=_OPTION_PRICE_UNAVAILABLE,
                    note=_OPTION_PRICE_UNAVAILABLE_NOTE,
                )
            )

    for key in excluded_keys:
        for m in (qty_at_start, qty_at_end, val_at_start, val_at_end):
            m.pop(key, None)

    events, pos_error_usd, fault_notes = _normalize_position_events(
        ledger,
        active_txs,
        excluded_keys,
        start_date,
        end_date,
        exclude_broad_index=exclude_broad_index,
    )

    by_ticker: defaultdict[str, _TickerAgg] = defaultdict(_new_ticker_agg)
    for ev in events:
        b = by_ticker[ev.ticker]
        if b["name"] is None:
            b["name"] = key_names.get(ev.ticker)
        if ev.capital_flow > 0:
            b["buys"].append((ev.date, ev.capital_flow))
        elif ev.capital_flow < 0:
            b["sells"].append((ev.date, -ev.capital_flow))
    for qmap in (qty_at_start, qty_at_end):
        for k, q in qmap.items():
            if q != 0 and k not in by_ticker:
                by_ticker[k] = {"name": key_names.get(k), "buys": [], "sells": []}

    all_tickers = sorted(by_ticker)
    if not all_tickers:
        return _unavailable_result(
            start_date,
            end_date,
            [_NO_INVESTED_POSITION_CAPITAL],
            excluded_positions=excluded_positions,
        )

    def _close_on(key: str, on_date: date) -> Decimal | None:
        return (
            prices.close_for_key(key, on_date, max_age_days=_MAX_ASOF_PRICE_AGE_DAYS)[0]
            if prices
            else None
        )

    v_start_by_ticker: dict[str, Decimal] = {}
    v_end_by_ticker: dict[str, Decimal] = {}
    prices_start: dict[str, Decimal | None] = {}
    prices_end: dict[str, Decimal | None] = {}
    for k in all_tickers:
        opt = ledger.is_option_key.get(k, False)
        p_s, p_e = _close_on(k, start_date), _close_on(k, end_date)
        prices_start[k], prices_end[k] = p_s, p_e
        q_s, q_e = qty_at_start.get(k, _ZERO), qty_at_end.get(k, _ZERO)
        v_start_by_ticker[k] = (
            _ZERO
            if q_s == 0
            else (
                val_at_start.get(k, q_s * p_s if p_s is not None else _ZERO)
                if opt
                else (q_s * p_s if p_s is not None else val_at_start.get(k, _ZERO))
            )
        )
        v_end_by_ticker[k] = (
            _ZERO
            if q_e == 0
            else (
                val_at_end.get(k, q_e * p_e if p_e is not None else _ZERO)
                if opt
                else (q_e * p_e if p_e is not None else val_at_end.get(k, _ZERO))
            )
        )

    policy_weights = load_policy_weights(session) if include_counterfactuals else {}
    has_policy = bool(policy_weights)
    needed_bench: set[str] = {"SPY"} | (
        {"QQQ", *policy_weights} if include_counterfactuals else set()
    )
    bench_closes = _benchmarks_closes_with_lookback(
        session, needed_bench, start_date, end_date, total_return=False
    )
    spy_sorted = SortedPriceSeries.from_mapping(bench_closes.get("SPY", {}))
    qqq_sorted = (
        SortedPriceSeries.from_mapping(bench_closes.get("QQQ", {}))
        if include_counterfactuals
        else None
    )
    policy_closes = {t: bench_closes.get(t, {}) for t in policy_weights} if has_policy else {}
    spy_start, spy_end = (
        _last_known_price(spy_sorted, start_date),
        _last_known_price(spy_sorted, end_date),
    )
    qqq_start = _last_known_price(qqq_sorted, start_date) if qqq_sorted is not None else None
    qqq_end = _last_known_price(qqq_sorted, end_date) if qqq_sorted is not None else None
    spy_avail = _benchmark_has_positive_coverage(spy_sorted, start_date, end_date)
    qqq_avail = qqq_sorted is not None and _benchmark_has_positive_coverage(
        qqq_sorted, start_date, end_date
    )
    policy_avail = has_policy and _policy_benchmark_available(
        policy_weights, policy_closes, start_date, end_date
    )

    if not spy_avail or spy_start is None or spy_end is None:
        return _unavailable_result(
            start_date,
            end_date,
            [_PRIMARY_BENCHMARK_PRICE_UNAVAILABLE],
            excluded_positions=excluded_positions,
            has_policy=has_policy,
        )

    # Single < 0.1% of assets dollar error budget.
    pos_unbounded = False
    endpoint_fault_kinds = {
        "unrefreshed_account",
        "unpriced_holding",
        "non_usd_holding",
        "option_sign_mismatch",
        "missing_account_history",
    }
    for aid in sorted(accts):
        for bday in (start_date, end_date):
            acct_day = ledger.day(aid, bday)
            if acct_day is None:
                pos_unbounded = True
                continue
            if acct_day.unbounded:
                pos_unbounded = True
            for flt in acct_day.faults:
                if flt.kind in endpoint_fault_kinds:
                    pos_error_usd += flt.amount_usd
                    fault_notes.append(flt.detail)

    ev_qty: dict[str, Decimal] = defaultdict(lambda: _ZERO)
    for ev in events:
        ev_qty[ev.ticker] += ev.quantity_delta
    for k in all_tickers:
        q_s, q_e = qty_at_start.get(k, _ZERO), qty_at_end.get(k, _ZERO)
        dq = q_e - (q_s + ev_qty.get(k, _ZERO))
        if abs(dq) <= Decimal("0.0001"):
            continue
        unit_px = prices_end.get(k) or prices_start.get(k)
        if unit_px is None:
            if q_e != 0 and k in val_at_end:
                unit_px = abs(val_at_end[k] / q_e)
            elif q_s != 0 and k in val_at_start:
                unit_px = abs(val_at_start[k] / q_s)
        if unit_px is not None:
            err = abs(dq * unit_px)
            if err > Decimal("1"):
                pos_error_usd += err
                fault_notes.append(
                    f"Position {k} {start_date.isoformat()}..{end_date.isoformat()}: unexplained quantity change worth {_fmt_usd(err)}."
                )
        else:
            pos_unbounded = True
            fault_notes.append(
                f"Position {k} {start_date.isoformat()}..{end_date.isoformat()}: unexplained quantity change with no price evidence."
            )

    opening_cap = sum((v.quantize(Decimal("0.01")) for v in v_start_by_ticker.values()), _ZERO)
    ending_cap = sum((v.quantize(Decimal("0.01")) for v in v_end_by_ticker.values()), _ZERO)
    assets_usd = max(assessment.assets_usd, abs(opening_cap), abs(ending_cap))
    err_pct = (pos_error_usd / assets_usd) * Decimal(100) if assets_usd > 0 else None
    within_budget = not pos_unbounded and (
        (assets_usd > 0 and pos_error_usd < FAULT_TOLERANCE_SHARE * assets_usd)
        or (assets_usd == 0 and pos_error_usd == 0)
    )
    dedup_notes = list(dict.fromkeys(fault_notes))

    daily_cf: dict[date, Decimal] = defaultdict(lambda: _ZERO)
    for ev in events:
        if ev.capital_flow != 0:
            daily_cf[ev.date] += ev.capital_flow

    window_days = [start_date + timedelta(days=o) for o in range((end_date - start_date).days + 1)]
    series = _build_daily_series(
        ledger=ledger,
        window_days=window_days,
        included_keys=set(all_tickers),
        daily_cf=daily_cf,
        opening_capital=opening_cap,
        spy_sorted=spy_sorted,
        spy_start=spy_start,
        qqq_sorted=qqq_sorted if qqq_avail else None,
        qqq_start=qqq_start if qqq_avail else None,
        policy_weights=policy_weights if policy_avail else None,
        policy_closes=policy_closes if policy_avail else None,
        include_counterfactuals=include_counterfactuals,
    )

    reason_codes: list[str] = [] if within_budget else [LEDGER_ERROR_BUDGET_EXCEEDED]
    daily_pos_cf = {pt.date: pt.position_cashflow for pt in series}
    denom = _matched_return_denominator(
        start_date=start_date, end_date=end_date, v_start=opening_cap, daily_cashflow=daily_pos_cf
    )
    if denom is None:
        reason_codes.append(_NO_INVESTED_POSITION_CAPITAL)
    elif not _dietz_denominators_are_positive(
        [pt.date for pt in series], daily_pos_cf, opening_cap
    ):
        reason_codes.append(_NONPOSITIVE_DIETZ_DENOMINATOR)

    reason_codes = sorted(set(reason_codes))
    avail = not reason_codes

    if not include_counterfactuals:
        return PositionAlphaResult(
            methodology="position_alpha.split_normalized_price_trade_modified_dietz",
            methodology_version="4",
            excluded_positions=excluded_positions,
            start_date=start_date,
            end_date=end_date,
            calculation_status="available" if avail else "unavailable",
            calculation_reason_codes=reason_codes,
            rows=[],
            total_actual_pl=None,
            total_spy_pl=None,
            total_qqq_pl=None,
            total_policy_pl=None,
            total_alpha=None,
            total_alpha_vs_qqq=None,
            total_alpha_vs_policy=None,
            series=series if avail else [],
            v_start=opening_cap.quantize(Decimal("0.01")),
            v_end=ending_cap.quantize(Decimal("0.01")),
            has_policy=False,
            error_usd=pos_error_usd,
            error_pct_of_assets=err_pct,
            notes=dedup_notes,
        )

    def gated(val: Decimal, ok: bool = True) -> Decimal | None:
        return val.quantize(Decimal("0.01")) if avail and ok else None

    policy_idx = _BasketIndex(policy_weights, policy_closes) if policy_avail else None
    rows: list[PositionAlphaRow] = []
    tot_act = tot_spy = tot_qqq = tot_pol = _ZERO

    for k in all_tickers:
        b = by_ticker[k]
        v_s, v_e = v_start_by_ticker[k], v_end_by_ticker[k]
        bought = sum((a for _, a in b["buys"]), _ZERO)
        sold = sum((a for _, a in b["sells"]), _ZERO)
        if v_s == 0 and v_e == 0 and bought == 0 and sold == 0:
            continue
        act_pl = v_e + sold - bought - v_s
        spy_pl = _counterfactual_pl(
            v_s, b["buys"], b["sells"], spy_sorted, spy_start, spy_end, bought, sold
        )
        qqq_pl = (
            _counterfactual_pl(
                v_s, b["buys"], b["sells"], qqq_sorted, qqq_start, qqq_end, bought, sold
            )
            if qqq_avail
            and qqq_sorted is not None
            and qqq_start is not None
            and qqq_end is not None
            else _ZERO
        )
        pol_pl = (
            _policy_counterfactual_pl(
                v_s, b["buys"], b["sells"], start_date, end_date, bought, sold, policy_idx
            )
            if policy_avail and policy_idx is not None
            else _ZERO
        )
        q_s, q_e = qty_at_start.get(k, _ZERO), qty_at_end.get(k, _ZERO)
        inc = (q_s != 0 and prices_start.get(k) is None) or (q_e != 0 and prices_end.get(k) is None)
        rows.append(
            PositionAlphaRow(
                ticker=k,
                name=b["name"],
                value_at_start=v_s.quantize(Decimal("0.01")),
                bought_in_window=bought.quantize(Decimal("0.01")),
                sold_in_window=sold.quantize(Decimal("0.01")),
                value_at_end=v_e.quantize(Decimal("0.01")),
                actual_pl=gated(act_pl),
                spy_counterfactual_pl=gated(spy_pl),
                qqq_counterfactual_pl=gated(qqq_pl, qqq_avail),
                policy_counterfactual_pl=gated(pol_pl, policy_avail),
                alpha=gated(act_pl - spy_pl),
                alpha_vs_qqq=gated(act_pl - qqq_pl, qqq_avail),
                alpha_vs_policy=gated(act_pl - pol_pl, policy_avail),
                incomplete=inc,
            )
        )
        tot_act += act_pl
        tot_spy += spy_pl
        tot_qqq += qqq_pl
        tot_pol += pol_pl

    rows.sort(key=lambda r: (r.alpha is None, r.alpha or _ZERO, r.ticker))
    agg_v_start = sum((r.value_at_start for r in rows), _ZERO)
    agg_v_end = sum((r.value_at_end for r in rows), _ZERO)

    if not avail:
        matched = PositionMatchedReturns()
        null_upd = {
            "spy_counterfactual_value": None,
            "qqq_counterfactual_value": None,
            "policy_counterfactual_value": None,
            "portfolio_return_pct": None,
            "spy_return_pct": None,
            "qqq_return_pct": None,
            "policy_return_pct": None,
        }
        series = [pt.model_copy(update=null_upd) for pt in series]
    else:
        matched = _matched_return_summary(
            start_date=start_date,
            end_date=end_date,
            v_start=agg_v_start,
            daily_cashflow=daily_pos_cf,
            actual_pl=tot_act,
            spy_pl=tot_spy,
            qqq_pl=tot_qqq if qqq_avail else None,
            policy_pl=tot_pol if policy_avail else None,
        )
        series = _attach_matched_return_series(
            series, v_start=agg_v_start, include_qqq=qqq_avail, include_policy=policy_avail
        )

    return PositionAlphaResult(
        methodology="position_alpha.split_normalized_price_trade_modified_dietz",
        methodology_version="4",
        excluded_positions=excluded_positions,
        start_date=start_date,
        end_date=end_date,
        calculation_status="available" if avail else "unavailable",
        calculation_reason_codes=reason_codes,
        rows=rows,
        total_actual_pl=gated(tot_act),
        total_spy_pl=gated(tot_spy),
        total_qqq_pl=gated(tot_qqq, qqq_avail),
        total_policy_pl=gated(tot_pol, policy_avail),
        total_alpha=gated(tot_act - tot_spy),
        total_alpha_vs_qqq=gated(tot_act - tot_qqq, qqq_avail),
        total_alpha_vs_policy=gated(tot_act - tot_pol, policy_avail),
        series=series,
        v_start=agg_v_start.quantize(Decimal("0.01")),
        v_end=agg_v_end.quantize(Decimal("0.01")),
        has_policy=has_policy,
        matched_returns=matched,
        error_usd=pos_error_usd,
        error_pct_of_assets=err_pct,
        notes=dedup_notes,
    )


def _build_daily_series(
    *,
    ledger: AccountLedger,
    window_days: list[date],
    included_keys: set[str],
    daily_cf: dict[date, Decimal],
    opening_capital: Decimal,
    spy_sorted: SortedPriceSeries,
    spy_start: Decimal,
    qqq_sorted: SortedPriceSeries | None,
    qqq_start: Decimal | None,
    policy_weights: dict[str, Decimal] | None,
    policy_closes: dict[str, dict[date, Decimal]] | None,
    include_counterfactuals: bool,
) -> list[PositionAlphaTimePoint]:
    spy_sh = opening_capital / spy_start if include_counterfactuals and spy_start > 0 else _ZERO
    qqq_sh = (
        opening_capital / qqq_start
        if include_counterfactuals and qqq_sorted is not None and qqq_start and qqq_start > 0
        else None
    )
    pol_idx = (
        _BasketIndex(policy_weights, policy_closes)
        if include_counterfactuals and policy_weights and policy_closes
        else None
    )
    pol_p0 = pol_idx.price_on(window_days[0]) if pol_idx else None
    pol_sh = (
        opening_capital / pol_p0
        if pol_idx is not None and pol_p0 is not None and pol_p0 > 0
        else None
    )

    points: list[PositionAlphaTimePoint] = []
    for idx, day in enumerate(window_days):
        _, val_d = ledger.daily_positions(day)
        port_val = sum((v for k, v in val_d.items() if k in included_keys), _ZERO)
        cf = daily_cf.get(day, _ZERO) if idx > 0 else _ZERO
        spy_val = qqq_val = pol_val = None
        if include_counterfactuals:
            if (spy_px := _last_known_price(spy_sorted, day)) is not None and spy_px > 0:
                spy_sh += cf / spy_px if cf != 0 else _ZERO
                spy_val = (spy_sh * spy_px).quantize(Decimal("0.01"))
            if (
                qqq_sh is not None
                and qqq_sorted is not None
                and (qqq_px := _last_known_price(qqq_sorted, day)) is not None
                and qqq_px > 0
            ):
                qqq_sh += cf / qqq_px if cf != 0 else _ZERO
                qqq_val = (qqq_sh * qqq_px).quantize(Decimal("0.01"))
            if (
                pol_sh is not None
                and pol_idx is not None
                and (pol_px := pol_idx.price_on(day)) is not None
                and pol_px > 0
            ):
                pol_sh += cf / pol_px if cf != 0 else _ZERO
                pol_val = (pol_sh * pol_px).quantize(Decimal("0.01"))
        points.append(
            PositionAlphaTimePoint(
                date=day,
                portfolio_value=port_val.quantize(Decimal("0.01")),
                spy_counterfactual_value=spy_val,
                qqq_counterfactual_value=qqq_val,
                policy_counterfactual_value=pol_val,
                position_cashflow=cf.quantize(Decimal("0.01")),
            )
        )
    return points


class _BasketIndex:
    """Synthetic price index for a fixed-weight policy basket."""

    def __init__(
        self, weights: dict[str, Decimal], closes_by_ticker: dict[str, dict[date, Decimal]]
    ) -> None:
        self._weights = weights
        self._series = {t: SortedPriceSeries.from_mapping(c) for t, c in closes_by_ticker.items()}

    def price_on(self, on_date: date) -> Decimal | None:
        total = total_w = _ZERO
        for ticker, weight in self._weights.items():
            if weight <= 0:
                continue
            s = self._series.get(ticker)
            px = _last_known_price(s, on_date) if s is not None else None
            if px is None or px <= 0:
                return None
            total += weight * px
            total_w += weight
        return total / total_w if total_w > 0 else None


def _counterfactual_pl(
    v_start: Decimal,
    buys: list[tuple[date, Decimal]],
    sells: list[tuple[date, Decimal]],
    bench_sorted: SortedPriceSeries,
    bench_start: Decimal,
    bench_end: Decimal,
    bought_sum: Decimal,
    sold_sum: Decimal,
) -> Decimal:
    if bench_start <= 0:
        return _ZERO
    shares = v_start / bench_start
    for b_date, b_amt in buys:
        if (px := _last_known_price(bench_sorted, b_date)) is not None and px > 0:
            shares += b_amt / px
    for s_date, s_amt in sells:
        if (px := _last_known_price(bench_sorted, s_date)) is not None and px > 0:
            shares -= s_amt / px
    return (shares * bench_end) + sold_sum - bought_sum - v_start


def _policy_counterfactual_pl(
    v_start: Decimal,
    buys: list[tuple[date, Decimal]],
    sells: list[tuple[date, Decimal]],
    start_date: date,
    end_date: date,
    bought_sum: Decimal,
    sold_sum: Decimal,
    basket_index: _BasketIndex,
) -> Decimal:
    p_start, p_end = basket_index.price_on(start_date), basket_index.price_on(end_date)
    if p_start is None or p_end is None or p_start <= 0:
        return _ZERO
    shares = v_start / p_start
    for b_date, b_amt in buys:
        if (px := basket_index.price_on(b_date)) is not None and px > 0:
            shares += b_amt / px
    for s_date, s_amt in sells:
        if (px := basket_index.price_on(s_date)) is not None and px > 0:
            shares -= s_amt / px
    return (shares * p_end) + sold_sum - bought_sum - v_start


def _matched_return_denominator(
    *, start_date: date, end_date: date, v_start: Decimal, daily_cashflow: dict[date, Decimal]
) -> Decimal | None:
    if end_date <= start_date:
        return None
    denom = modified_dietz_denominator_at(start_date, end_date, daily_cashflow, v_start)
    return denom if denom > 0 else None


def _dietz_denominators_are_positive(
    sorted_dates: list[date], daily_cashflow: dict[date, Decimal], base_value: Decimal
) -> bool:
    if not sorted_dates or base_value < 0:
        return False
    start_date = sorted_dates[0]
    if base_value == 0 and not any(c > 0 for d, c in daily_cashflow.items() if d > start_date):
        return False
    return (
        modified_dietz_denominator_at(start_date, sorted_dates[-1], daily_cashflow, base_value) > 0
    )


def _matched_return_summary(
    *,
    start_date: date,
    end_date: date,
    v_start: Decimal,
    daily_cashflow: dict[date, Decimal],
    actual_pl: Decimal,
    spy_pl: Decimal,
    qqq_pl: Decimal | None,
    policy_pl: Decimal | None,
) -> PositionMatchedReturns:
    denom = _matched_return_denominator(
        start_date=start_date, end_date=end_date, v_start=v_start, daily_cashflow=daily_cashflow
    )
    if denom is None:
        return PositionMatchedReturns()
    unit = Decimal("0.0001")

    def pct(pl: Decimal | None) -> Decimal | None:
        return None if pl is None else (pl / denom * Decimal(100)).quantize(unit)

    return PositionMatchedReturns(
        dietz_denominator=denom.quantize(Decimal("0.01")),
        portfolio_return_pct=pct(actual_pl),
        spy_return_pct=pct(spy_pl),
        qqq_return_pct=pct(qqq_pl),
        policy_return_pct=pct(policy_pl),
        alpha_vs_spy_pct=pct(actual_pl - spy_pl),
        alpha_vs_qqq_pct=pct(actual_pl - qqq_pl) if qqq_pl is not None else None,
        alpha_vs_policy_pct=pct(actual_pl - policy_pl) if policy_pl is not None else None,
    )


def _attach_matched_return_series(
    series: list[PositionAlphaTimePoint],
    *,
    v_start: Decimal,
    include_qqq: bool,
    include_policy: bool,
) -> list[PositionAlphaTimePoint]:
    if not series:
        return series
    start_date = series[0].date
    daily_cf = {pt.date: pt.position_cashflow for pt in series if pt.position_cashflow != 0}
    unit = Decimal("0.0001")
    out: list[PositionAlphaTimePoint] = []
    cum_cf = _ZERO
    for idx, pt in enumerate(series):
        if idx == 0:
            z = Decimal("0.0000")
            upd = {
                "portfolio_return_pct": z,
                "spy_return_pct": z,
                "qqq_return_pct": z if include_qqq else None,
                "policy_return_pct": z if include_policy else None,
            }
            out.append(pt.model_copy(update=upd))
            continue
        cum_cf += pt.position_cashflow
        denom = modified_dietz_denominator_at(start_date, pt.date, daily_cf, v_start)

        def _ret(v: Decimal | None, d: Decimal = denom, cf: Decimal = cum_cf) -> Decimal | None:
            return (
                None
                if v is None or d <= 0
                else (((v - v_start - cf) / d) * Decimal(100)).quantize(unit)
            )

        out.append(
            pt.model_copy(
                update={
                    "portfolio_return_pct": _ret(pt.portfolio_value),
                    "spy_return_pct": _ret(pt.spy_counterfactual_value),
                    "qqq_return_pct": _ret(pt.qqq_counterfactual_value) if include_qqq else None,
                    "policy_return_pct": _ret(pt.policy_counterfactual_value)
                    if include_policy
                    else None,
                }
            )
        )
    return out


# ---- Shared helpers used by brinson.py and exit_quality.py -----------------


def _last_known_price(
    series: SortedPriceSeries | dict[date, Decimal] | None, target_date: date
) -> Decimal | None:
    if series is None:
        return None
    if isinstance(series, SortedPriceSeries):
        return series.last_known_on_or_before(target_date)
    return SortedPriceSeries.from_mapping(series).last_known_on_or_before(target_date)


def _benchmarks_closes_with_lookback(
    session: Session,
    symbols: set[str],
    start_date: date,
    end_date: date,
    *,
    total_return: bool = False,
) -> dict[str, dict[date, Decimal]]:
    if not symbols:
        return {}
    col = Benchmark.total_return_close if total_return else Benchmark.close
    rows = session.execute(
        select(Benchmark.symbol, Benchmark.date, col, Benchmark.close).where(
            Benchmark.symbol.in_(symbols),
            Benchmark.date.between(start_date - timedelta(days=14), end_date),
        )
    ).all()
    out: dict[str, dict[date, Decimal]] = defaultdict(dict)
    for sym, bdate, primary, raw in rows:
        val = primary if primary is not None else raw
        if val is not None:
            out[sym][bdate] = Decimal(val)
    return dict(out)


def _benchmark_has_positive_coverage(
    series: SortedPriceSeries, start_date: date, end_date: date
) -> bool:
    p0, p1 = _last_known_price(series, start_date), _last_known_price(series, end_date)
    return p0 is not None and p0 > 0 and p1 is not None and p1 > 0


def _policy_benchmark_available(
    weights: dict[str, Decimal],
    closes_by_ticker: dict[str, dict[date, Decimal]],
    start_date: date,
    end_date: date,
) -> bool:
    if not weights:
        return False
    return all(
        _benchmark_has_positive_coverage(
            SortedPriceSeries.from_mapping(closes_by_ticker.get(t, {})), start_date, end_date
        )
        for t, w in weights.items()
        if w > 0
    )


def _qty_per_ticker_at_date(  # pyright: ignore[reportUnusedFunction]
    session: Session, target_date: date, account_ids: frozenset[int]
) -> dict[str, Decimal]:
    ledger = build_account_ledger(session, target_date, target_date, account_ids=account_ids)
    return ledger.daily_positions(target_date)[0]


def _price_per_ticker_at_date(  # pyright: ignore[reportUnusedFunction]
    session: Session, tickers: list[str], target_date: date, *, require_position_basis: bool = False
) -> dict[str, Decimal]:
    if not tickers:
        return {}
    norm_keys = {t.strip().upper() for t in tickers if t and t.strip()}
    sid_to_key: dict[int, str] = {}
    for sid, raw_t in session.execute(
        select(Security.security_id, Security.ticker).where(Security.ticker.is_not(None))
    ).all():
        norm = (raw_t or "").strip().upper()
        if norm in norm_keys:
            sid_to_key[sid] = norm
    if not sid_to_key:
        return {}
    q_low = target_date - timedelta(days=_MAX_ASOF_PRICE_AGE_DAYS)
    pools: list[bool] = [True] if require_position_basis else [True, False]
    out: dict[str, Decimal] = {}
    for elig_only in pools:
        stmt = select(Price.security_id, Price.date, Price.close).where(
            Price.security_id.in_(sid_to_key),
            Price.close > 0,
            Price.date.between(q_low, target_date),
        )
        if elig_only:
            stmt = stmt.where(Price.position_price_trade_eligibility_clause())
        best: dict[str, tuple[date, Decimal]] = {}
        for sid, pdate, close in session.execute(stmt):
            k = sid_to_key[sid]
            if k not in out and (k not in best or pdate > best[k][0]):
                best[k] = (pdate, Decimal(close))
        for k, (_, c) in best.items():
            out[k] = c
    return out

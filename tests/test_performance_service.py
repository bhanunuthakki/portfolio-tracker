"""Unit + integration tests for services/performance.py and services/account_ledger.py."""

from __future__ import annotations

from datetime import UTC, date, datetime, timedelta
from decimal import Decimal

import pytest
from factories import (
    benchmark_rows,
    holding,
    label_carrying,
    transaction,
    yfinance_split_adjusted_price,
)

from portfolio_tracker.models import (
    Account,
    Benchmark,
    CashFlowSourceAttestation,
    InvestmentTransaction,
    Item,
    PolicyWeight,
    PortfolioValueDaily,
    Security,
)
from portfolio_tracker.services import performance as performance_service
from portfolio_tracker.services.account_ledger import (
    LEDGER_ERROR_BUDGET_EXCEEDED,
    assess_portfolio_window,
    build_account_ledger,
    transaction_cash_delta,
    transaction_quantity_delta,
)
from portfolio_tracker.services.cashflow_source_coverage import canonical_source_event_set_sha256
from portfolio_tracker.services.external_flow_ledger import (
    classify_transaction_cashflow,
    is_transfer_shaped_fee,
)
from portfolio_tracker.services.market_day import benchmark_source_date
from portfolio_tracker.services.performance import (
    _benchmark_price_point,
    _money_flow_matched_value,
    _policy_matched_value,
    compute_performance_series,
    modified_dietz_series,
)


def _tx(
    tx_type: str,
    *,
    quantity: Decimal = Decimal(0),
    amount: Decimal = Decimal(0),
    subtype: str | None = None,
    security_id: int | None = None,
    name: str | None = None,
) -> InvestmentTransaction:
    return InvestmentTransaction(
        plaid_investment_transaction_id="tx-unit",
        type=tx_type,
        quantity=quantity,
        amount=amount,
        subtype=subtype,
        security_id=security_id,
        name=name,
    )


def _approve_source_coverage(
    session,
    account: Account,
    start: date,
    end: date,
    *,
    broker_archive_coverage: str = "provider_asserted",
) -> CashFlowSourceAttestation:
    attestation = CashFlowSourceAttestation(
        attestation_key=f"synthetic-performance-{account.account_id}-{start}-{end}",
        account_id=account.account_id,
        coverage_start=start + timedelta(days=1),
        coverage_end=end,
        source_type="provider_export",
        source_reference=f"synthetic:{account.account_id}",
        source_sha256="a" * 64,
        captured_at=datetime(2026, 1, 1, tzinfo=UTC),
        approved_at=datetime(2026, 1, 1, tzinfo=UTC),
        methodology_version="1",
        account_identity_sha256="b" * 64,
        account_mapping_basis="owner_confirmed",
        account_mapping_confidence="exact",
        source_format="synthetic",
        parser_version="test-v1",
        source_timezone="UTC",
        source_row_count=0,
        cashflow_candidate_count=0,
        source_event_set_sha256=canonical_source_event_set_sha256(()),
        manifest_sha256="c" * 64,
        broker_archive_coverage=broker_archive_coverage,
    )
    session.add(attestation)
    return attestation


def _weekday_benchmarks(
    start: date,
    end: date,
    symbols: tuple[str, ...] = ("SPY", "QQQ"),
    close_fn=lambda d: Decimal(100),
) -> list[Benchmark]:
    lo = start - timedelta(days=5)
    rows: list[Benchmark] = []
    cur = lo
    while cur <= end:
        if cur.weekday() < 5:
            val = close_fn(cur)
            for sym in symbols:
                rows.append(Benchmark(symbol=sym, date=cur, close=val, total_return_close=val))
        cur += timedelta(days=1)
    return rows


# --- Modified Dietz & cash-flow-matched benchmark books ---------------------


def test_modified_dietz_no_cashflow():
    d0, d10 = date(2025, 1, 1), date(2025, 1, 11)
    out = modified_dietz_series(
        [d0, d10], {d0: Decimal(1000), d10: Decimal(1100)}, {}, Decimal(1000)
    )
    assert out[d0] == Decimal(0)
    assert out[d10] == Decimal(10)


def test_modified_dietz_weights_midwindow_cashflow():
    d0, mid, d10 = date(2025, 1, 1), date(2025, 1, 6), date(2025, 1, 11)
    out = modified_dietz_series(
        [d0, d10], {d0: Decimal(1000), d10: Decimal(1600)}, {mid: Decimal(500)}, Decimal(1000)
    )
    assert out[d10] == Decimal(8)


def test_modified_dietz_nonpositive_denominator_is_zero():
    d0, d10 = date(2025, 1, 1), date(2025, 1, 11)
    out = modified_dietz_series([d0, d10], {d0: Decimal(100), d10: Decimal(200)}, {}, Decimal(0))
    assert out[d10] == Decimal(0)


def _policy_book(
    dates: list[date], v_start: Decimal, flows: dict[date, Decimal], closes: dict[date, Decimal]
) -> dict[date, Decimal]:
    return _policy_matched_value(dates, v_start, flows, {"SPY": closes}, {"SPY": Decimal(1)})


_MATCHED_BOOKS = pytest.mark.parametrize(
    "matched_value", [_money_flow_matched_value, _policy_book], ids=["money_flow", "policy"]
)


@_MATCHED_BOOKS
def test_matched_value_does_not_double_count_start_date_cashflow(matched_value):
    d0, d10 = date(2025, 1, 2), date(2025, 1, 10)
    out = matched_value(
        [d0, d10], Decimal(1000), {d0: Decimal(1000)}, {d0: Decimal(100), d10: Decimal(110)}
    )
    assert out[d0] == Decimal(1000)
    assert out[d10] == Decimal(1100)


def test_money_flow_match_rejects_stale_benchmark_endpoint():
    start, end = date(2025, 1, 1), date(2025, 6, 1)
    assert _money_flow_matched_value([start, end], Decimal(1000), {}, {start: Decimal(100)}) == {}


@_MATCHED_BOOKS
def test_matched_value_invests_flow_between_observation_dates(matched_value):
    start, flow_date, end = date(2025, 1, 2), date(2025, 1, 6), date(2025, 1, 10)
    out = matched_value(
        [start, end],
        Decimal(1000),
        {flow_date: Decimal(550)},
        {start: Decimal(100), flow_date: Decimal(110), end: Decimal(121)},
    )
    assert out[end] == Decimal(1815)


@_MATCHED_BOOKS
def test_matched_value_excludes_start_flow_and_includes_end_flow(matched_value):
    start, end = date(2025, 1, 2), date(2025, 1, 3)
    out = matched_value(
        [start, end],
        Decimal(1000),
        {start: Decimal(500), end: Decimal(-200)},
        {start: Decimal(100), end: Decimal(120)},
    )
    assert out[start] == Decimal(1000)
    assert out[end] == Decimal(1000)


def test_benchmark_resolution_uses_prior_close_for_known_market_holiday():
    # MLK Day 2025-01-20 resolves to Friday 2025-01-17.
    holiday = date(2025, 1, 20)
    friday = date(2025, 1, 17)
    assert benchmark_source_date(holiday) == friday
    assert _benchmark_price_point({friday: Decimal(100)}, holiday) == (friday, Decimal(100))


def test_benchmark_resolution_ignores_erroneous_non_session_row():
    saturday = date(2025, 1, 18)
    friday = date(2025, 1, 17)
    series = {friday: Decimal(100), saturday: Decimal(999)}
    assert _benchmark_price_point(series, saturday) == (friday, Decimal(100))


# --- Transaction quantity & cash delta sign rules ---------------------------


def test_forward_quantity_buy_and_sell_use_type_not_sign():
    assert transaction_quantity_delta(_tx("buy", quantity=Decimal(30))) == Decimal(30)
    assert transaction_quantity_delta(_tx("sell", quantity=Decimal(30))) == Decimal(-30)


def test_forward_quantity_transfer_uses_signed_quantity():
    assert transaction_quantity_delta(_tx("transfer", quantity=Decimal(-10))) == Decimal(-10)
    assert transaction_quantity_delta(_tx("transfer", quantity=Decimal(10))) == Decimal(10)


def test_forward_quantity_share_moving_cash_subtypes():
    assert transaction_quantity_delta(
        _tx("cash", quantity=Decimal(-5), subtype="external_asset_transfer_out")
    ) == Decimal(-5)
    assert transaction_quantity_delta(_tx("cash", quantity=Decimal(2), subtype="rei")) == Decimal(2)


def test_forward_quantity_drip_transfer_uses_described_share_count():
    drip = _tx(
        "transfer",
        quantity=Decimal(1),
        amount=Decimal("252.62"),
        name="transfer - Dividend reinvestment purchase of 0.935664 shares of VTI",
    )
    assert transaction_quantity_delta(drip) == Decimal("0.935664")
    plain = _tx("transfer", quantity=Decimal(3), name="transfer - ACATS in")
    assert transaction_quantity_delta(plain) == Decimal(3)


def test_forward_quantity_no_position_effect_returns_none():
    assert transaction_quantity_delta(_tx("buy", quantity=Decimal(0))) is None
    assert transaction_quantity_delta(_tx("fee", quantity=Decimal(1))) is None
    assert transaction_quantity_delta(_tx("cash", quantity=Decimal(7), subtype="deposit")) is None


def test_forward_cash_delta_buy_sell_use_magnitude():
    assert transaction_cash_delta(_tx("buy", amount=Decimal(500)), frozenset()) == Decimal(-500)
    assert transaction_cash_delta(_tx("sell", amount=Decimal(500)), frozenset()) == Decimal(500)


def test_forward_cash_delta_fee_skipped_for_cash_equivalent():
    fee = _tx("fee", amount=Decimal(10), security_id=1)
    assert transaction_cash_delta(fee, frozenset()) == Decimal(-10)
    assert transaction_cash_delta(fee, frozenset({1})) == Decimal(0)


def test_forward_cash_delta_internal_dividend_credit():
    assert transaction_cash_delta(
        _tx("cash", amount=Decimal(20), subtype="dividend"), frozenset()
    ) == Decimal(20)


def test_forward_cash_delta_share_moving_is_cash_neutral():
    assert transaction_cash_delta(
        _tx("cash", amount=Decimal(0), subtype="external_asset_transfer_in"), frozenset()
    ) == Decimal(0)


def test_forward_cash_delta_external_flows_and_promo_rewards():
    assert transaction_cash_delta(
        _tx("cash", amount=Decimal(1000), subtype="deposit"), frozenset()
    ) == Decimal(1000)
    assert transaction_cash_delta(
        _tx("cash", amount=Decimal(200), subtype="withdrawal"), frozenset()
    ) == Decimal(-200)
    for name in ("ACAT Reimbursement", "Account Promo Reward"):
        tx = _tx("cash", amount=Decimal(100), subtype="withdrawal", name=name)
        dec = classify_transaction_cashflow(tx.type, tx.subtype, Decimal(tx.amount), name=tx.name)
        assert dec is not None and dec.classification == "external_in"
        assert transaction_cash_delta(tx, frozenset()) == Decimal(100)


def test_transfer_shaped_fee_is_cash_neutral():
    assert is_transfer_shaped_fee("transfer - External Asset Transfer Out") is True
    fee = _tx("fee", amount=Decimal(100), name="transfer - External Asset Transfer Out")
    assert transaction_cash_delta(fee, frozenset()) == Decimal(0)


# --- End-to-end compute_performance_series & equation receipt ---------------


def _seed_basic_account(session, name: str = "Taxable") -> tuple[Account, Security, Security]:
    item = Item(
        source="plaid", plaid_item_id=f"itm-{name}", institution_name="Brk", is_data_active=True
    )
    session.add(item)
    session.flush()
    acct = Account(item_id=item.item_id, plaid_account_id=f"a-{name}", name=name, type="investment")
    stk = Security(plaid_security_id=f"s-stk-{name}", ticker="AAA", type="equity")
    usd = Security(
        plaid_security_id=f"s-usd-{name}", ticker="CUR:USD", type="cash", is_cash_equivalent=True
    )
    session.add_all([acct, stk, usd])
    session.flush()
    return acct, stk, usd


def test_performance_series_uses_one_period_cashflow_set_and_receipt(session):
    start, flow_date, end = date(2025, 1, 2), date(2025, 1, 6), date(2025, 1, 10)
    acct, stk, usd = _seed_basic_account(session, "receipt")
    session.add_all(
        [
            holding(acct, stk, label_carrying(start), 10, institution_value=1000),
            holding(acct, stk, label_carrying(end), 10, institution_value=1100),
            holding(acct, usd, label_carrying(end), 200, institution_value=200),
            transaction("dep-1", acct, flow_date, "cash", subtype="deposit", amount=-200),
            yfinance_split_adjusted_price(stk, start, 100),
            yfinance_split_adjusted_price(stk, end, 110),
            *_weekday_benchmarks(
                start, end, close_fn=lambda d: Decimal(100) if d < end else Decimal(105)
            ),
        ]
    )
    _approve_source_coverage(session, acct, start, end)
    session.commit()

    series = compute_performance_series(session, start, end)
    assert series.calculation_status == "available"
    assert series.reconstruction_certification == "observed_certified"
    assert series.net_external_cashflow_in == Decimal(200)
    assert series.equation_receipt is not None
    assert series.equation_receipt.opening_value == Decimal(1000)
    assert series.equation_receipt.ending_value == Decimal(1300)
    assert series.equation_receipt.investment_gain == Decimal(100)
    assert series.equation_receipt.portfolio_equation_residual == Decimal(0)


def test_performance_series_fails_closed_when_required_benchmark_marks_are_missing(session):
    start, end = date(2025, 1, 2), date(2025, 1, 6)
    acct, stk, _usd = _seed_basic_account(session, "nobench")
    session.add_all(
        [
            holding(acct, stk, label_carrying(start), 10, institution_value=1000),
            holding(acct, stk, label_carrying(end), 10, institution_value=1100),
            yfinance_split_adjusted_price(stk, start, 100),
            yfinance_split_adjusted_price(stk, end, 110),
        ]
    )
    session.commit()

    series = compute_performance_series(session, start, end)
    assert series.calculation_status == "unavailable"
    assert "spy_benchmark_price_unavailable" in series.calculation_reason_codes
    assert "qqq_benchmark_price_unavailable" in series.calculation_reason_codes


def test_performance_series_requires_every_configured_policy_component(session):
    start, end = date(2025, 1, 2), date(2025, 1, 6)
    acct, stk, _usd = _seed_basic_account(session, "pol")
    session.add_all(
        [
            holding(acct, stk, label_carrying(start), 10, institution_value=1000),
            holding(acct, stk, label_carrying(end), 10, institution_value=1100),
            PolicyWeight(ticker="VOO", weight_bps=6000),
            PolicyWeight(ticker="VXUS", weight_bps=4000),
            *_weekday_benchmarks(start, end, symbols=("SPY", "QQQ", "VOO")),
        ]
    )
    session.commit()

    series = compute_performance_series(session, start, end)
    assert series.calculation_status == "unavailable"
    assert "policy_benchmark_price_unavailable" in series.calculation_reason_codes


def test_whole_account_performance_rejects_nonpositive_dietz_denominator(session):
    start, end = date(2025, 1, 2), date(2025, 1, 10)
    acct, stk, usd = _seed_basic_account(session, "negdenom")
    session.add_all(
        [
            holding(acct, stk, label_carrying(start), 1, institution_value=100),
            holding(acct, usd, label_carrying(start), 0, institution_value=0),
            holding(acct, stk, label_carrying(end), 1, institution_value=100),
            holding(acct, usd, label_carrying(end), -200, institution_value=-200),
            transaction("wd-1", acct, date(2025, 1, 3), "cash", subtype="withdrawal", amount=200),
            yfinance_split_adjusted_price(stk, start, 100),
            yfinance_split_adjusted_price(stk, end, 100),
            *_weekday_benchmarks(start, end),
        ]
    )
    session.commit()

    series = compute_performance_series(session, start, end)
    assert series.calculation_status == "unavailable"
    assert "nonpositive_dietz_denominator" in series.calculation_reason_codes


def test_modeled_values_ignore_stale_portfolio_value_daily_cache(session):
    start, end = date(2025, 1, 2), date(2025, 1, 10)
    acct, stk, usd = _seed_basic_account(session, "nocache")
    session.add_all(
        [
            holding(acct, stk, label_carrying(end), 10, institution_value=1000),
            holding(acct, usd, label_carrying(end), 0, institution_value=0),
            transaction(
                "buy-1", acct, date(2025, 1, 6), "buy", security=stk, quantity=5, amount=500
            ),
            transaction("dep-1", acct, date(2025, 1, 6), "cash", subtype="deposit", amount=-500),
            yfinance_split_adjusted_price(stk, start, 100),
            yfinance_split_adjusted_price(stk, end, 100),
            # Deliberately bogus stale cache row must be ignored by account_ledger.
            PortfolioValueDaily(date=start, total_value=Decimal(999999), source="backfill"),
        ]
    )
    session.commit()

    ledger = build_account_ledger(session, start, end)
    assert ledger.portfolio_value(start) == Decimal(500)


def test_unpriceable_holding_exceeding_budget_withholds_performance(session):
    start, end = date(2025, 1, 2), date(2025, 1, 6)
    acct, _stk, _usd = _seed_basic_account(session, "unpriced")
    mystery = Security(plaid_security_id="s-mys", ticker=None, type="equity")
    session.add(mystery)
    session.flush()
    session.add_all(
        [
            holding(
                acct,
                mystery,
                label_carrying(start),
                10,
                institution_value=None,
                institution_price=None,
            ),
            holding(
                acct,
                mystery,
                label_carrying(end),
                10,
                institution_value=None,
                institution_price=None,
            ),
            *_weekday_benchmarks(start, end),
        ]
    )
    session.commit()

    assessment = assess_portfolio_window(session, start, end)
    assert assessment.within_budget is False
    assert assessment.unbounded is True
    series = compute_performance_series(session, start, end)
    assert series.calculation_status == "unavailable"
    assert LEDGER_ERROR_BUDGET_EXCEEDED in series.calculation_reason_codes


def test_whole_account_performance_fails_closed_on_unpriceable_share_transfer(client, session):
    start, end = date(2025, 1, 2), date(2025, 1, 10)
    acct, stk, _usd = _seed_basic_account(session, "unpriced-xfer")
    session.add_all(
        [
            holding(acct, stk, label_carrying(start), 0, institution_value=0),
            holding(acct, stk, label_carrying(end), 10, institution_value=1000),
            transaction(
                "xfer-1",
                acct,
                date(2025, 1, 6),
                "transfer",
                subtype="transfer",
                security=stk,
                quantity=10,
                amount=0,
            ),
            *_weekday_benchmarks(start, end),
        ]
    )
    session.commit()

    resp = client.get(
        "/api/v1/analytics/performance",
        params={"start_date": start.isoformat(), "end_date": end.isoformat()},
    )
    assert resp.status_code == 200
    payload = resp.json()["series"]
    assert payload["calculation_status"] == "unavailable"
    assert "external_share_movement_price_unavailable" in payload["calculation_reason_codes"]


def test_backfill_skips_broker_transfer_duplicated_by_acats_pair(session):
    start, tday, end = date(2025, 1, 2), date(2025, 1, 6), date(2025, 1, 10)
    acct, stk, _usd = _seed_basic_account(session, "acats")
    session.add_all(
        [
            holding(acct, stk, label_carrying(end), 10, institution_value=1000),
            transaction(
                "acats-in",
                acct,
                tday,
                "cash",
                subtype="external_asset_transfer_in",
                security=stk,
                quantity=10,
                amount=0,
            ),
            transaction(
                "bare-dup",
                acct,
                tday + timedelta(days=1),
                "transfer",
                subtype="transfer",
                security=stk,
                quantity=10,
                amount=0,
            ),
            yfinance_split_adjusted_price(stk, start, 100),
            yfinance_split_adjusted_price(stk, end, 100),
        ]
    )
    session.commit()

    ledger = build_account_ledger(session, start, end)
    # Only the 10-share ACATS row is reversed once (not 20 shares).
    assert ledger.portfolio_value(start) == Decimal(0)

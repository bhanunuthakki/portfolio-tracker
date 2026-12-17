"""Unit + integration tests for the position-alpha service backed by account_ledger."""

from __future__ import annotations

from datetime import date, timedelta
from decimal import Decimal

import pytest
from factories import holding, label_carrying, price, transaction

from portfolio_tracker.models import (
    Account,
    Benchmark,
    Item,
    Price,
    PriceAdjustmentBasis,
    PriceSource,
    Security,
    StockSplit,
)
from portfolio_tracker.services._price_series import SortedPriceSeries
from portfolio_tracker.services.account_ledger import (
    LEDGER_ERROR_BUDGET_EXCEEDED,
    build_account_ledger,
)
from portfolio_tracker.services.active_items import active_account_ids
from portfolio_tracker.services.position_alpha import (
    _BasketIndex,
    _counterfactual_pl,
    _last_known_price,
    _matched_return_summary,
    _policy_benchmark_available,
    _price_per_ticker_at_date,
    _qty_per_ticker_at_date,
    compute_position_alpha,
)

_W = {"AAA": Decimal("0.6"), "BBB": Decimal("0.4")}
_CLOSES = {
    "AAA": {date(2025, 1, 2): Decimal(100), date(2025, 1, 6): Decimal(110)},
    "BBB": {date(2025, 1, 2): Decimal(50), date(2025, 1, 6): Decimal(45)},
}


def _split_adjusted_price(security_id: int, price_date: date, close: Decimal | int | str) -> Price:
    return Price(
        security_id=security_id,
        date=price_date,
        close=Decimal(close),
        source=PriceSource.YFINANCE.value,
        adjustment_basis=PriceAdjustmentBasis.SPLIT_ADJUSTED.value,
    )


def _weekday_bench(
    symbol: str, start: date, end: date, close_fn=lambda d: Decimal(100)
) -> list[Benchmark]:
    rows: list[Benchmark] = []
    cur = start - timedelta(days=5)
    while cur <= end:
        if cur.weekday() < 5:
            rows.append(Benchmark(symbol=symbol, date=cur, close=close_fn(cur)))
        cur += timedelta(days=1)
    return rows


def _weekday_prices(
    security_id: int, start: date, end: date, close_fn=lambda d: Decimal(100)
) -> list[Price]:
    rows: list[Price] = []
    cur = start - timedelta(days=5)
    while cur <= end:
        if cur.weekday() < 5:
            rows.append(_split_adjusted_price(security_id, cur, close_fn(cur)))
        cur += timedelta(days=1)
    return rows


def _active_account(session, suffix: str = "1") -> Account:
    item = Item(
        source="plaid", plaid_item_id=f"itm-{suffix}", institution_name="RH", is_data_active=True
    )
    session.add(item)
    session.flush()
    account = Account(
        item_id=item.item_id,
        plaid_account_id=f"a-{suffix}",
        name=f"Taxable-{suffix}",
        type="investment",
    )
    session.add(account)
    session.flush()
    return account


# --- _BasketIndex, _matched_return_summary, _counterfactual_pl --------------


def test_basket_index_uses_as_of_prices():
    index = _BasketIndex(_W, _CLOSES)
    # 0.6 * 100 + 0.4 * 50 = 80 on 1/5 (as-of 1/2); 0.6 * 110 + 0.4 * 45 = 84 on 1/6.
    assert index.price_on(date(2025, 1, 5)) == Decimal(80)
    assert index.price_on(date(2025, 1, 6)) == Decimal(84)
    assert index.price_on(date(2024, 12, 31)) is None
    assert _last_known_price(_CLOSES["AAA"], date(2025, 1, 5)) == Decimal(100)


def test_policy_benchmark_requires_a_priceable_component_at_both_endpoints():
    start, end = date(2025, 1, 2), date(2025, 1, 6)
    assert _policy_benchmark_available(_W, _CLOSES, start, end) is True
    assert _policy_benchmark_available(_W, {}, start, end) is False
    assert _policy_benchmark_available(_W, {"AAA": {end: Decimal(110)}}, start, end) is False


def test_matched_return_summary_weights_mixed_flows_and_rounds():
    start, end = date(2025, 1, 1), date(2025, 1, 11)
    result = _matched_return_summary(
        start_date=start,
        end_date=end,
        v_start=Decimal(1000),
        daily_cashflow={date(2025, 1, 3): Decimal(500), date(2025, 1, 8): Decimal(-200)},
        actual_pl=Decimal("123.45"),
        spy_pl=Decimal("100.00"),
        qqq_pl=None,
        policy_pl=None,
    )
    assert result.dietz_denominator == Decimal("1340.00")
    assert result.portfolio_return_pct == Decimal("9.2127")
    assert result.spy_return_pct == Decimal("7.4627")
    assert result.alpha_vs_spy_pct == Decimal("1.7500")
    assert result.qqq_return_pct is None


def test_counterfactual_pl_hold_only():
    pl = _counterfactual_pl(
        Decimal(1000),
        [],
        [],
        SortedPriceSeries.from_mapping({}),
        Decimal(100),
        Decimal(110),
        Decimal(0),
        Decimal(0),
    )
    assert pl == Decimal(100)


def test_counterfactual_pl_with_midwindow_buy():
    buy_date = date(2025, 5, 15)
    pl = _counterfactual_pl(
        Decimal(1000),
        [(buy_date, Decimal(500))],
        [],
        SortedPriceSeries.from_mapping({buy_date: Decimal(125)}),
        Decimal(100),
        Decimal(110),
        Decimal(500),
        Decimal(0),
    )
    assert pl == Decimal(40)


def test_counterfactual_pl_zero_start_price_is_safe():
    pl = _counterfactual_pl(
        Decimal(1000),
        [],
        [],
        SortedPriceSeries.from_mapping({}),
        Decimal(0),
        Decimal(110),
        Decimal(0),
        Decimal(0),
    )
    assert pl == Decimal(0)


# --- Ledger-backed quantities and prices ------------------------------------


@pytest.mark.parametrize(
    ("target", "expected_quantity"),
    [
        pytest.param(date(2025, 1, 2), Decimal(100), id="target_on_snapshot"),
        pytest.param(date(2025, 1, 10), Decimal(110), id="after_buy_and_sell"),
        pytest.param(date(2025, 1, 12), Decimal(115), id="after_second_buy"),
    ],
)
def test_qty_per_ticker_walks_forward_from_snapshot_through_buy_and_sell(
    session, target, expected_quantity
):
    account = _active_account(session)
    aapl = Security(plaid_security_id="s-aapl", ticker="AAPL", type="cs")
    session.add(aapl)
    session.flush()
    session.add_all(
        [
            holding(account, aapl, label_carrying(date(2025, 1, 2)), 100),
            transaction(
                "tx-b1", account, date(2025, 1, 5), "buy", security=aapl, quantity=30, amount=3000
            ),
            transaction(
                "tx-s1", account, date(2025, 1, 8), "sell", security=aapl, quantity=20, amount=-2200
            ),
            transaction(
                "tx-b2", account, date(2025, 1, 12), "buy", security=aapl, quantity=5, amount=600
            ),
        ]
    )
    session.commit()

    accts = active_account_ids(session)
    assert _qty_per_ticker_at_date(session, target, accts) == {"AAPL": expected_quantity}


def test_ledger_walk_back_normalizes_pre_split_quantity(session):
    account = _active_account(session)
    aapl = Security(plaid_security_id="s-aapl-split", ticker="AAPL", type="cs")
    session.add(aapl)
    session.flush()
    anchor = date(2025, 1, 20)
    target = date(2025, 1, 2)
    session.add_all(
        [
            holding(account, aapl, label_carrying(anchor), 200),
            StockSplit(
                security_id=aapl.security_id, split_date=date(2025, 1, 10), ratio=Decimal(2)
            ),
            transaction(
                "tx-pre-split-buy",
                account,
                date(2025, 1, 5),
                "buy",
                security=aapl,
                quantity=25,
                amount=2500,
            ),
        ]
    )
    session.commit()

    # 200 post-split minus (25 * 2) = 150 split-normalized shares on 1/2.
    ledger = build_account_ledger(
        session, target, anchor, account_ids=frozenset({account.account_id})
    )
    qty, _ = ledger.daily_positions(target)
    assert qty == {"AAPL": Decimal(150)}


def test_price_per_ticker_prefers_positive_and_freshest_eligible_across_security_ids(session):
    target = date(2025, 6, 10)
    nu_zero = Security(plaid_security_id="plaid:NU", ticker="NU", type="cs")
    nu_real = Security(plaid_security_id="snaptrade:NU", ticker="NU", type="cs")
    raw_only = Security(plaid_security_id="s-raw", ticker="RAW", type="cs")
    session.add_all([nu_zero, nu_real, raw_only])
    session.flush()
    session.add_all(
        [
            _split_adjusted_price(nu_zero.security_id, target, 0),
            _split_adjusted_price(nu_zero.security_id, date(2025, 6, 2), 90),
            _split_adjusted_price(nu_real.security_id, target, 100),
            price(
                raw_only,
                target,
                50,
                source=PriceSource.YFINANCE.value,
                adjustment_basis=PriceAdjustmentBasis.RAW_UNADJUSTED.value,
            ),
        ]
    )
    session.commit()

    assert _price_per_ticker_at_date(session, ["NU"], target, require_position_basis=True) == {
        "NU": Decimal(100)
    }
    assert _price_per_ticker_at_date(session, ["RAW"], target, require_position_basis=True) == {}
    assert _price_per_ticker_at_date(session, ["RAW"], target, require_position_basis=False) == {
        "RAW": Decimal(50)
    }


# --- End-to-end compute_position_alpha --------------------------------------


def test_compute_position_alpha_held_position_outperforms_spy(session):
    start, end = date(2025, 5, 1), date(2025, 6, 2)
    account = _active_account(session)
    aapl = Security(plaid_security_id="s-aapl", ticker="AAPL", name="Apple", type="cs")
    session.add(aapl)
    session.flush()
    session.add_all(
        [
            holding(account, aapl, label_carrying(start), 10, institution_value=1000),
            holding(account, aapl, label_carrying(end), 10, institution_value=1200),
            *_weekday_prices(
                aapl.security_id, start, end, lambda d: Decimal(100) if d < end else Decimal(120)
            ),
            *_weekday_bench("SPY", start, end, lambda d: Decimal(100) if d < end else Decimal(110)),
            *_weekday_bench("QQQ", start, end, lambda d: Decimal(100) if d < end else Decimal(110)),
        ]
    )
    session.commit()

    res = compute_position_alpha(session, start, end)
    assert res.calculation_status == "available"
    assert res.total_actual_pl == Decimal("200.00")
    assert res.total_spy_pl == Decimal("100.00")
    assert res.total_alpha == Decimal("100.00")
    assert res.matched_returns.portfolio_return_pct == Decimal("20.0000")
    assert res.matched_returns.alpha_vs_spy_pct == Decimal("10.0000")


def test_position_alpha_rejects_missing_primary_benchmark(session):
    start, end = date(2025, 5, 1), date(2025, 6, 1)
    account = _active_account(session)
    aapl = Security(plaid_security_id="s-aapl", ticker="AAPL", type="cs")
    session.add(aapl)
    session.flush()
    session.add_all(
        [
            holding(account, aapl, label_carrying(start), 10, institution_value=1000),
            holding(account, aapl, label_carrying(end), 10, institution_value=1100),
            *_weekday_prices(aapl.security_id, start, end),
        ]
    )
    session.commit()

    res = compute_position_alpha(session, start, end)
    assert res.calculation_status == "unavailable"
    assert "primary_benchmark_price_unavailable" in res.calculation_reason_codes


def test_cross_account_share_transfer_cancels_in_position_alpha(session):
    start, tday, end = date(2025, 5, 1), date(2025, 5, 15), date(2025, 6, 2)
    src = _active_account(session, "src")
    dst = _active_account(session, "dst")
    aapl = Security(plaid_security_id="s-aapl", ticker="AAPL", type="cs")
    session.add(aapl)
    session.flush()
    session.add_all(
        [
            holding(src, aapl, label_carrying(start), 10, institution_value=1000),
            holding(src, aapl, label_carrying(end), 0, institution_value=0),
            holding(dst, aapl, label_carrying(start), 0, institution_value=0),
            holding(dst, aapl, label_carrying(end), 10, institution_value=1100),
            transaction(
                "x-out",
                src,
                tday,
                "transfer",
                subtype="transfer",
                security=aapl,
                quantity=-10,
                amount=0,
            ),
            transaction(
                "x-in",
                dst,
                tday + timedelta(days=2),
                "transfer",
                subtype="transfer",
                security=aapl,
                quantity=10,
                amount=0,
            ),
            *_weekday_prices(
                aapl.security_id, start, end, lambda d: Decimal(100) if d < end else Decimal(110)
            ),
            *_weekday_bench("SPY", start, end),
            *_weekday_bench("QQQ", start, end),
        ]
    )
    session.commit()

    res = compute_position_alpha(session, start, end)
    assert res.calculation_status == "available"
    assert res.total_actual_pl == Decimal("100.00")


def test_thin_option_without_eligible_close_is_excluded_with_footnote(session):
    start, end = date(2025, 5, 1), date(2025, 6, 1)
    account = _active_account(session)
    aapl = Security(plaid_security_id="s-aapl", ticker="AAPL", type="cs")
    opt = Security(
        plaid_security_id="s-opt", ticker="AAPL250620C00150000", name="AAPL Call", type="option"
    )
    session.add_all([aapl, opt])
    session.flush()
    session.add_all(
        [
            holding(account, aapl, label_carrying(start), 10, institution_value=1000),
            holding(account, aapl, label_carrying(end), 10, institution_value=1100),
            holding(account, opt, label_carrying(start), 1, institution_value=200),
            holding(account, opt, label_carrying(end), 1, institution_value=250),
            *_weekday_prices(
                aapl.security_id, start, end, lambda d: Decimal(100) if d < end else Decimal(110)
            ),
            *_weekday_bench("SPY", start, end),
            *_weekday_bench("QQQ", start, end),
        ]
    )
    session.commit()

    res = compute_position_alpha(session, start, end)
    assert res.calculation_status == "available"
    assert [e.ticker for e in res.excluded_positions] == ["AAPL250620C00150000"]
    assert [r.ticker for r in res.rows] == ["AAPL"]


@pytest.mark.parametrize(
    ("end_qty", "expect_status"), [(Decimal("999.5"), "available"), (Decimal("990"), "unavailable")]
)
def test_unexplained_quantity_change_uses_tenth_of_percent_budget(
    session, end_qty: Decimal, expect_status: str
):
    """On a $100,000 position, a $50 (0.05%) unexplained qty diff publishes; $1,000 (1.0%) withholds."""
    start, end = date(2025, 5, 1), date(2025, 6, 1)
    account = _active_account(session)
    aapl = Security(plaid_security_id="s-aapl", ticker="AAPL", type="cs")
    session.add(aapl)
    session.flush()
    session.add_all(
        [
            holding(account, aapl, label_carrying(start), 1000, institution_value=100000),
            holding(account, aapl, label_carrying(end), end_qty, institution_value=end_qty * 100),
            *_weekday_prices(aapl.security_id, start, end, lambda _d: Decimal(100)),
            *_weekday_bench("SPY", start, end),
            *_weekday_bench("QQQ", start, end),
        ]
    )
    session.commit()

    res = compute_position_alpha(session, start, end)
    assert res.calculation_status == expect_status
    if expect_status == "unavailable":
        assert LEDGER_ERROR_BUDGET_EXCEEDED in res.calculation_reason_codes
        assert any("AAPL" in n for n in res.notes)
    else:
        assert res.error_usd > Decimal(0)
        assert any("AAPL" in n for n in res.notes)

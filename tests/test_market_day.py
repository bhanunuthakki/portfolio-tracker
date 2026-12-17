"""Proof that every return calculation dates a capture by the market day it holds.

The daily job captures at 05:00 Pacific, after the previous day's close, and
labels the capture with its own date. Each expected result below is stated from
the economics of the fixture, not from the code under test.
"""

from __future__ import annotations

from datetime import UTC, date, datetime, time, timedelta
from decimal import Decimal
from zoneinfo import ZoneInfo

import pytest
from factories import (
    benchmark_rows,
    holding,
    label_carrying,
    morning_capture,
    transaction,
    yfinance_split_adjusted_price,
)
from sqlalchemy import select

from portfolio_tracker.jobs.benchmarks import (
    _write_benchmark_bars,  # pyright: ignore[reportPrivateUsage]
)
from portfolio_tracker.models import (
    Account,
    AccountValuationSourceKind,
    Benchmark,
    CashFlowSourceAttestation,
    Item,
    Security,
)
from portfolio_tracker.services import performance as performance_service
from portfolio_tracker.services.account_valuations import (
    NewAccountValuationObservation,
    record_account_valuation_observation,
)
from portfolio_tracker.services.cashflow_source_coverage import (
    canonical_source_event_set_sha256,
)
from portfolio_tracker.services.market_day import (
    benchmark_source_date,
    capture_market_day,
    captured_in_session,
    current_market_day,
    is_us_market_session,
    snapshot_market_days,
)
from portfolio_tracker.services.performance import compute_performance_series
from portfolio_tracker.services.position_alpha import compute_position_alpha

PACIFIC = ZoneInfo("America/Los_Angeles")
NEW_YORK = ZoneInfo("America/New_York")


def _at(day: date, hour: int, minute: int, zone: ZoneInfo) -> datetime:
    return datetime.combine(day, time(hour, minute), zone).astimezone(UTC)


# --- Capture mapping ----------------------------------------------------------

# Tuesday 2026-01-13 is in standard time; Tuesday 2026-07-14 is in daylight time.
_CASES = [
    (date(2026, 1, 13), "EST"),
    (date(2026, 7, 14), "EDT"),
]


@pytest.mark.parametrize(("day", "_zone"), _CASES)
def test_a_capture_before_the_close_holds_the_previous_day(day: date, _zone: str) -> None:
    assert capture_market_day(_at(day, 5, 0, PACIFIC)) == day - timedelta(days=1)
    assert capture_market_day(_at(day, 12, 0, NEW_YORK)) == day - timedelta(days=1)
    assert capture_market_day(_at(day, 15, 59, NEW_YORK)) == day - timedelta(days=1)


@pytest.mark.parametrize(("day", "_zone"), _CASES)
def test_a_capture_after_the_close_holds_its_own_day(day: date, _zone: str) -> None:
    assert capture_market_day(_at(day, 16, 0, NEW_YORK)) == day
    assert capture_market_day(_at(day, 16, 30, NEW_YORK)) == day
    # 22:00 Pacific is already the next calendar day in New York.
    assert capture_market_day(_at(day, 22, 0, PACIFIC)) == day


@pytest.mark.parametrize(("day", "_zone"), _CASES)
def test_only_a_capture_during_the_session_is_in_session(day: date, _zone: str) -> None:
    assert captured_in_session(_at(day, 12, 0, NEW_YORK))
    assert not captured_in_session(_at(day, 5, 0, PACIFIC))
    assert not captured_in_session(_at(day, 16, 30, NEW_YORK))
    assert not captured_in_session(_at(day, 22, 0, PACIFIC))
    # Midday on a Saturday is not a session.
    assert not captured_in_session(_at(date(2026, 1, 17), 12, 0, NEW_YORK))


def test_weekend_captures_keep_their_own_calendar_day() -> None:
    saturday, sunday, monday = date(2026, 1, 17), date(2026, 1, 18), date(2026, 1, 19)
    assert capture_market_day(_at(saturday, 5, 0, PACIFIC)) == date(2026, 1, 16)
    assert capture_market_day(_at(sunday, 5, 0, PACIFIC)) == saturday
    assert capture_market_day(_at(monday, 5, 0, PACIFIC)) == sunday
    assert current_market_day(_at(monday, 5, 0, PACIFIC)) == sunday


def test_december_31_before_a_saturday_new_year_is_a_session() -> None:
    assert date(2022, 1, 1).weekday() == 5
    assert is_us_market_session(date(2021, 12, 31))
    assert benchmark_source_date(date(2022, 1, 1)) == date(2021, 12, 31)
    # A Sunday New Year is still observed on Monday.
    assert not is_us_market_session(date(2023, 1, 2))


# --- Shared fixture helpers ---------------------------------------------------


def _account(session, key: str) -> Account:
    item = Item(
        source="plaid", plaid_item_id=f"item-{key}", institution_name="Broker", is_data_active=True
    )
    account = Account(item=item, plaid_account_id=f"acct-{key}", name=key, type="investment")
    session.add(account)
    session.flush()
    return account


def _security(session, ticker: str, **fields: object) -> Security:
    security = Security(plaid_security_id=f"sec-{ticker}", ticker=ticker, type="etf", **fields)
    session.add(security)
    session.flush()
    return security


def _capture(
    session,
    account: Account,
    fetched_at: datetime,
    total: Decimal | int,
    *,
    is_empty: bool = False,
    source_kind: AccountValuationSourceKind = AccountValuationSourceKind.PROVIDER_API,
    as_of_date: date | None = None,
) -> None:
    record_account_valuation_observation(
        session,
        NewAccountValuationObservation(
            account_id=account.account_id,
            as_of_date=as_of_date or fetched_at.astimezone(PACIFIC).date(),
            as_of_at=None,
            total_value=Decimal(total),
            cash_value=None,
            currency="USD",
            source_kind=source_kind,
            source_provider="plaid",
            source_reference="investments/holdings/get.accounts[].balances",
            source_record_id=f"rec-{account.account_id}-{fetched_at.isoformat()}",
            source_payload_sha256=None,
            fetched_at=fetched_at,
            is_complete=True,
            is_empty=is_empty,
        ),
    )


def _cover_flows(session, account: Account, start: date, end: date) -> None:
    session.add(
        CashFlowSourceAttestation(
            attestation_key=f"market-day-{account.account_id}",
            account_id=account.account_id,
            coverage_start=start + timedelta(days=1),
            coverage_end=end,
            source_type="provider_export",
            source_reference="synthetic:market-day",
            source_sha256="a" * 64,
            captured_at=datetime(2025, 1, 1, tzinfo=UTC),
            approved_at=datetime(2025, 1, 2, tzinfo=UTC),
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
            manifest_sha256="d" * 64,
            broker_archive_coverage="provider_asserted",
        )
    )


def _sessions(start: date, end: date) -> list[date]:
    days = (start + timedelta(days=offset) for offset in range((end - start).days + 1))
    return [day for day in days if is_us_market_session(day)]


# --- N units of SPY: zero alpha across a weekend and a holiday -----------------

# Friday 2025-07-04 is a holiday. Closes move far each session; Tuesday's close
# is what a same-label reading would wrongly use for Monday's 05:00 capture.
_SPY_CLOSES = {
    date(2025, 7, 1): Decimal(500),
    date(2025, 7, 2): Decimal(600),
    date(2025, 7, 3): Decimal(450),
    date(2025, 7, 7): Decimal(700),
    date(2025, 7, 8): Decimal(300),
}
_SPY_UNITS = Decimal(10)


def _seed_spy_holder(session) -> tuple[Account, Security]:
    account = _account(session, "spy")
    spy = _security(session, "SPY")
    # 05:00 Pacific captures from Thursday 07-03 to Tuesday 07-08. Each holds
    # the close of the last session on or before the previous day.
    for label in (date(2025, 7, 3) + timedelta(days=offset) for offset in range(6)):
        market_day = label - timedelta(days=1)
        close = _SPY_CLOSES[benchmark_source_date(market_day)]
        session.add(holding(account, spy, label, _SPY_UNITS, institution_value=_SPY_UNITS * close))
        _capture(session, account, morning_capture(market_day), _SPY_UNITS * close)
    session.add_all(
        [
            *(yfinance_split_adjusted_price(spy, day, close) for day, close in _SPY_CLOSES.items()),
            *benchmark_rows(("SPY", "QQQ"), _SPY_CLOSES),
        ]
    )
    return account, spy


def test_n_units_of_spy_captured_at_05_00_have_zero_whole_portfolio_alpha(session) -> None:
    start, end = date(2025, 7, 2), date(2025, 7, 7)
    account, _spy = _seed_spy_holder(session)
    _cover_flows(session, account, start, end)
    session.commit()

    series = compute_performance_series(session, start, end)

    assert series.calculation_status == "available", series.calculation_reason_codes
    # Every market day from Wednesday to Monday, the holiday and weekend included.
    assert [point.date for point in series.points] == [
        start + timedelta(days=offset) for offset in range(6)
    ]
    for point in series.points:
        assert point.portfolio_value == _SPY_UNITS * _SPY_CLOSES[benchmark_source_date(point.date)]
        assert point.portfolio_return_pct == point.spy_return_pct
    assert series.points[-1].portfolio_return_pct == pytest.approx(Decimal(700) / 600 * 100 - 100)


def test_n_units_of_spy_captured_at_05_00_have_zero_position_alpha(session) -> None:
    _seed_spy_holder(session)
    session.commit()

    result = compute_position_alpha(session, date(2025, 7, 2), date(2025, 7, 7))

    assert result.calculation_status == "available", result.calculation_reason_codes
    assert result.total_actual_pl == _SPY_UNITS * (700 - 600)
    assert result.total_spy_pl == result.total_actual_pl
    assert result.total_alpha == 0


# --- Flows and trades on the boundary days ------------------------------------


def test_deposit_and_trade_on_the_start_or_end_day(session) -> None:
    start, end = date(2025, 5, 5), date(2025, 5, 12)
    account = _account(session, "flows")
    spy = _security(session, "SPY")
    cash = Security(plaid_security_id="sec-cash", ticker="CUR:USD", type="cash")
    session.add(cash)
    session.flush()
    session.add_all(
        [
            # Start day: deposit 100, buy 1 SPY at 100. The 05:00 capture next
            # morning already holds both, so neither is a flow of the window.
            transaction("dep-start", account, start, "cash", amount=-100, subtype="deposit"),
            transaction("buy-start", account, start, "buy", security=spy, quantity=1, amount=100),
            holding(account, spy, label_carrying(start), 10, institution_value=1000),
            holding(account, cash, label_carrying(start), 100, institution_value=100),
            # End day: deposit 200, buy 1 SPY at 110. The deposit is a flow of
            # the window; the buy only moves value between cash and SPY.
            transaction("dep-end", account, end, "cash", amount=-200, subtype="deposit"),
            transaction("buy-end", account, end, "buy", security=spy, quantity=1, amount=110),
            holding(account, spy, label_carrying(end), 11, institution_value=1210),
            holding(account, cash, label_carrying(end), 190, institution_value=190),
            *(yfinance_split_adjusted_price(spy, day, 100) for day in _sessions(start, end)[:-1]),
            yfinance_split_adjusted_price(spy, end, 110),
            *benchmark_rows(("SPY", "QQQ"), dict.fromkeys(_sessions(start, end), 100)),
        ]
    )
    _cover_flows(session, account, start, end)
    session.commit()

    series = compute_performance_series(session, start, end)

    assert series.calculation_status == "available", series.calculation_reason_codes
    assert series.base_value == Decimal(1100)
    assert series.net_external_cashflow_in == Decimal(200)
    # Gain 1400 - 1100 - 200 = 100 on an opening 1100; an end-day flow has no weight.
    assert series.points[-1].portfolio_value == Decimal(1400)
    assert series.points[-1].portfolio_return_pct == pytest.approx(Decimal(100) / 1100 * 100)


# --- Several captures of one market day ---------------------------------------


def test_two_snapshot_labels_of_one_market_day_are_not_summed(session) -> None:
    day = date(2026, 3, 10)  # Tuesday
    account = _account(session, "twice")
    stock = _security(session, "AAA")
    # An evening capture on the 10th and the 05:00 capture on the 11th both
    # hold the 10th's close.
    session.add_all(
        [
            holding(account, stock, day, 10, institution_value=1000),
            holding(account, stock, day + timedelta(days=1), 10, institution_value=1010),
        ]
    )
    _capture(session, account, _at(day, 14, 0, PACIFIC), 1000)
    _capture(session, account, morning_capture(day), 1010)
    session.commit()

    assert snapshot_market_days(session, [account.account_id]) == {
        (account.account_id, day + timedelta(days=1)): day
    }
    values = performance_service._forward_values_from_snapshots(  # pyright: ignore[reportPrivateUsage]
        session, day, day, account_ids=frozenset({account.account_id})
    )
    assert values == {day: Decimal(1010)}


def test_two_observations_of_one_market_day_are_not_summed_and_in_session_loses(
    session,
) -> None:
    day = date(2026, 3, 10)  # Tuesday
    account = _account(session, "obs")
    _capture(session, account, _at(day, 17, 0, NEW_YORK), 1000)
    _capture(session, account, morning_capture(day), 1010)
    # Later, but mid-session on the 11th: it mixes the 11th's intraday prices.
    _capture(session, account, _at(day + timedelta(days=1), 12, 0, NEW_YORK), 1500)
    session.commit()

    by_day = performance_service._complete_account_valuations_by_date(  # pyright: ignore[reportPrivateUsage]
        session, day, day, account_ids=frozenset({account.account_id})
    )

    assert [obs.total_value for obs in by_day[day]] == [Decimal(1010)]


def test_an_in_session_capture_is_used_when_it_is_the_only_one(session) -> None:
    day = date(2026, 3, 10)
    account = _account(session, "only")
    _capture(session, account, _at(day + timedelta(days=1), 12, 0, NEW_YORK), 1500)
    session.commit()

    by_day = performance_service._complete_account_valuations_by_date(  # pyright: ignore[reportPrivateUsage]
        session, day, day, account_ids=frozenset({account.account_id})
    )

    assert [obs.total_value for obs in by_day[day]] == [Decimal(1500)]


def test_mixed_provider_sync_times_give_one_complete_day(session) -> None:
    day = date(2026, 3, 10)
    evening = _account(session, "evening")
    morning = _account(session, "morning")
    stock = _security(session, "AAA")
    # One provider syncs after the close on the 10th, the other at 05:00 on the
    # 11th. Both hold the 10th, so the 10th is one complete day.
    session.add_all(
        [
            holding(evening, stock, day, 1, institution_value=100),
            holding(morning, stock, day + timedelta(days=1), 2, institution_value=200),
        ]
    )
    _capture(session, evening, _at(day, 16, 30, NEW_YORK), 100)
    _capture(session, morning, morning_capture(day), 200)
    session.commit()
    accounts = frozenset({evening.account_id, morning.account_id})

    totals = performance_service._complete_account_valuations_by_date(  # pyright: ignore[reportPrivateUsage]
        session, day, day, account_ids=accounts
    )
    holdings = performance_service._forward_values_from_snapshots(  # pyright: ignore[reportPrivateUsage]
        session, day, day, account_ids=accounts
    )

    assert sum(obs.total_value for obs in totals[day]) == Decimal(300)
    assert holdings == {day: Decimal(300)}


# --- Value basis ---------------------------------------------------------------


def _two_day_holder(session, key: str) -> tuple[Account, Security, date, date]:
    start, end = date(2026, 3, 9), date(2026, 3, 10)
    account = _account(session, key)
    stock = _security(session, f"S{key.upper()}")
    session.add_all(
        [
            holding(account, stock, label_carrying(start), 10, institution_value=1000),
            holding(account, stock, label_carrying(end), 10, institution_value=1100),
        ]
    )
    return account, stock, start, end


def test_a_day_late_account_total_does_not_affect_complete_holdings(session) -> None:
    account, _stock, start, end = _two_day_holder(session, "late")
    _capture(session, account, morning_capture(start), 1000)
    # The provider's total lags one day: the capture holding the 10th still
    # reports the 9th's value.
    _capture(session, account, morning_capture(end), 1000)
    session.commit()

    assessment = performance_service._daily_portfolio_value_assessment(session, start, end)  # pyright: ignore[reportPrivateUsage]

    assert assessment.values[start] == Decimal(1000)
    assert assessment.values[end] == Decimal(1100)
    assert assessment.provenance[end] == "observed_complete_snapshot"


def test_an_empty_account_does_not_block_the_holdings_basis(session) -> None:
    _account_with_holdings, _stock, start, end = _two_day_holder(session, "held")
    empty = _account(session, "empty")
    for day in (start, end):
        _capture(session, empty, morning_capture(day), 0, is_empty=True)
    session.commit()

    assessment = performance_service._daily_portfolio_value_assessment(session, start, end)  # pyright: ignore[reportPrivateUsage]

    assert empty.account_id in assessment.valuation_account_ids
    assert assessment.values == {start: Decimal(1000), end: Decimal(1100)}
    assert assessment.provenance[end] == "observed_complete_snapshot"


def test_a_non_usd_holding_makes_its_day_incomplete_with_a_reason(session) -> None:
    account, _stock, start, end = _two_day_holder(session, "fx")
    foreign = _security(session, "FX")
    session.add(
        holding(account, foreign, label_carrying(end), 5, institution_value=500, currency="CAD")
    )
    session.commit()

    assessment = performance_service._daily_portfolio_value_assessment(session, start, end)  # pyright: ignore[reportPrivateUsage]

    assert end not in assessment.values
    assert "non_usd_holding_snapshot" in assessment.calculation_reason_codes


def test_holdings_are_marked_at_the_market_day_close_within_the_guard(session) -> None:
    day = date(2026, 3, 10)
    account = _account(session, "marks")
    near = _security(session, "NEAR")
    far = _security(session, "FAR")
    session.add_all(
        [
            holding(account, near, label_carrying(day), 10, institution_value=1000),
            holding(account, far, label_carrying(day), 10, institution_value=1000),
            # 10 x 105 = 1050 is within 0.67-1.5x of the broker's 1000.
            yfinance_split_adjusted_price(near, day, 105),
            # 10 x 200 = 2000 is not, so the broker's value stays.
            yfinance_split_adjusted_price(far, day, 200),
            # The next day's close must not be used.
            yfinance_split_adjusted_price(near, day + timedelta(days=1), 140),
        ]
    )
    session.commit()

    values = performance_service._forward_values_from_snapshots(  # pyright: ignore[reportPrivateUsage]
        session, day, day, account_ids=frozenset({account.account_id})
    )

    assert values == {day: Decimal(2050)}


# --- Benchmark refreshes --------------------------------------------------------


def _stored(session, symbol: str) -> dict[date, tuple[Decimal, Decimal | None]]:
    return {
        row.date: (row.close, row.total_return_close)
        for row in session.scalars(select(Benchmark).where(Benchmark.symbol == symbol))
    }


def test_a_dividend_survives_rolling_30_day_refreshes(session) -> None:
    """Simulate yfinance: before an ex-date, every adjusted close is rescaled."""
    first = date(2026, 1, 5)
    days = _sessions(first, first + timedelta(days=120))
    ex_date = days[45]
    dividend = Decimal(1)
    raw = {day: Decimal(100) if day < ex_date else Decimal(99) for day in days}

    def yfinance_view(today: date) -> dict[date, tuple[Decimal, Decimal | None]]:
        factor = 1 - dividend / Decimal(100) if today >= ex_date else Decimal(1)
        return {
            day: (raw[day], raw[day] * (factor if day < ex_date else 1))
            for day in days
            if day <= today
        }

    for today in days:
        view = yfinance_view(today)
        window = {day: bar for day, bar in view.items() if day > today - timedelta(days=30)}
        _write_benchmark_bars(session, "SPY", window)
        session.flush()

    stored = _stored(session, "SPY")
    tr = {day: bar[1] for day, bar in stored.items()}
    # Total return across the ex-date is zero: the price drop is the dividend.
    assert tr[days[0]] == tr[days[-1]] == Decimal(99)
    assert len(set(tr.values())) == 1


def test_a_split_in_close_rescales_older_rows_and_keeps_nulls(session) -> None:
    days = _sessions(date(2026, 1, 5), date(2026, 3, 31))
    split = days[40]
    session.add_all(
        Benchmark(
            symbol="SPY",
            date=day,
            close=Decimal(200),
            total_return_close=None if index % 5 == 0 else Decimal(200),
        )
        for index, day in enumerate(days[:30])
    )
    # Days 30 and 31 were never stored: this window starts on a missing row.
    session.add_all(
        Benchmark(symbol="SPY", date=day, close=Decimal(200), total_return_close=Decimal(200))
        for day in days[32:40]
    )
    session.flush()
    # After a 2-for-1 split yfinance halves every earlier close.
    window = {day: (Decimal(100), Decimal(100)) for day in days[30:]}

    _write_benchmark_bars(session, "SPY", window)
    session.flush()

    stored = _stored(session, "SPY")
    assert {stored[day][0] for day in days} == {Decimal(100)}
    for index, day in enumerate(days[:30]):
        assert stored[day][1] == (None if index % 5 == 0 else Decimal(100))
    assert split in stored


def test_rounding_noise_in_a_refresh_does_not_rescale_older_rows(session) -> None:
    days = _sessions(date(2026, 1, 5), date(2026, 2, 27))
    session.add_all(benchmark_rows(("SPY",), {day: Decimal("123.456789") for day in days}))
    session.flush()
    window = {day: (Decimal("123.4568"), Decimal("123.4568")) for day in days[20:]}

    _write_benchmark_bars(session, "SPY", window)
    session.flush()

    assert {_stored(session, "SPY")[day][0] for day in days[:20]} == {Decimal("123.456789")}


# --- The daily cache ------------------------------------------------------------


def test_the_05_00_cache_run_writes_the_previous_market_day(
    engine, session, monkeypatch: pytest.MonkeyPatch
) -> None:
    from sqlalchemy.orm import sessionmaker

    from portfolio_tracker.jobs import daily_values
    from portfolio_tracker.models import PortfolioValueDaily
    from portfolio_tracker.services import market_day

    label = date(2026, 3, 10)  # Tuesday
    account = _account(session, "cache")
    stock = _security(session, "AAA")
    session.add(holding(account, stock, label, 10, institution_value=1000))
    session.commit()

    class Clock(datetime):
        @classmethod
        def now(cls, tz=None) -> datetime:  # pyright: ignore[reportIncompatibleMethodOverride]
            return _at(label, 5, 0, PACIFIC)

    monkeypatch.setattr(market_day, "datetime", Clock)
    monkeypatch.setattr(daily_values, "SessionLocal", sessionmaker(bind=engine))

    daily_values.run()

    session.expire_all()
    cached = {row.date: row.total_value for row in session.scalars(select(PortfolioValueDaily))}
    assert cached == {date(2026, 3, 9): Decimal(1000)}

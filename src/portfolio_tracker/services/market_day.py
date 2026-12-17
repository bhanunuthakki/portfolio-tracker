"""Which market day a stored capture describes.

Every return calculation dates a value by its market day: the calendar day
whose end-of-day state the value holds. A weekend or holiday is its own market
day, valued at the last session's close. Stored labels do not say this. The
daily job captures at 05:00 Pacific, after the previous day's close, and labels
the capture with its own calendar date.

* A provider observation carries the market day of its capture time
  (`fetched_at`): at or after 16:00 New York, that date; otherwise the day
  before. A provider's `as_of_at` is its last sync, not the time of its
  prices. Statement and export observations keep `as_of_date`.
* A holdings snapshot row labelled L carries the day before L, unless the
  account's last capture on L (seen in its provider observations) came after
  L's close; then it carries L. When two labels carry one market day, the
  later label wins.
"""

from __future__ import annotations

from collections import defaultdict
from collections.abc import Iterable
from datetime import UTC, date, datetime, time, timedelta
from functools import lru_cache
from typing import cast
from zoneinfo import ZoneInfo

from sqlalchemy import ColumnElement, and_, or_, select
from sqlalchemy.orm import Session

from portfolio_tracker.models import AccountValuationObservation, HoldingSnapshot
from portfolio_tracker.services._session_cache import get_session_cache

NEW_YORK = ZoneInfo("America/New_York")
# The host labels snapshots with its own `date.today()`.
SNAPSHOT_LABEL_ZONE = ZoneInfo("America/Los_Angeles")
_SESSION_OPEN = time(9, 30)
_SESSION_CLOSE = time(16)
_PROVIDER_API = "provider_api"


def _observed_fixed_holiday(on_date: date) -> date:
    if on_date.weekday() == 5:  # Saturday -> Friday
        return on_date - timedelta(days=1)
    if on_date.weekday() == 6:  # Sunday -> Monday
        return on_date + timedelta(days=1)
    return on_date


def _nth_weekday(year: int, month: int, weekday: int, occurrence: int) -> date:
    first = date(year, month, 1)
    offset = (weekday - first.weekday()) % 7
    return first + timedelta(days=offset + 7 * (occurrence - 1))


def _last_weekday(year: int, month: int, weekday: int) -> date:
    next_month = date(year + 1, 1, 1) if month == 12 else date(year, month + 1, 1)
    last = next_month - timedelta(days=1)
    return last - timedelta(days=(last.weekday() - weekday) % 7)


def _easter_sunday(year: int) -> date:
    """Gregorian Easter date, used for the NYSE Good Friday closure."""
    a = year % 19
    b = year // 100
    c = year % 100
    d = b // 4
    e = b % 4
    f = (b + 8) // 25
    g = (b - f + 1) // 3
    h = (19 * a + b - d - g + 15) % 30
    i = c // 4
    k = c % 4
    ell = (32 + 2 * e + 2 * i - h - k) % 7
    m = (a + 11 * h + 22 * ell) // 451
    month = (h + ell - 7 * m + 114) // 31
    day = ((h + ell - 7 * m + 114) % 31) + 1
    return date(year, month, day)


_SPECIAL_US_MARKET_CLOSURES = frozenset(
    {
        date(2001, 9, 11),
        date(2001, 9, 12),
        date(2001, 9, 13),
        date(2001, 9, 14),
        date(2004, 6, 11),
        date(2007, 1, 2),
        date(2012, 10, 29),
        date(2012, 10, 30),
        date(2018, 12, 5),
        date(2025, 1, 9),
    }
)


@lru_cache(maxsize=64)
def _us_market_holidays(year: int) -> frozenset[date]:
    holidays = {
        _nth_weekday(year, 1, 0, 3),  # Martin Luther King Jr. Day
        _nth_weekday(year, 2, 0, 3),  # Washington's Birthday
        _easter_sunday(year) - timedelta(days=2),  # Good Friday
        _last_weekday(year, 5, 0),  # Memorial Day
        _observed_fixed_holiday(date(year, 7, 4)),
        _nth_weekday(year, 9, 0, 1),  # Labor Day
        _nth_weekday(year, 11, 3, 4),  # Thanksgiving
        _observed_fixed_holiday(date(year, 12, 25)),
    }
    # NYSE does not close on Friday December 31 for a Saturday New Year's Day.
    if date(year, 1, 1).weekday() != 5:
        holidays.add(_observed_fixed_holiday(date(year, 1, 1)))
    if year >= 2022:
        holidays.add(_observed_fixed_holiday(date(year, 6, 19)))
    return frozenset(holidays)


def is_us_market_session(on_date: date) -> bool:
    if on_date.weekday() >= 5:
        return False
    return (
        on_date not in _us_market_holidays(on_date.year)
        and on_date not in _SPECIAL_US_MARKET_CLOSURES
    )


@lru_cache(maxsize=4096)
def benchmark_source_date(target_date: date) -> date:
    """Return the exact market-close date required to value ``target_date``."""
    source_date = target_date
    while not is_us_market_session(source_date):
        source_date -= timedelta(days=1)
    return source_date


def _utc(value: datetime) -> datetime:
    # SQLite returns the stored UTC wall time without tzinfo.
    return value.replace(tzinfo=UTC) if value.tzinfo is None else value


def capture_market_day(captured_at: datetime) -> date:
    """The market day whose end-of-day state a capture at ``captured_at`` holds."""
    local = _utc(captured_at).astimezone(NEW_YORK)
    return local.date() if local.time() >= _SESSION_CLOSE else local.date() - timedelta(days=1)


def captured_in_session(captured_at: datetime) -> bool:
    local = _utc(captured_at).astimezone(NEW_YORK)
    return is_us_market_session(local.date()) and _SESSION_OPEN <= local.time() < _SESSION_CLOSE


def current_market_day(now: datetime | None = None) -> date:
    """The market day a capture taken now would carry."""
    return capture_market_day(datetime.now(UTC) if now is None else now)


def observation_market_day(observation: AccountValuationObservation) -> date:
    if observation.source_kind == _PROVIDER_API:
        return capture_market_day(observation.fetched_at)
    return observation.as_of_date


def observation_preference(observation: AccountValuationObservation) -> tuple[bool, datetime, int]:
    """Sort key; the greatest observation of one account and market day is used.

    An in-session capture mixes intraday and closing prices, so any other
    capture of the same market day wins over it.
    """
    in_session = observation.source_kind == _PROVIDER_API and captured_in_session(
        observation.fetched_at
    )
    return (not in_session, _utc(observation.fetched_at), observation.valuation_observation_id)


def _naive_utc(day: date, at: time, zone: ZoneInfo) -> datetime:
    return datetime.combine(day, at, zone).astimezone(UTC).replace(tzinfo=None)


def _bounded(start: date, end: date) -> tuple[date | None, date | None]:
    """Drop open-ended bounds that would overflow date arithmetic."""
    return (
        start if start > date.min + timedelta(days=7) else None,
        end if end < date.max - timedelta(days=7) else None,
    )


def observations_carrying_clause(start: date, end: date) -> ColumnElement[bool]:
    """SQL superset of observations whose market day lies in ``[start, end]``."""
    low, high = _bounded(start, end)
    provider = [AccountValuationObservation.source_kind == _PROVIDER_API]
    other = [AccountValuationObservation.source_kind != _PROVIDER_API]
    if low is not None:
        provider.append(AccountValuationObservation.fetched_at >= _naive_utc(low, time(), NEW_YORK))
        other.append(AccountValuationObservation.as_of_date >= low)
    if high is not None:
        provider.append(
            AccountValuationObservation.fetched_at
            < _naive_utc(high + timedelta(days=2), time(), NEW_YORK)
        )
        other.append(AccountValuationObservation.as_of_date <= high)
    return or_(and_(*provider), and_(*other))


def snapshot_market_days(
    session: Session,
    account_ids: Iterable[int],
    start: date = date.min,
    end: date = date.max,
) -> dict[tuple[int, date], date]:
    """``{(account_id, label): market day}`` for snapshots carrying a day in range.

    Only the label used for each account and market day is returned.
    """
    return {
        key: day for key, (day, _) in _snapshot_labels(session, account_ids, start, end).items()
    }


def snapshot_captures(
    session: Session,
    account_ids: Iterable[int],
    start: date = date.min,
    end: date = date.max,
) -> dict[tuple[int, date], datetime | None]:
    """``{(account_id, label): capture time}`` for the labels `snapshot_market_days` uses.

    The capture time is the account's last provider capture on the label's
    date: the run that wrote the label's rows. ``None`` when there is none.
    """
    return {
        key: captured
        for key, (_, captured) in _snapshot_labels(session, account_ids, start, end).items()
    }


def _snapshot_labels(
    session: Session, account_ids: Iterable[int], start: date, end: date
) -> dict[tuple[int, date], tuple[date, datetime | None]]:
    accounts = frozenset(account_ids)
    if not accounts:
        return {}
    cache = get_session_cache(session)
    cache_key = ("market_day", "snapshot_labels", accounts, start, end)
    if cache_key in cache:
        return cast("dict[tuple[int, date], tuple[date, datetime | None]]", cache[cache_key])
    low, high = _bounded(start, end)
    labels = select(HoldingSnapshot.account_id, HoldingSnapshot.snapshot_date).where(
        HoldingSnapshot.account_id.in_(accounts)
    )
    captures = select(
        AccountValuationObservation.account_id, AccountValuationObservation.fetched_at
    ).where(
        AccountValuationObservation.account_id.in_(accounts),
        AccountValuationObservation.source_kind == _PROVIDER_API,
    )
    if low is not None:
        labels = labels.where(HoldingSnapshot.snapshot_date >= low)
        captures = captures.where(
            AccountValuationObservation.fetched_at >= _naive_utc(low, time(), SNAPSHOT_LABEL_ZONE)
        )
    if high is not None:
        labels = labels.where(HoldingSnapshot.snapshot_date <= high + timedelta(days=1))
        captures = captures.where(
            AccountValuationObservation.fetched_at
            < _naive_utc(high + timedelta(days=2), time(), SNAPSHOT_LABEL_ZONE)
        )
    last_capture: dict[tuple[int, date], datetime] = {}
    for account_id, fetched_at in session.execute(captures):
        captured = _utc(fetched_at)
        key = (account_id, captured.astimezone(SNAPSHOT_LABEL_ZONE).date())
        if key not in last_capture or last_capture[key] < captured:
            last_capture[key] = captured
    label_by_day: dict[tuple[int, date], tuple[date, datetime | None]] = {}
    for account_id, label in sorted(session.execute(labels.distinct()).tuples()):
        captured = last_capture.get((account_id, label))
        day = (
            label
            if captured is not None and capture_market_day(captured) == label
            else label - timedelta(days=1)
        )
        if start <= day <= end:
            label_by_day[(account_id, day)] = (label, captured)
    result = {
        (account_id, label): (day, captured)
        for (account_id, day), (label, captured) in label_by_day.items()
    }
    cache[cache_key] = result
    return result


def labels_by_market_day(
    carried: dict[tuple[int, date], date],
) -> dict[date, dict[int, date]]:
    """Invert `snapshot_market_days` to ``{market day: {account_id: label}}``."""
    out: dict[date, dict[int, date]] = defaultdict(dict)
    for (account_id, label), day in carried.items():
        out[day][account_id] = label
    return dict(out)

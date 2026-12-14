"""Binary-search and monotonic-cursor helpers for date-indexed price series.

Replaces repeated ``O(P)`` linear scans of ``dict[date, Decimal]`` inside
multi-year daily valuation and counterfactual loops with ``O(log P)`` binary
search and ``O(1)`` amortized chronological cursor walks.
"""

from __future__ import annotations

from bisect import bisect_left, bisect_right
from collections.abc import Mapping
from datetime import date
from decimal import Decimal


class PriceCursor:
    """Amortized O(1) chronological forward cursor over a `SortedPriceSeries`."""

    __slots__ = ("_closes", "_dates", "_idx", "_n")

    def __init__(self, dates: tuple[date, ...], closes: tuple[Decimal, ...]) -> None:
        self._dates = dates
        self._closes = closes
        self._n = len(dates)
        self._idx = -1

    def advance_to(self, target: date) -> tuple[date, Decimal] | None:
        """Advance cursor to the latest entry with ``d <= target``.

        Assumes callers pass non-decreasing ``target`` dates; falls back to
        binary search if a caller ever moves backwards.
        """
        n = self._n
        if n == 0:
            return None
        dates = self._dates
        idx = self._idx
        if idx >= 0 and dates[idx] > target:
            idx = bisect_right(dates, target) - 1
            self._idx = idx
            return (dates[idx], self._closes[idx]) if idx >= 0 else None
        nxt = idx + 1
        while nxt < n and dates[nxt] <= target:
            idx = nxt
            nxt += 1
        self._idx = idx
        if idx < 0:
            return None
        return dates[idx], self._closes[idx]

    def fresh_positive_on_or_before(self, target: date, max_staleness_days: int) -> Decimal | None:
        """Advance to ``target`` and return latest positive close within staleness."""
        pair = self.advance_to(target)
        if pair is None:
            return None
        idx = self._idx
        dates = self._dates
        closes = self._closes
        while idx >= 0:
            d = dates[idx]
            if (target - d).days > max_staleness_days:
                return None
            c = closes[idx]
            if c > 0:
                return c
            idx -= 1
        return None


class SortedPriceSeries:
    """Immutable sorted `(dates, closes)` view for fast date lookups."""

    __slots__ = ("closes", "dates")

    def __init__(self, dates: tuple[date, ...], closes: tuple[Decimal, ...]) -> None:
        self.dates = dates
        self.closes = closes

    @classmethod
    def from_mapping(cls, mapping: Mapping[date, Decimal]) -> SortedPriceSeries:
        if not mapping:
            return cls((), ())
        items = sorted(mapping.items())
        return cls(
            tuple(d for d, _ in items),
            tuple(c for _, c in items),
        )

    @classmethod
    def from_sorted_pairs(cls, pairs: list[tuple[date, Decimal]]) -> SortedPriceSeries:
        if not pairs:
            return cls((), ())
        return cls(
            tuple(d for d, _ in pairs),
            tuple(c for _, c in pairs),
        )

    def __bool__(self) -> bool:
        return bool(self.dates)

    def __len__(self) -> int:
        return len(self.dates)

    def last_known_on_or_before(self, target: date) -> Decimal | None:
        idx = bisect_right(self.dates, target) - 1
        if idx < 0:
            return None
        return self.closes[idx]

    def last_known_entry_on_or_before(self, target: date) -> tuple[date, Decimal] | None:
        idx = bisect_right(self.dates, target) - 1
        if idx < 0:
            return None
        return self.dates[idx], self.closes[idx]

    def fresh_positive_on_or_before(self, target: date, max_staleness_days: int) -> Decimal | None:
        idx = bisect_right(self.dates, target) - 1
        dates = self.dates
        closes = self.closes
        while idx >= 0:
            d = dates[idx]
            if (target - d).days > max_staleness_days:
                return None
            c = closes[idx]
            if c > 0:
                return c
            idx -= 1
        return None

    def has_positive_in_window(self, start: date, end: date) -> bool:
        idx = bisect_left(self.dates, start)
        n = len(self.dates)
        dates = self.dates
        closes = self.closes
        while idx < n and dates[idx] <= end:
            if closes[idx] > 0:
                return True
            idx += 1
        return False

    def cursor(self) -> PriceCursor:
        return PriceCursor(self.dates, self.closes)

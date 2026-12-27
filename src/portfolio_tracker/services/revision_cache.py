"""Bounded LRU + single-flight cache keyed by exact PortfolioRevision tokens.

Two tiers live here:
  * ``domain_cache``   — immutable domain projections (detached account ledgers,
                         verified provenance digest sets, current books).
                         NEVER store live SQLAlchemy ORM objects here.
  * ``response_cache`` — serialized HTTP GET ``/api/v1/*`` response payloads
                         keyed by ``(engine_id, input_fingerprint, local_date,
                         market_day, path, query)``.

Single-flight coalescing ensures N concurrent identical cold requests execute
the underlying computation exactly once.
"""

from __future__ import annotations

import threading
from collections import OrderedDict
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any, TypeVar

_T = TypeVar("_T")


class _InFlight:
    __slots__ = ("error", "event", "has_value", "value")

    def __init__(self) -> None:
        self.event = threading.Event()
        self.value: Any = None
        self.has_value: bool = False
        self.error: BaseException | None = None


class SingleFlightLRU:
    """Thread-safe bounded LRU cache with per-key single-flight deduplication."""

    def __init__(self, maxsize: int = 256) -> None:
        self._maxsize = maxsize
        self._lock = threading.Lock()
        self._entries: OrderedDict[object, Any] = OrderedDict()
        self._inflight: dict[object, _InFlight] = {}
        self.hits: int = 0
        self.misses: int = 0
        self.coalesced: int = 0

    def get(self, key: object) -> tuple[bool, Any]:
        with self._lock:
            if key in self._entries:
                self._entries.move_to_end(key)
                self.hits += 1
                return True, self._entries[key]
            return False, None

    def put(self, key: object, value: Any) -> None:
        with self._lock:
            self._entries[key] = value
            self._entries.move_to_end(key)
            while len(self._entries) > self._maxsize:
                self._entries.popitem(last=False)

    def compute_once(self, key: object, factory: Callable[[], _T]) -> _T:
        """Return cached value or execute ``factory`` once across concurrent callers."""
        while True:
            with self._lock:
                if key in self._entries:
                    self._entries.move_to_end(key)
                    self.hits += 1
                    return self._entries[key]  # type: ignore[no-any-return]
                flight = self._inflight.get(key)
                if flight is not None:
                    self.coalesced += 1
                    is_owner = False
                else:
                    flight = _InFlight()
                    self._inflight[key] = flight
                    self.misses += 1
                    is_owner = True

            if not is_owner:
                flight.event.wait()
                if flight.error is not None:
                    raise flight.error
                if flight.has_value:
                    return flight.value  # type: ignore[no-any-return]
                continue

            try:
                value = factory()
            except BaseException as exc:
                with self._lock:
                    flight.error = exc
                    self._inflight.pop(key, None)
                    flight.event.set()
                raise
            else:
                with self._lock:
                    flight.value = value
                    flight.has_value = True
                    self._entries[key] = value
                    self._entries.move_to_end(key)
                    while len(self._entries) > self._maxsize:
                        self._entries.popitem(last=False)
                    self._inflight.pop(key, None)
                    flight.event.set()
                return value

    def clear(self) -> None:
        with self._lock:
            self._entries.clear()
            self.hits = 0
            self.misses = 0
            self.coalesced = 0


@dataclass(frozen=True)
class CachedHttpResponse:
    status_code: int
    body: bytes
    media_type: str
    etag: str
    revision: str


domain_cache = SingleFlightLRU(maxsize=256)
response_cache = SingleFlightLRU(maxsize=256)


def clear_all_revision_caches() -> None:
    """Reset both domain and response revision caches (primarily for tests)."""
    domain_cache.clear()
    response_cache.clear()

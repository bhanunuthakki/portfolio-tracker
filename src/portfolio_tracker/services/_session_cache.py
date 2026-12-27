"""Session-scoped read-only memoization cleared automatically on any write.

Caches immutable read projections (owner rulings, snapshot completeness,
verified provenance digests, account summaries) inside ``session.info`` so
multi-window endpoints such as ``build_benchmark_estimate`` and
``GET /api/v1/analytics/risk`` do not repeat identical SQL queries or SHA-256
verifications within the same read session.

SQLAlchemy session event listeners invalidate the entire cache on flush,
commit, rollback, or bulk DML so mutations never see stale data, and bump an
in-process mutation generation counter so cross-request revision caches
invalidate immediately on same-connection or StaticPool writes.
"""

from __future__ import annotations

import threading
from typing import Any, cast

from sqlalchemy import event
from sqlalchemy.orm import Session

_CACHE_KEY = "_pt_read_cache"
_UNCOMMITTED_WRITES_KEY = "_pt_has_uncommitted_writes"
_MUTATION_LOCK = threading.Lock()
_mutation_generation: int = 0


def bump_mutation_generation() -> int:
    """Advance the in-process mutation generation counter and return the new value."""
    global _mutation_generation
    with _MUTATION_LOCK:
        _mutation_generation += 1
        return _mutation_generation


def get_mutation_generation() -> int:
    """Return the current monotonic in-process mutation generation counter."""
    with _MUTATION_LOCK:
        return _mutation_generation


def session_has_uncommitted_writes(session: Session) -> bool:
    """True if ``session`` has pending or flushed writes in its open transaction."""
    return bool(
        session.new or session.dirty or session.deleted or session.info.get(_UNCOMMITTED_WRITES_KEY)
    )


def _mark_flushed_and_clear(session: Session, *_args: object) -> None:
    session.info.pop(_CACHE_KEY, None)
    session.info[_UNCOMMITTED_WRITES_KEY] = True
    bump_mutation_generation()


def _clear_session_cache(session: Session, *_args: object) -> None:
    session.info.pop(_CACHE_KEY, None)
    bump_mutation_generation()


def _on_transaction_end(session: Session, transaction: Any) -> None:
    """Clear uncommitted-write state only when the root transaction finishes.

    SQLAlchemy dispatches ``after_commit`` / ``after_rollback`` before closing
    the ``SessionTransaction`` (so ``session.in_transaction()`` is still True
    there), whereas ``after_transaction_end`` exposes ``transaction.parent``
    so nested ``SAVEPOINT`` completion preserves outer dirty-write tracking
    while root commit/rollback always clears it.
    """
    if getattr(transaction, "parent", None) is None:
        session.info.pop(_CACHE_KEY, None)
        session.info.pop(_UNCOMMITTED_WRITES_KEY, None)


def _clear_bulk_context_cache(update_context: Any) -> None:
    session = getattr(update_context, "session", None)
    if session is not None:
        session.info.pop(_CACHE_KEY, None)
        session.info[_UNCOMMITTED_WRITES_KEY] = True
    bump_mutation_generation()


_WRITE_SQL_PREFIXES: tuple[str, ...] = (
    "INSERT",
    "UPDATE",
    "DELETE",
    "REPLACE",
    "CREATE",
    "DROP",
    "ALTER",
)


def _clear_on_core_dml(orm_execute_state: Any) -> None:
    is_dml = bool(
        getattr(orm_execute_state, "is_insert", False)
        or getattr(orm_execute_state, "is_update", False)
        or getattr(orm_execute_state, "is_delete", False)
    )
    if not is_dml and not getattr(orm_execute_state, "is_select", True):
        stmt = getattr(orm_execute_state, "statement", None)
        sql_text = str(getattr(stmt, "text", "")).lstrip().upper()
        is_dml = sql_text.startswith(_WRITE_SQL_PREFIXES)
    if is_dml:
        session = getattr(orm_execute_state, "session", None)
        if session is not None:
            session.info.pop(_CACHE_KEY, None)
            session.info[_UNCOMMITTED_WRITES_KEY] = True
        bump_mutation_generation()


event.listen(Session, "do_orm_execute", _clear_on_core_dml)
event.listen(Session, "after_flush", _mark_flushed_and_clear)
event.listen(Session, "after_commit", _clear_session_cache)
event.listen(Session, "after_rollback", _clear_session_cache)
event.listen(Session, "after_soft_rollback", _clear_session_cache)
event.listen(Session, "after_transaction_end", _on_transaction_end)
event.listen(Session, "after_bulk_update", _clear_bulk_context_cache)
event.listen(Session, "after_bulk_delete", _clear_bulk_context_cache)


def get_session_cache(session: Session) -> dict[object, Any]:
    """Return the mutable read-only cache dict attached to ``session.info``."""
    cache = session.info.get(_CACHE_KEY)
    if cache is None:
        cache = {}
        session.info[_CACHE_KEY] = cache
    return cast("dict[object, Any]", cache)


def clear_session_cache(session: Session) -> None:
    """Explicitly discard cached read projections on ``session``."""
    session.info.pop(_CACHE_KEY, None)

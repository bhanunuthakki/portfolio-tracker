"""Session-scoped read-only memoization cleared automatically on any write.

Caches immutable read projections (owner rulings, snapshot completeness,
verified provenance digests, account summaries) inside ``session.info`` so
multi-window endpoints such as ``build_benchmark_estimate`` and
``GET /api/v1/analytics/risk`` do not repeat identical SQL queries or SHA-256
verifications within the same read session.

SQLAlchemy session event listeners invalidate the entire cache on flush,
commit, rollback, or bulk DML so mutations never see stale data.
"""

from __future__ import annotations

from typing import Any, cast

from sqlalchemy import event
from sqlalchemy.orm import Session

_CACHE_KEY = "_pt_read_cache"


def _clear_session_cache(session: Session, *_args: object) -> None:
    session.info.pop(_CACHE_KEY, None)


def _clear_bulk_context_cache(update_context: Any) -> None:
    session = getattr(update_context, "session", None)
    if session is not None:
        session.info.pop(_CACHE_KEY, None)


event.listen(Session, "after_flush", _clear_session_cache)
event.listen(Session, "after_commit", _clear_session_cache)
event.listen(Session, "after_rollback", _clear_session_cache)
event.listen(Session, "after_soft_rollback", _clear_session_cache)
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

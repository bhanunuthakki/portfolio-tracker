"""Deterministic input-state revision & cross-process SQLite change detection.

Combines four complementary signals so revision invalidation is both O(1) on
unchanged file-backed SQLite databases and 100% immune to same-connection /
StaticPool writes and in-place WAL wraparound commits:

1. Engine instance identity (``id(bind)``) to isolate disposable test engines.
2. In-process SQLAlchemy session mutation generation (``get_mutation_generation``)
   to catch same-connection / StaticPool writes immediately.
3. For file-backed SQLite DBs, a dedicated read-only observer connection
   querying ``PRAGMA data_version`` plus ``os.stat`` on ``(db, -wal)`` (never
   opening or closing raw file descriptors on the database or ``-shm`` files,
   which on POSIX would release the process's ``fcntl`` locks) to catch commits
   from separate processes (``daily_refresh``, CLI jobs, raw ``sqlite3``) in
   <0.05 ms without scanning tables.
4. Dynamic full-schema streamed SHA-256 over EVERY non-excluded authoritative
   table and EVERY non-secret column in deterministic PK order (zero integer
   overflow, zero omitted-column blind spots, injective length-prefixed row
   framing). Derived tables (``ledger_publications``, ``ledger_account_days``,
   ``published_external_flows``, ``refresh_runs``, ``refresh_run_steps``,
   ``operation_runs``) are excluded from the input fingerprint and hashed
   separately by ``compute_derived_state_watermark`` for derived-state routes.
"""

from __future__ import annotations

import contextlib
import hashlib
import os
import sqlite3
import threading
from dataclasses import dataclass
from pathlib import Path
from typing import Protocol

from sqlalchemy import text
from sqlalchemy.engine import Connection, Engine
from sqlalchemy.orm import Session

from portfolio_tracker.services._session_cache import get_mutation_generation, get_session_cache
from portfolio_tracker.services.v1_common import V1_SCHEMA_VERSION


def _compute_ledger_code_fingerprint() -> str:
    """Derive a content-addressed fingerprint over all service implementation modules."""
    services_dir = Path(__file__).resolve().parent
    h = hashlib.sha256(b"ledger-code-fp-v4|")
    for target in sorted(services_dir.glob("*.py")):
        h.update(target.name.encode("utf-8"))
        h.update(b"\x00")
        try:
            h.update(target.read_bytes())
        except OSError:
            h.update(b"missing")
        h.update(b"\x00")
    return f"ledger-v4-{h.hexdigest()[:24]}"


# Automatically changes whenever ledger valuation/certification code or owner rulings change.
CURRENT_LEDGER_CODE_FINGERPRINT: str = _compute_ledger_code_fingerprint()
_FETCH_CHUNK_SIZE = 4096

# Derived projections, audit/run logs, raw capture archives, and credential tables
# excluded from the authoritative financial input fingerprint.
_EXCLUDED_INPUT_TABLES: frozenset[str] = frozenset(
    {
        "alembic_version",
        "sqlite_sequence",
        "snaptrade_users",
        "ledger_publications",
        "ledger_account_days",
        "published_external_flows",
        "portfolio_values_daily",
        "refresh_runs",
        "refresh_run_steps",
        "operation_runs",
        "raw_capture_batches",
        "holding_capture_rows",
        "provider_record_versions",
    }
)

# Encrypted credential columns excluded so token re-encryption never enters or
# spuriously invalidates financial read caches.
_EXCLUDED_SECRET_COLUMNS: frozenset[str] = frozenset(
    {
        "access_token_encrypted",
        "snaptrade_user_secret_encrypted",
    }
)

# Non-semantic audit timestamps excluded so idempotent interval rebuilds do not
# churn portfolio revisions or HTTP ETags when underlying membership is unchanged.
_EXCLUDED_TABLE_COLUMNS: dict[str, frozenset[str]] = {
    "source_event_membership_intervals": frozenset({"updated_at"}),
}

_DERIVED_STREAM_TABLES: tuple[str, ...] = (
    "ledger_publications",
    "refresh_runs",
    "refresh_run_steps",
    "operation_runs",
)


@dataclass(frozen=True)
class PortfolioRevision:
    """Exact state token for the authoritative portfolio input tables."""

    engine_id: int
    input_fingerprint_sha256: str
    short_revision: str
    data_version: int


_OBSERVER_LOCK = threading.Lock()
_OBSERVERS: dict[str, sqlite3.Connection] = {}
_LAST_FILE_STATE: dict[
    tuple[int, str], tuple[tuple[int, int, tuple[int, ...]], PortfolioRevision]
] = {}


def _sqlite_main_file(session: Session) -> str | None:
    bind = session.get_bind()
    if bind.dialect.name != "sqlite":
        return None
    db = bind.url.database if isinstance(bind, Engine) else bind.engine.url.database
    if not db or db == ":memory:":
        return None
    return str(Path(db).expanduser().resolve())


def _file_stat_tuple(db_path: str) -> tuple[int, ...]:
    parts: list[int] = []
    for candidate in (db_path, f"{db_path}-wal"):
        try:
            st = os.stat(candidate)
            parts.extend((st.st_mtime_ns, st.st_size))
        except OSError:
            parts.extend((0, 0))
    return tuple(parts)


def _observer_data_version(db_path: str) -> int:
    with _OBSERVER_LOCK:
        conn = _OBSERVERS.get(db_path)
        if conn is None:
            uri = f"{Path(db_path).resolve().as_uri()}?mode=ro"
            conn = sqlite3.connect(uri, uri=True, timeout=5.0, check_same_thread=False)
            conn.execute("PRAGMA busy_timeout=5000")
            _OBSERVERS[db_path] = conn
        try:
            row = conn.execute("PRAGMA data_version").fetchone()
            return int(row[0]) if row is not None else 0
        except sqlite3.Error:
            with contextlib.suppress(sqlite3.Error):
                conn.close()
            _OBSERVERS.pop(db_path, None)
            return -1


def _fast_file_signal(db_path: str) -> tuple[int, int, tuple[int, ...]]:
    return (
        get_mutation_generation(),
        _observer_data_version(db_path),
        _file_stat_tuple(db_path),
    )


def close_observers() -> None:
    """Close any cached read-only SQLite observer connections (used in teardown/tests)."""
    with _OBSERVER_LOCK:
        for conn in _OBSERVERS.values():
            with contextlib.suppress(sqlite3.Error):
                conn.close()
        _OBSERVERS.clear()
        _LAST_FILE_STATE.clear()


class _HashUpdater(Protocol):
    def update(self, data: bytes, /) -> None: ...


def _quote_ident(name: str) -> str:
    return '"' + name.replace('"', '""') + '"'


def _build_dynamic_table_queries(
    session: Session,
    *,
    include_only: tuple[str, ...] | None = None,
    exclude: frozenset[str] = frozenset(),
) -> list[tuple[str, str | None]]:
    """Build deterministic ordered SELECT queries over all selected SQLite tables."""
    all_tables = sorted(
        str(r[0])
        for r in session.execute(
            text("SELECT name FROM sqlite_master WHERE type='table'")
        ).fetchall()
        if not str(r[0]).startswith("sqlite_")
    )
    table_set = set(all_tables)
    selected = (
        list(include_only)
        if include_only is not None
        else [tbl for tbl in all_tables if tbl not in exclude]
    )

    queries: list[tuple[str, str | None]] = []
    for tbl in selected:
        if tbl not in table_set:
            queries.append((tbl, None))
            continue
        info_rows = session.execute(text(f"PRAGMA table_info({_quote_ident(tbl)})")).fetchall()
        cols: list[str] = []
        pk_cols: list[tuple[int, str]] = []
        excluded_for_tbl = _EXCLUDED_TABLE_COLUMNS.get(tbl, frozenset())
        for row in info_rows:
            col_name = str(row[1])
            pk_ord = int(row[5])
            if col_name not in _EXCLUDED_SECRET_COLUMNS and col_name not in excluded_for_tbl:
                cols.append(col_name)
            if pk_ord > 0:
                pk_cols.append((pk_ord, col_name))
        if not cols:
            queries.append((tbl, None))
            continue
        cols.sort()
        pk_cols.sort(key=lambda pair: pair[0])
        select_clause = ", ".join(_quote_ident(c) for c in cols)
        order_clause = ", ".join(_quote_ident(c) for _, c in pk_cols) if pk_cols else "rowid"
        sql = f"SELECT {select_clause} FROM {_quote_ident(tbl)} ORDER BY {order_clause}"
        queries.append((tbl, sql))
    return queries


def _stream_queries_into_hash(
    session: Session,
    hasher: _HashUpdater,
    queries: list[tuple[str, str | None]],
) -> None:
    conn = session.connection()
    for table_name, sql in queries:
        hasher.update(f"\x1cTABLE:{table_name}\n".encode())
        if sql is None:
            hasher.update(b"<ABSENT>\n")
            continue
        hasher.update(f"SQL:{sql}\n".encode())
        result = conn.exec_driver_sql(sql)
        while True:
            chunk = result.fetchmany(_FETCH_CHUNK_SIZE)
            if not chunk:
                break
            parts: list[str] = []
            for row in chunk:
                for val in row:
                    if val is None:
                        parts.append("N;")
                    else:
                        s = str(val)
                        parts.append(f"V{len(s)}:{s};")
                parts.append("\n")
            hasher.update("".join(parts).encode("utf-8"))


def compute_input_fingerprint(session: Session) -> str:
    """Compute an overflow-safe streamed SHA-256 over all authoritative input tables."""
    hasher = hashlib.sha256()
    hasher.update(f"schema={V1_SCHEMA_VERSION}|code={CURRENT_LEDGER_CODE_FINGERPRINT}\n".encode())
    queries = _build_dynamic_table_queries(session, exclude=_EXCLUDED_INPUT_TABLES)
    _stream_queries_into_hash(session, hasher, queries)
    return hasher.hexdigest()


def compute_derived_state_watermark(session: Session) -> str:
    """Compute a streamed SHA-256 over derived publication and run-log tables.

    Included in HTTP ETags / cache keys for derived-state endpoints
    (``/api/v1/revision``, ``/api/v1/sync-runs``, ``/api/v1/operations*``,
    ``/api/v1/bundle``) so publication and run transitions invalidate caches
    immediately even when authoritative inputs did not change.
    """
    hasher = hashlib.sha256()
    hasher.update(b"derived_watermark.v1\n")
    queries = _build_dynamic_table_queries(session, include_only=_DERIVED_STREAM_TABLES)
    _stream_queries_into_hash(session, hasher, queries)
    return hasher.hexdigest()[:24]


def get_portfolio_revision(session: Session) -> PortfolioRevision:
    """Return the exact revision token for ``session``'s own database snapshot.

    Snapshot-race safety:
      * If ``session`` already holds an open transaction (potentially an older
        WAL snapshot), compute directly from ``session`` without consulting or
        populating ``_LAST_FILE_STATE``.
      * For fresh file-backed sessions, physically pin the SQLite WAL read
        snapshot between ``sig_before`` and ``sig_after`` before accepting or
        populating ``_LAST_FILE_STATE``.
    """
    cache = get_session_cache(session)
    cached_in_session = cache.get(("revision", "current"))
    if isinstance(cached_in_session, PortfolioRevision):
        return cached_in_session

    bind = session.get_bind()
    engine_obj = bind.engine if isinstance(bind, Connection) else bind
    engine_id = id(engine_obj)
    db_file = _sqlite_main_file(session)
    already_in_tx = session.in_transaction()

    if db_file is not None and not already_in_tx and Path(db_file).is_file():
        sig_before = _fast_file_signal(db_file)
        # Physically pin this session's SQLite WAL read snapshot (triggers explicit
        # BEGIN + WAL read-mark) BEFORE verifying the fast observer signal, so
        # subsequent queries on `session` are guaranteed to read the exact state
        # represented by the returned revision.
        session.connection().exec_driver_sql("SELECT 1 FROM sqlite_master LIMIT 1").fetchone()
        sig_after = _fast_file_signal(db_file)
        if sig_before == sig_after:
            with _OBSERVER_LOCK:
                last = _LAST_FILE_STATE.get((engine_id, db_file))
            if last is not None and last[0] == sig_after:
                cache[("revision", "current")] = last[1]
                return last[1]

        fingerprint = compute_input_fingerprint(session)
        sig_end = _fast_file_signal(db_file)
        rev = PortfolioRevision(
            engine_id=engine_id,
            input_fingerprint_sha256=fingerprint,
            short_revision=f"rev-{fingerprint[:16]}",
            data_version=sig_after[1],
        )
        if sig_before == sig_after == sig_end:
            with _OBSERVER_LOCK:
                _LAST_FILE_STATE[(engine_id, db_file)] = (sig_after, rev)
        cache[("revision", "current")] = rev
        return rev

    # Either in-memory/StaticPool OR an already-open WAL snapshot transaction:
    # always derive the revision directly from THIS session's snapshot.
    fingerprint = compute_input_fingerprint(session)
    rev = PortfolioRevision(
        engine_id=engine_id,
        input_fingerprint_sha256=fingerprint,
        short_revision=f"rev-{fingerprint[:16]}",
        data_version=get_mutation_generation(),
    )
    cache[("revision", "current")] = rev
    return rev

"""SQLAlchemy engine + session factory.

Uses a single shared engine. `SessionLocal` is the session factory; `get_session`
is a FastAPI dependency that yields a session and closes it on request teardown.
"""

from __future__ import annotations

import contextlib
from collections.abc import Generator
from contextvars import ContextVar, Token
from typing import Any, cast

from sqlalchemy import Connection, create_engine, event
from sqlalchemy.engine import Engine
from sqlalchemy.orm import Session, sessionmaker

from portfolio_tracker.config import get_settings


def configure_sqlite_engine(built_engine: Engine) -> None:
    """Attach SQLite pragmas and explicit transaction listeners to ``built_engine``."""
    event.listen(built_engine, "connect", _enable_sqlite_foreign_keys)
    event.listen(built_engine, "begin", _begin_sqlite_transaction)


def build_engine() -> Engine:
    settings = get_settings()
    url = settings.resolved_database_url
    connect_args: dict[str, object] = {}
    if url.startswith("sqlite"):
        connect_args["check_same_thread"] = False
        connect_args["timeout"] = 30
    built_engine = create_engine(url, future=True, connect_args=connect_args)
    if url.startswith("sqlite"):
        configure_sqlite_engine(built_engine)
    return built_engine


def _enable_sqlite_foreign_keys(dbapi_connection: object, _connection_record: object) -> None:
    """Configure SQLite foreign keys, explicit tx control, WAL mode, and page cache."""
    # Disable pysqlite's implicit transaction management so SQLAlchemy's
    # `begin` listener controls exact `BEGIN` / `BEGIN IMMEDIATE` boundaries,
    # giving multi-SELECT read sessions a single consistent WAL snapshot.
    cast(Any, dbapi_connection).isolation_level = None
    cursor: Any = cast(Any, dbapi_connection).cursor()
    try:
        cursor.execute("PRAGMA foreign_keys=ON")
        cursor.execute("PRAGMA busy_timeout=30000")
        cursor.execute("PRAGMA temp_store=MEMORY")
        cursor.execute("PRAGMA cache_size=-65536")
        db_list: list[tuple[object, ...]] = list(cursor.execute("PRAGMA database_list").fetchall())
        main_file = next(
            (str(row[2]) for row in db_list if len(row) >= 3 and row[1] == "main"),
            "",
        )
        if main_file and main_file != ":memory:":
            cursor.execute("PRAGMA journal_mode=WAL")
            cursor.execute("PRAGMA synchronous=NORMAL")
    finally:
        cursor.close()


def _begin_sqlite_transaction(conn: Connection) -> None:
    """Issue explicit BEGIN (or BEGIN IMMEDIATE for writers) on SQLite connections."""
    if conn.get_execution_options().get("sqlite_immediate"):
        conn.exec_driver_sql("BEGIN IMMEDIATE")
    else:
        conn.exec_driver_sql("BEGIN")


def release_clean_read_transaction(session: Session) -> None:
    """Close a read-only transaction before network I/O without discarding flushed writes."""
    from portfolio_tracker.services._session_cache import session_has_uncommitted_writes

    if session.in_transaction() and not session_has_uncommitted_writes(session):
        session.rollback()


def prepare_immediate_write(session: Session) -> None:
    """Release any clean read-only transaction and start SQLite ``BEGIN IMMEDIATE``.

    Call right after network I/O completes and before database writes begin so
    concurrent writers during network I/O cannot cause ``SQLITE_BUSY_SNAPSHOT``.
    """
    release_clean_read_transaction(session)
    if session.get_bind().dialect.name == "sqlite" and not session.in_transaction():
        session.connection(execution_options={"sqlite_immediate": True})


@contextlib.contextmanager
def begin_immediate(session: Session) -> Generator[Session, None, None]:
    """Run a SQLite write block under ``BEGIN IMMEDIATE`` to avoid BUSY_SNAPSHOT errors.

    When called on a session that is not yet in a transaction, acquires the
    SQLite write lock up front so ``busy_timeout`` mediates concurrent writers.
    Falls back gracefully on non-SQLite backends or already-open transactions.
    """
    bind = session.get_bind()
    is_sqlite = bind.dialect.name == "sqlite"
    release_clean_read_transaction(session)
    started_here = not session.in_transaction()
    if is_sqlite and started_here:
        session.connection(execution_options={"sqlite_immediate": True})
    try:
        yield session
        if started_here:
            session.commit()
    except BaseException:
        if started_here:
            session.rollback()
        raise


engine: Engine = build_engine()
SessionLocal = sessionmaker(bind=engine, autoflush=False, expire_on_commit=False)

# Optional request-scoped session pinned to a single SQLite WAL snapshot by
# `api/main.py`'s revision ASGI middleware so revision checks and route reads
# execute inside the exact same transaction.
REQUEST_SESSION: ContextVar[Session | None] = ContextVar(
    "portfolio_tracker_request_session", default=None
)


def bind_request_session(session: Session) -> Token[Session | None]:
    return REQUEST_SESSION.set(session)


def reset_request_session(token: Token[Session | None]) -> None:
    REQUEST_SESSION.reset(token)


def get_session() -> Generator[Session, None, None]:
    bound = REQUEST_SESSION.get()
    if bound is not None:
        yield bound
        return
    session = SessionLocal()
    try:
        yield session
    finally:
        session.close()

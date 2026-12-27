"""SQLite WAL snapshot isolation, BEGIN IMMEDIATE writes, and exact financial column types."""

from __future__ import annotations

import threading
import time
from datetime import UTC, date, datetime
from decimal import Decimal
from pathlib import Path

import pytest
from sqlalchemy import create_engine, select, text
from sqlalchemy.orm import Session, sessionmaker

from portfolio_tracker.db import (
    begin_immediate,
    configure_sqlite_engine,
    prepare_immediate_write,
    release_clean_read_transaction,
)
from portfolio_tracker.services._session_cache import session_has_uncommitted_writes
from portfolio_tracker.models import (
    Base,
    HoldingCaptureRow,
    LedgerAccountDay,
    PolicyState,
    PolicyWeight,
    RawCaptureBatch,
    Security,
)


def test_wal_reader_sees_atomic_multi_table_snapshot(tmp_path: Path) -> None:
    """Under explicit BEGIN + WAL, a reader never sees half of a multi-table commit."""
    db_path = tmp_path / "isolation.db"
    engine = create_engine(
        f"sqlite:///{db_path.as_posix()}",
        future=True,
        connect_args={"check_same_thread": False, "timeout": 30},
    )
    configure_sqlite_engine(engine)
    Base.metadata.create_all(engine)
    session_factory = sessionmaker(bind=engine, autoflush=False, expire_on_commit=False)

    now = datetime(2026, 7, 23, 6, 0, tzinfo=UTC)
    with session_factory() as s, begin_immediate(s):
        s.add(PolicyWeight(ticker="VOO", weight_bps=1, notes="v1", updated_at=now))
        s.add(
            PolicyState(
                singleton_id=1,
                revision=1,
                source="operator",
                as_of=now,
                benchmark_status="current",
                updated_at=now,
            )
        )

    with engine.connect() as conn:
        journal_mode = str(conn.execute(text("PRAGMA journal_mode")).scalar_one()).lower()
    assert journal_mode == "wal"

    stop_writer = threading.Event()
    writer_errors: list[BaseException] = []

    def writer() -> None:
        try:
            rev = 1
            while not stop_writer.is_set() and rev < 120:
                rev += 1
                with session_factory() as ws, begin_immediate(ws):
                    pw = ws.get(PolicyWeight, "VOO")
                    ps = ws.get(PolicyState, 1)
                    assert pw is not None and ps is not None
                    pw.weight_bps = rev
                    ps.revision = rev
                time.sleep(0.001)
        except BaseException as exc:  # pragma: no cover
            writer_errors.append(exc)

    thread = threading.Thread(target=writer)
    thread.start()
    torn_reads = 0
    try:
        for _ in range(50):
            with session_factory() as rs:
                pw = rs.get(PolicyWeight, "VOO")
                time.sleep(0.001)
                ps = rs.get(PolicyState, 1)
                assert pw is not None and ps is not None
                if pw.weight_bps != ps.revision:
                    torn_reads += 1
    finally:
        stop_writer.set()
        thread.join(timeout=10)
        engine.dispose()

    assert not writer_errors
    assert torn_reads == 0


def test_begin_immediate_commits_and_rolls_back(tmp_path: Path) -> None:
    db_path = tmp_path / "immediate.db"
    engine = create_engine(
        f"sqlite:///{db_path.as_posix()}",
        future=True,
        connect_args={"check_same_thread": False, "timeout": 30},
    )
    configure_sqlite_engine(engine)
    Base.metadata.create_all(engine)
    session_factory = sessionmaker(bind=engine, autoflush=False, expire_on_commit=False)
    now = datetime(2026, 7, 23, 6, 0, tzinfo=UTC)

    try:
        with session_factory() as s, begin_immediate(s):
            s.add(PolicyWeight(ticker="VOO", weight_bps=6000, notes=None, updated_at=now))

        with pytest.raises(RuntimeError, match="boom"), session_factory() as s, begin_immediate(s):
            s.add(PolicyWeight(ticker="QQQ", weight_bps=4000, notes=None, updated_at=now))
            raise RuntimeError("boom")

        with session_factory() as s:
            tickers = list(s.scalars(select(PolicyWeight.ticker).order_by(PolicyWeight.ticker)))
        assert tickers == ["VOO"]
    finally:
        engine.dispose()


def test_money_micros_and_exact_decimal_text_roundtrip_and_sql_sum(tmp_path: Path) -> None:
    """MoneyMicros supports exact integer SQL SUM() with zero binary float drift;
    ExactDecimalText preserves 10-decimal quantities losslessly."""
    db_path = tmp_path / "exact_types.db"
    engine = create_engine(f"sqlite:///{db_path.as_posix()}", future=True)
    configure_sqlite_engine(engine)
    Base.metadata.create_all(engine)
    now = datetime(2026, 7, 23, 6, 0, tzinfo=UTC)

    try:
        with Session(engine) as s:
            # 100 rows of $0.10 + $0.20 = $0.30 (classic IEEE-754 float trap)
            for idx in range(1, 101):
                s.add(
                    LedgerAccountDay(
                        account_id=idx,
                        market_day=date(2026, 7, 22),
                        method="snapshot",
                        value_micros=Decimal("0.10") + Decimal("0.20"),
                        cash_micros=Decimal("1234567.890123"),
                        error_micros=Decimal("0.000001"),
                        unbounded=False,
                        observation_key=None,
                        positions_json="{}",
                        position_values_json="{}",
                        faults_json="[]",
                    )
                )

            sec = Security(plaid_security_id="sec-exact", ticker="EXCT", is_cash_equivalent=False)
            s.add(sec)
            s.flush()
            batch = RawCaptureBatch(
                provider="plaid",
                endpoint="holdings",
                account_id=None,
                provider_account_id="pa-1",
                captured_at=now,
                market_day=date(2026, 7, 22),
                market_day_basis="captured_at",
                in_us_session=False,
                is_complete=True,
                cash_semantics="unknown",
                payload_sha256="a" * 64,
                sanitized_payload_json="[]",
            )
            s.add(batch)
            s.flush()
            wide_qty = Decimal("123456.1234567891")
            s.add(
                HoldingCaptureRow(
                    capture_id=batch.capture_id,
                    security_id=sec.security_id,
                    quantity=wide_qty,
                    quantity_unit="shares",
                    price_micros=Decimal("99.987654"),
                    value_micros=Decimal("12344088.316873"),
                    cost_basis_micros=Decimal("10000000.000001"),
                    currency="USD",
                )
            )
            s.commit()

        with Session(engine) as s:
            raw_sum_micros = s.execute(
                text("SELECT SUM(value_micros) FROM ledger_account_days")
            ).scalar_one()
            assert raw_sum_micros == 30_000_000  # Exact $30.000000 in integer micros

            one_day = s.get(LedgerAccountDay, (1, date(2026, 7, 22)))
            assert one_day is not None
            assert one_day.value_micros == Decimal("0.300000")
            assert one_day.cash_micros == Decimal("1234567.890123")
            assert one_day.error_micros == Decimal("0.000001")

            hrow = s.scalars(select(HoldingCaptureRow)).one()
            assert hrow.quantity == wide_qty
            assert hrow.price_micros == Decimal("99.987654")
            assert hrow.cost_basis_micros == Decimal("10000000.000001")
    finally:
        engine.dispose()


def test_reused_session_clears_dirty_flag_on_commit_and_preserves_across_savepoint(
    tmp_path: Path,
) -> None:
    """After root commit, a reused session must clear _pt_has_uncommitted_writes so
    subsequent clean reads release their snapshot before network I/O and acquire
    BEGIN IMMEDIATE without SQLITE_BUSY_SNAPSHOT when a concurrent writer commits.
    Conversely, rolling back a nested SAVEPOINT must keep dirty tracking intact."""
    import sqlite3

    db_path = tmp_path / "reused_session.db"
    engine = create_engine(
        f"sqlite:///{db_path.as_posix()}",
        future=True,
        connect_args={"check_same_thread": False, "timeout": 30},
    )
    configure_sqlite_engine(engine)
    Base.metadata.create_all(engine)
    session_factory = sessionmaker(bind=engine, autoflush=False, expire_on_commit=False)
    now = datetime(2026, 7, 23, 6, 0, tzinfo=UTC)

    try:
        with session_factory() as s:
            # 1. Item 1 write + commit on a reused session
            prepare_immediate_write(s)
            s.add(PolicyWeight(ticker="VOO", weight_bps=5000, notes="item1", updated_at=now))
            s.flush()
            assert session_has_uncommitted_writes(s) is True

            # Nested SAVEPOINT rollback inside dirty outer tx MUST keep outer dirty flag True
            with pytest.raises(RuntimeError, match="inner"), s.begin_nested():
                s.add(PolicyWeight(ticker="BAD", weight_bps=1, notes="bad", updated_at=now))
                s.flush()
                raise RuntimeError("inner")
            assert session_has_uncommitted_writes(s) is True

            s.commit()
            # Root transaction ended -> dirty flag MUST be cleared
            assert session_has_uncommitted_writes(s) is False

            # 2. Item 2 clean read on the same reused session, then release before network I/O
            _ = s.get(PolicyWeight, "VOO")
            assert s.in_transaction() is True
            assert session_has_uncommitted_writes(s) is False
            release_clean_read_transaction(s)
            assert s.in_transaction() is False

            # Concurrent external connection commits while Item 2 is mid-fetch
            ext = sqlite3.connect(db_path)
            try:
                ext.execute(
                    "INSERT INTO policy_weights (ticker, weight_bps, notes, updated_at) "
                    "VALUES ('EXT', 1000, 'external', '2026-07-23 06:00:00')"
                )
                ext.commit()
            finally:
                ext.close()

            # 3. Item 2 acquires BEGIN IMMEDIATE and writes cleanly (zero BUSY_SNAPSHOT)
            prepare_immediate_write(s)
            s.add(PolicyWeight(ticker="QQQ", weight_bps=4000, notes="item2", updated_at=now))
            s.commit()

        with session_factory() as verify_s:
            tickers = list(verify_s.scalars(select(PolicyWeight.ticker).order_by(PolicyWeight.ticker)))
        assert tickers == ["EXT", "QQQ", "VOO"]
    finally:
        engine.dispose()

"""Revision fingerprinting, single-flight coalescing, ETag/304, 409 pinning, and WAL invalidation."""

from __future__ import annotations

import sqlite3
import subprocess
import sys
import threading
import time
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from pathlib import Path

from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import Session, sessionmaker

from portfolio_tracker.api.main import create_app
from portfolio_tracker.db import configure_sqlite_engine, get_session
from portfolio_tracker.models import (
    Account,
    Base,
    HoldingSnapshot,
    InvestmentTransaction,
    Item,
    RefreshRun,
    Security,
)
from portfolio_tracker.services.ledger_publication import publish_ledger
from portfolio_tracker.services.revision import (
    close_observers,
    compute_input_fingerprint,
    get_portfolio_revision,
)
from portfolio_tracker.services.revision_cache import SingleFlightLRU, clear_all_revision_caches


def test_single_flight_lru_coalesces_concurrent_threads() -> None:
    cache: SingleFlightLRU[str, dict[str, int]] = SingleFlightLRU(maxsize=16)
    barrier = threading.Barrier(16)
    calls = 0
    calls_lock = threading.Lock()
    results: list[dict[str, int]] = []
    errors: list[BaseException] = []

    def compute() -> dict[str, int]:
        nonlocal calls
        with calls_lock:
            calls += 1
        time.sleep(0.02)
        return {"value": 42}

    def worker() -> None:
        try:
            barrier.wait(timeout=5)
            results.append(cache.compute_once("shared-key", compute))
        except BaseException as exc:  # pragma: no cover
            errors.append(exc)

    threads = [threading.Thread(target=worker) for _ in range(16)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=10)

    assert not errors
    assert calls == 1
    assert len(results) == 16
    assert all(r is results[0] for r in results)


def _seed_file_db(db_path: Path) -> sessionmaker[Session]:
    engine = create_engine(
        f"sqlite:///{db_path.as_posix()}",
        future=True,
        connect_args={"check_same_thread": False, "timeout": 30},
    )
    configure_sqlite_engine(engine)
    Base.metadata.create_all(engine)
    factory = sessionmaker(bind=engine, autoflush=False, expire_on_commit=False)
    with factory() as s:
        item = Item(
            source="plaid",
            plaid_item_id="rev-item",
            institution_name="Example Broker",
            is_data_active=True,
            last_refreshed_at=datetime(2026, 7, 22, 12, 0, tzinfo=UTC),
        )
        s.add(item)
        s.flush()
        acct = Account(
            item_id=item.item_id,
            plaid_account_id="rev-acct",
            name="Brokerage",
            type="brokerage",
            subtype="brokerage",
        )
        sec = Security(plaid_security_id="rev-sec", ticker="AAAA", name="Alpha", type="cs")
        s.add_all([acct, sec])
        s.flush()
        s.add(
            HoldingSnapshot(
                snapshot_date=date(2026, 7, 23),
                account_id=acct.account_id,
                security_id=sec.security_id,
                quantity=Decimal("10"),
                institution_value=Decimal("1000"),
                cost_basis=Decimal("900"),
            )
        )
        s.commit()
    return factory


def test_http_etag_304_409_pinning_and_cross_process_invalidation(tmp_path: Path) -> None:
    clear_all_revision_caches()
    close_observers()
    db_path = tmp_path / "rev_cache.db"
    factory = _seed_file_db(db_path)

    app = create_app()

    def _override_session():
        with factory() as s:
            yield s

    app.dependency_overrides[get_session] = _override_session

    try:
        client = TestClient(app)

        # 1. First read returns ETag + X-Portfolio-Revision (cache miss), second hits cache.
        r1 = client.get("/api/v1/portfolio-snapshot")
        assert r1.status_code == 200
        etag1 = r1.headers["etag"]
        rev1 = r1.headers["x-portfolio-revision"]
        assert etag1.startswith('"') and etag1.endswith('"')
        assert rev1.startswith("rev-")
        assert Decimal(r1.json()["total_market_value"]) == Decimal("1000")

        r2 = client.get("/api/v1/portfolio-snapshot")
        assert r2.status_code == 200
        assert r2.headers["x-portfolio-cache"] == "hit"
        assert r2.content == r1.content

        # 2. If-None-Match returns 304 Not Modified with empty body.
        r304 = client.get("/api/v1/portfolio-snapshot", headers={"If-None-Match": etag1})
        assert r304.status_code == 304
        assert r304.content == b""
        assert r304.headers["etag"] == etag1
        assert r304.headers["x-portfolio-revision"] == rev1

        # 3. Matching X-Expected-Portfolio-Revision succeeds; mismatch returns 409 REVISION_CHANGED.
        r_ok = client.get(
            "/api/v1/portfolio-snapshot",
            headers={"X-Expected-Portfolio-Revision": rev1},
        )
        assert r_ok.status_code == 200

        r409 = client.get(
            "/api/v1/portfolio-snapshot",
            headers={"X-Expected-Portfolio-Revision": "rev-0000000000000000"},
        )
        assert r409.status_code == 409
        body409 = r409.json()
        assert body409["error"]["code"] == "REVISION_CHANGED"
        assert "detail" in body409

        # 4. Same-process SQLAlchemy commit immediately advances revision and invalidates cache.
        with factory() as s:
            snap = s.query(HoldingSnapshot).one()
            snap.institution_value = Decimal("1250")
            s.commit()
            rev_after_local = get_portfolio_revision(s).short_revision
        assert rev_after_local != rev1

        r_local = client.get("/api/v1/portfolio-snapshot", headers={"If-None-Match": etag1})
        assert r_local.status_code == 200
        assert r_local.headers["x-portfolio-revision"] == rev_after_local
        assert Decimal(r_local.json()["total_market_value"]) == Decimal("1250")
        etag2 = r_local.headers["etag"]

        # 5. External sqlite3 connection commit (simulating another OS process)
        #    immediately invalidates the observer and serves fresh values.
        ext = sqlite3.connect(db_path)
        try:
            ext.execute("UPDATE holdings_snapshots SET institution_value = 1500")
            ext.commit()
        finally:
            ext.close()

        r_ext = client.get("/api/v1/portfolio-snapshot", headers={"If-None-Match": etag2})
        assert r_ext.status_code == 200
        assert r_ext.headers["x-portfolio-revision"] != rev_after_local
        assert Decimal(r_ext.json()["total_market_value"]) == Decimal("1500")
    finally:
        close_observers()
        clear_all_revision_caches()
        engine = factory.kw["bind"]
        engine.dispose()


def test_fingerprint_no_overflow_on_multi_million_portfolio_and_detects_all_column_edits(
    tmp_path: Path,
) -> None:
    """Streamed SHA-256 never overflows SQLite int64 and catches every column edit."""
    close_observers()
    clear_all_revision_caches()
    db_path = tmp_path / "overflow_and_cols.db"
    factory = _seed_file_db(db_path)
    try:
        with factory() as s:
            acct = s.query(Account).one()
            sec = s.query(Security).one()
            # 1,000 days x $50,000,000 = $50B cumulative institution_value (> old int64 overflow threshold)
            s.add_all(
                [
                    HoldingSnapshot(
                        snapshot_date=date(2023, 1, 1) + timedelta(days=i),
                        account_id=acct.account_id,
                        security_id=sec.security_id,
                        quantity=Decimal("100000"),
                        quantity_unit="shares",
                        institution_price=Decimal("500.00"),
                        institution_value=Decimal("50000000.00"),
                        cost_basis=Decimal("40000000.00"),
                    )
                    for i in range(1000)
                ]
            )
            # Three transactions so we can mutate an INTERIOR transaction's date/name/type/subtype
            s.add_all(
                [
                    InvestmentTransaction(
                        plaid_investment_transaction_id="tx-1",
                        account_id=acct.account_id,
                        security_id=sec.security_id,
                        date=date(2026, 1, 1),
                        name="First",
                        quantity=Decimal(1),
                        amount=Decimal(100),
                        type="buy",
                        subtype="buy",
                        currency="USD",
                    ),
                    InvestmentTransaction(
                        plaid_investment_transaction_id="tx-2",
                        account_id=acct.account_id,
                        security_id=sec.security_id,
                        date=date(2026, 3, 15),
                        name="Middle",
                        quantity=Decimal(1),
                        amount=Decimal(100),
                        type="cash",
                        subtype="deposit",
                        currency="USD",
                    ),
                    InvestmentTransaction(
                        plaid_investment_transaction_id="tx-3",
                        account_id=acct.account_id,
                        security_id=sec.security_id,
                        date=date(2026, 7, 1),
                        name="Last",
                        quantity=Decimal(1),
                        amount=Decimal(100),
                        type="sell",
                        subtype="sell",
                        currency="USD",
                    ),
                ]
            )
            s.commit()

            def _fp() -> str:
                return compute_input_fingerprint(s)

            fp0 = _fp()
            assert len(fp0) == 64

            # Mutate interior transaction date (min/max dates unchanged)
            tx2 = s.get(InvestmentTransaction, "tx-2")
            assert tx2 is not None
            tx2.date = date(2026, 3, 16)
            s.flush()
            fp1 = _fp()
            assert fp1 != fp0

            # Mutate transaction name (same length!)
            tx2.name = "MiddlX"
            s.flush()
            fp2 = _fp()
            assert fp2 != fp1

            # Mutate transaction type & subtype (same length!)
            tx2.type = "fees"
            s.flush()
            fp3 = _fp()
            assert fp3 != fp2

            tx2.subtype = "deposiX"
            s.flush()
            fp4 = _fp()
            assert fp4 != fp3

            # Mutate holding institution_price & quantity_unit
            snap = s.query(HoldingSnapshot).filter_by(snapshot_date=date(2026, 7, 23)).one()
            snap.institution_price = Decimal("101.25")
            s.flush()
            fp5 = _fp()
            assert fp5 != fp4

            snap.quantity_unit = "underlying_units"
            s.flush()
            fp6 = _fp()
            assert fp6 != fp5

            # Mutate security option_contract_json (same length edit)
            sec.option_contract_json = '{"underlying_ticker":"AAAA"}'
            s.flush()
            fp7 = _fp()
            assert fp7 != fp6

            sec.option_contract_json = '{"underlying_ticker":"AAAB"}'
            s.flush()
            fp8 = _fp()
            assert fp8 != fp7
    finally:
        close_observers()
        clear_all_revision_caches()
        factory.kw["bind"].dispose()


def test_wal_snapshot_interleaving_does_not_poison_revision_cache(tmp_path: Path) -> None:
    """An older open WAL snapshot session never poisons or receives a newer cached revision."""
    close_observers()
    clear_all_revision_caches()
    db_path = tmp_path / "wal_race.db"
    factory = _seed_file_db(db_path)
    try:
        # Warm baseline revision
        with factory() as s0:
            rev_old = get_portfolio_revision(s0)

        # Open reader_old and start its WAL snapshot BEFORE writer commits
        with factory() as reader_old:
            val_before = reader_old.query(HoldingSnapshot).one().institution_value
            assert val_before == Decimal("1000")
            assert reader_old.in_transaction()

            # Separate writer commits a new value
            with factory() as writer:
                snap = writer.query(HoldingSnapshot).one()
                snap.institution_value = Decimal("2222")
                writer.commit()

            # Older open session MUST still compute its own old snapshot revision
            # and must NOT overwrite _LAST_FILE_STATE with rev_old.
            rev_from_old = get_portfolio_revision(reader_old)
            assert rev_from_old.input_fingerprint_sha256 == rev_old.input_fingerprint_sha256

            # Fresh reader MUST see the committed new revision immediately
            with factory() as reader_new:
                rev_new = get_portfolio_revision(reader_new)
                assert rev_new.input_fingerprint_sha256 != rev_old.input_fingerprint_sha256
    finally:
        close_observers()
        clear_all_revision_caches()
        factory.kw["bind"].dispose()


def test_derived_endpoints_invalidate_on_publication_and_run_completion(tmp_path: Path) -> None:
    """/revision, /sync-runs, and /bundle must not return stale 304s when derived tables change."""
    close_observers()
    clear_all_revision_caches()
    db_path = tmp_path / "derived_cache.db"
    factory = _seed_file_db(db_path)
    app = create_app()

    def _override():
        with factory() as s:
            yield s

    app.dependency_overrides[get_session] = _override
    try:
        client = TestClient(app)

        # 1. /api/v1/revision before publish_ledger -> ledger_published=False
        r1 = client.get("/api/v1/revision")
        assert r1.status_code == 200
        assert r1.json()["ledger_published"] is False
        etag_rev1 = r1.headers["etag"]

        # Publish ledger without changing any authoritative input table
        with factory() as s:
            publish_ledger(s, start_date=date(2026, 7, 22), end_date=date(2026, 7, 22))
            s.commit()

        r2 = client.get("/api/v1/revision", headers={"If-None-Match": etag_rev1})
        assert r2.status_code == 200
        assert r2.json()["ledger_published"] is True
        assert r2.headers["etag"] != etag_rev1

        # 2. /api/v1/sync-runs transitions running -> succeeded with unchanged inputs
        now = datetime(2026, 7, 23, 6, 0, tzinfo=UTC)
        with factory() as s:
            s.add(
                RefreshRun(
                    run_id="run-derived-1",
                    trigger_source="cli_daily_refresh",
                    status="running",
                    started_at=now,
                )
            )
            s.commit()

        sr1 = client.get("/api/v1/sync-runs")
        assert sr1.status_code == 200
        assert sr1.json()["runs"][0]["status"] == "running"
        etag_sr1 = sr1.headers["etag"]

        b1 = client.get("/api/v1/bundle", params={"include": "sync-runs"})
        assert b1.status_code == 200
        assert b1.json()["resources"]["sync-runs"]["runs"][0]["status"] == "running"
        etag_b1 = b1.headers["etag"]

        with factory() as s:
            run = s.get(RefreshRun, "run-derived-1")
            assert run is not None
            run.status = "succeeded"
            run.finished_at = now
            s.commit()

        sr2 = client.get("/api/v1/sync-runs", headers={"If-None-Match": etag_sr1})
        assert sr2.status_code == 200
        assert sr2.json()["runs"][0]["status"] == "succeeded"

        b2 = client.get(
            "/api/v1/bundle",
            params={"include": "sync-runs"},
            headers={"If-None-Match": etag_b1},
        )
        assert b2.status_code == 200
        assert b2.json()["resources"]["sync-runs"]["runs"][0]["status"] == "succeeded"
    finally:
        close_observers()
        clear_all_revision_caches()
        factory.kw["bind"].dispose()


def test_revision_pinning_race_between_check_and_handler_returns_409_or_retries(
    tmp_path: Path,
) -> None:
    """A commit landing between middleware pre-check and handler must 409 pinned reads
    and retry unpinned reads so headers and body never disagree."""
    close_observers()
    clear_all_revision_caches()
    db_path = tmp_path / "pin_race.db"
    factory = _seed_file_db(db_path)

    with factory() as s:
        initial_rev = get_portfolio_revision(s).short_revision

    inject_state = {"armed": False, "call_count": 0, "new_val": Decimal("1888")}
    app = create_app()

    def _racy_session():
        inject_state["call_count"] += 1
        # Call 1 is middleware pre-check; call 2 is the handler's session!
        if inject_state["armed"] and inject_state["call_count"] == 2:
            inject_state["armed"] = False
            with factory() as ws:
                snap = ws.query(HoldingSnapshot).one()
                snap.institution_value = inject_state["new_val"]
                ws.commit()
        with factory() as s:
            yield s

    app.dependency_overrides[get_session] = _racy_session
    try:
        client = TestClient(app)

        # 1. Pinned request with concurrent commit between pre-check and handler -> 409!
        inject_state.update({"armed": True, "call_count": 0, "new_val": Decimal("1888")})
        r_pinned = client.get(
            "/api/v1/portfolio-snapshot",
            headers={"X-Expected-Portfolio-Revision": initial_rev},
        )
        assert r_pinned.status_code == 409
        assert r_pinned.json()["error"]["code"] == "REVISION_CHANGED"
        assert r_pinned.headers["x-portfolio-revision"] != initial_rev

        # 2. Unpinned request with concurrent commit -> retries and returns consistent new body + new revision!
        clear_all_revision_caches()
        inject_state.update({"armed": True, "call_count": 0, "new_val": Decimal("2444")})
        r_unpinned = client.get("/api/v1/portfolio-snapshot")
        assert r_unpinned.status_code == 200
        assert Decimal(r_unpinned.json()["total_market_value"]) == Decimal("2444")
        with factory() as s:
            latest_rev = get_portfolio_revision(s).short_revision
        assert r_unpinned.headers["x-portfolio-revision"] == latest_rev
    finally:
        close_observers()
        clear_all_revision_caches()
        factory.kw["bind"].dispose()


def test_revision_check_preserves_sqlite_posix_write_lock_across_processes(
    tmp_path: Path,
) -> None:
    """get_portfolio_revision must never open/close the db or -shm file outside SQLite,
    which on POSIX would drop all fcntl locks held by this process."""
    close_observers()
    clear_all_revision_caches()
    db_path = tmp_path / "lock_preserve.db"
    factory = _seed_file_db(db_path)

    # Hold a real SQLite BEGIN IMMEDIATE write lock on connection 1 in this process.
    writer_conn = sqlite3.connect(db_path, timeout=5.0, isolation_level=None)
    try:
        writer_conn.execute("BEGIN IMMEDIATE")
        writer_conn.execute("UPDATE holdings_snapshots SET institution_value = 1001")

        # Run get_portfolio_revision in this same process — MUST NOT drop writer_conn's lock.
        with factory() as reader_s:
            rev = get_portfolio_revision(reader_s)
            assert rev.short_revision.startswith("rev-")

        # A separate OS process attempting BEGIN IMMEDIATE with a short timeout MUST
        # observe 'database is locked', proving POSIX fcntl locks survived intact.
        probe = subprocess.run(
            [
                sys.executable,
                "-c",
                (
                    "import sqlite3, sys; "
                    "c = sqlite3.connect(sys.argv[1], timeout=0.05, isolation_level=None); "
                    "c.execute('PRAGMA busy_timeout=50'); "
                    "c.execute('BEGIN IMMEDIATE')"
                ),
                str(db_path),
            ],
            capture_output=True,
            text=True,
            check=False,
        )
        assert probe.returncode != 0, (
            "Separate process acquired BEGIN IMMEDIATE while our process held a write lock — "
            "SQLite POSIX fcntl locks were dropped!"
        )
        assert "locked" in probe.stderr.lower()
        writer_conn.execute("COMMIT")
    finally:
        with sqlite3.connect(db_path) as _:
            pass
        writer_conn.close()
        close_observers()
        clear_all_revision_caches()
        factory.kw["bind"].dispose()


def test_non_200_responses_omit_etag_and_never_return_304_on_if_none_match(
    tmp_path: Path,
) -> None:
    """4xx/5xx responses must never emit ETag or revalidate as 304 (even on If-None-Match: *)."""
    from fastapi import HTTPException

    close_observers()
    clear_all_revision_caches()
    db_path = tmp_path / "non200_etag.db"
    factory = _seed_file_db(db_path)
    app = create_app()

    def _override():
        with factory() as s:
            yield s

    app.dependency_overrides[get_session] = _override

    transient_state = {"fail": True}

    @app.get("/api/v1/_test-transient-500")
    def _transient_route() -> dict[str, str]:
        if transient_state["fail"]:
            raise HTTPException(status_code=503, detail="transient outage")
        return {"ok": "recovered"}

    try:
        client = TestClient(app)

        # 1. 400 InvalidCursorError omits ETag and never turns into 304 on *
        r400 = client.get("/api/v1/transactions", params={"cursor": "not-valid-base64"})
        assert r400.status_code == 400
        assert "etag" not in r400.headers
        r400_star = client.get(
            "/api/v1/transactions",
            params={"cursor": "not-valid-base64"},
            headers={"If-None-Match": "*"},
        )
        assert r400_star.status_code == 400
        assert "etag" not in r400_star.headers

        # 2. 404 route omits ETag, never turns into 304 on *, and emits dual detail/error envelope
        r404 = client.get("/api/v1/definitely-not-a-route", headers={"If-None-Match": "*"})
        assert r404.status_code == 404
        assert "etag" not in r404.headers
        assert "detail" in r404.json()
        assert r404.json()["error"]["code"] == "HTTP_404"

        # 3. Transient 503 omits ETag, never revalidates as 304 on *, and recovers cleanly to 200
        r503 = client.get("/api/v1/_test-transient-500")
        assert r503.status_code == 503
        assert "etag" not in r503.headers
        r503_star = client.get("/api/v1/_test-transient-500", headers={"If-None-Match": "*"})
        assert r503_star.status_code == 503

        transient_state["fail"] = False
        r200 = client.get("/api/v1/_test-transient-500")
        assert r200.status_code == 200
        assert r200.json() == {"ok": "recovered"}
        etag = r200.headers["etag"]

        r304_tag = client.get("/api/v1/_test-transient-500", headers={"If-None-Match": etag})
        assert r304_tag.status_code == 304
        r304_star = client.get("/api/v1/_test-transient-500", headers={"If-None-Match": "*"})
        assert r304_star.status_code == 304
    finally:
        close_observers()
        clear_all_revision_caches()
        factory.kw["bind"].dispose()

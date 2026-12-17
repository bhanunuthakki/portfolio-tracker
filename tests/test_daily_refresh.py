"""Operational reporting for the one-shot daily refresh job."""

from __future__ import annotations

from datetime import date
from types import SimpleNamespace
from typing import Any, cast

import pytest

from portfolio_tracker.api.routes import snaptrade as snaptrade_routes
from portfolio_tracker.jobs import (
    backfill,
    benchmarks,
    classify_securities,
    daily_refresh,
    prices,
    snapshot,
)
from portfolio_tracker.jobs._helpers import ItemFailure
from portfolio_tracker.services.provider_transaction_provenance import (
    ProviderTransactionConflictError,
)


def _patch_steps_after_plaid_capture(monkeypatch, calls: list[str]) -> None:
    monkeypatch.setattr(daily_refresh.snapshot, "run", lambda: calls.append("snapshot") or 0)
    monkeypatch.setattr(daily_refresh.daily_values, "run", lambda **_kwargs: 0)
    monkeypatch.setattr(daily_refresh.reconcile_option_direction, "run", lambda *_a: 0)
    monkeypatch.setattr(
        backfill,
        "check_withdrawn_transactions",
        lambda _end: calls.append("withdrawals") or backfill.WithdrawalCheckResult(2, 1, 1),
    )

    def sync(*_args: object) -> SimpleNamespace:
        calls.append("snaptrade")
        return SimpleNamespace(
            items_synced=0,
            accounts_synced=0,
            holdings_written=0,
            transactions_written=0,
            descriptions_preserved=0,
        )

    monkeypatch.setattr(snaptrade_routes, "sync", sync)
    monkeypatch.setattr(
        benchmarks,
        "run_with_coverage",
        lambda *_args: (_ for _ in ()).throw(RuntimeError("benchmarks skipped in this test")),
    )
    monkeypatch.setattr(prices, "run", lambda *_args: calls.append("prices") or (0, {}))
    monkeypatch.setattr(
        classify_securities,
        "run",
        lambda **_kwargs: {"classified": 0, "no_data": 0},
    )


def test_daily_refresh_captures_plaid_activity_before_slow_market_data(
    monkeypatch,
    capsys,
) -> None:
    calls: list[str] = []
    _patch_steps_after_plaid_capture(monkeypatch, calls)

    def capture(*, end_date: date) -> backfill.BackfillRunResult:
        assert end_date == date.today()
        calls.append("plaid_transactions")
        return backfill.BackfillRunResult(rows_written=3, item_receipts=())

    monkeypatch.setattr(backfill, "run_with_delivery_receipts", capture)
    # The cache values each holding at its market-day close, so it runs after prices.
    monkeypatch.setattr(
        daily_refresh.daily_values, "run", lambda **_kwargs: calls.append("daily_values") or 0
    )

    daily_refresh.run()

    assert calls.index("snapshot") < calls.index("plaid_transactions") < calls.index("prices")
    assert calls.index("prices") < calls.index("daily_values")
    assert "plaid transactions: 3 rows written" in capsys.readouterr().out


def test_withdrawal_check_runs_after_the_capture_and_fails_alone(monkeypatch, capsys) -> None:
    calls: list[str] = []
    _patch_steps_after_plaid_capture(monkeypatch, calls)
    monkeypatch.setattr(
        backfill,
        "run_with_delivery_receipts",
        lambda **_kwargs: (
            calls.append("plaid_transactions")
            or backfill.BackfillRunResult(rows_written=3, item_receipts=())
        ),
    )
    baseline = daily_refresh.run()
    output = capsys.readouterr().out
    assert calls.index("plaid_transactions") < calls.index("withdrawals") < calls.index("prices")
    assert "plaid withdrawals: 2 item(s) checked; 1 withdrawn row(s); 1 change(s) recorded" in (
        output
    )

    def broken(_end: date) -> backfill.WithdrawalCheckResult:
        raise RuntimeError("provider timeout")

    monkeypatch.setattr(backfill, "check_withdrawn_transactions", broken)
    calls.clear()

    assert daily_refresh.run() == baseline + 1
    output = capsys.readouterr().out
    assert "plaid transactions: 3 rows written" in output
    assert "plaid withdrawals: FAILED" in output
    assert calls.count("prices") == 1


@pytest.mark.parametrize(
    ("moved", "line"),
    [
        (0, "plaid transactions: 9 rows written across 1 item(s)\n"),
        (
            3,
            "plaid transactions: 9 rows written across 1 item(s); "
            "3 fee date(s) moved to settlement\n",
        ),
    ],
)
def test_daily_refresh_reports_moved_settlement_dates(monkeypatch, capsys, moved, line) -> None:
    _patch_steps_after_plaid_capture(monkeypatch, [])
    receipt = cast("Any", SimpleNamespace(settlement_dates_moved=moved))
    monkeypatch.setattr(
        backfill,
        "run_with_delivery_receipts",
        lambda **_kwargs: backfill.BackfillRunResult(rows_written=9, item_receipts=(receipt,)),
    )

    daily_refresh.run()

    assert line in capsys.readouterr().out


def test_plaid_conflict_is_reported_without_blocking_later_steps(monkeypatch, capsys) -> None:
    calls: list[str] = []
    _patch_steps_after_plaid_capture(monkeypatch, calls)
    private_marker = "private-provider-record"
    plan = SimpleNamespace(corrections=(SimpleNamespace(record=private_marker),))

    def conflict(*, end_date: date) -> backfill.BackfillRunResult:
        receipt = cast("Any", SimpleNamespace(settlement_dates_moved=0))
        raise backfill.BackfillIncompleteError(
            backfill.BackfillRunResult(rows_written=2, item_receipts=(receipt, receipt)),
            (
                ItemFailure(
                    2,
                    ProviderTransactionConflictError(
                        private_marker, correction_plan=cast("Any", plan)
                    ),
                ),
                ItemFailure(7, RuntimeError("login required")),
            ),
        )

    monkeypatch.setattr(backfill, "run_with_delivery_receipts", conflict)

    failures = daily_refresh.run()

    captured = capsys.readouterr()
    output = captured.out
    assert failures >= 1
    assert "plaid transactions: FAILED for 2 item(s); 2 rows written across 2 item(s)\n" in output
    assert "item 2: FAILED (provider conflict on 1 transaction(s)" in output
    assert "item 7: FAILED\n" in output
    assert "login required" in captured.err
    assert private_marker not in output + captured.err
    assert "snaptrade" in calls
    assert "prices" in calls


def test_failed_snapshot_items_are_reported_without_blocking_later_steps(
    monkeypatch, capsys
) -> None:
    calls: list[str] = []
    _patch_steps_after_plaid_capture(monkeypatch, calls)
    monkeypatch.setattr(
        backfill,
        "run_with_delivery_receipts",
        lambda **_kwargs: backfill.BackfillRunResult(rows_written=0, item_receipts=()),
    )
    monkeypatch.setattr(
        backfill,
        "check_withdrawn_transactions",
        lambda _end: backfill.WithdrawalCheckResult(0, 0, 0),
    )
    baseline = daily_refresh.run()
    assert "plaid snapshot: 0 holdings rows written\n" in capsys.readouterr().out
    calls.clear()

    def partial() -> int:
        raise snapshot.SnapshotIncompleteError(
            4,
            (
                ItemFailure(2, RuntimeError("login required")),
                ItemFailure(7, RuntimeError("provider timeout")),
            ),
        )

    monkeypatch.setattr(snapshot, "run", partial)

    assert daily_refresh.run() == baseline + 1

    captured = capsys.readouterr()
    assert "plaid snapshot: FAILED for 2 item(s); 4 holdings rows written\n" in captured.out
    assert "plaid snapshot item 2: FAILED\n" in captured.out
    assert "plaid snapshot item 7: FAILED\n" in captured.out
    assert "login required" in captured.err and "provider timeout" in captured.err
    assert "plaid transactions: 0 rows written" in captured.out
    assert calls == ["snaptrade", "snaptrade", "prices"]


def test_daily_refresh_reports_partial_benchmark_endpoint_coverage(
    monkeypatch,
    capsys,
) -> None:
    monkeypatch.setattr(daily_refresh.snapshot, "run", lambda: 0)
    monkeypatch.setattr(
        backfill,
        "run_with_delivery_receipts",
        lambda **_kwargs: backfill.BackfillRunResult(rows_written=0, item_receipts=()),
    )
    monkeypatch.setattr(
        backfill,
        "check_withdrawn_transactions",
        lambda _end: backfill.WithdrawalCheckResult(0, 0, 0),
    )
    monkeypatch.setattr(daily_refresh.daily_values, "run", lambda **_kwargs: 0)
    monkeypatch.setattr(daily_refresh.reconcile_option_direction, "run", lambda *_a: 0)
    monkeypatch.setattr(
        snaptrade_routes,
        "sync",
        lambda *_args: SimpleNamespace(
            items_synced=0,
            accounts_synced=0,
            holdings_written=0,
            transactions_written=0,
            descriptions_preserved=0,
        ),
    )
    endpoint = benchmarks.BenchmarkEndpointMark(
        target_date=date(2026, 9, 3),
        source_date=date(2026, 9, 3),
        resolution="same_day",
        status="missing",
        return_basis=None,
    )
    result = benchmarks.BenchmarkRefreshResult(
        rows_written=7,
        endpoint_coverage=benchmarks.BenchmarkEndpointCoverage(
            requested_start_date=date(2026, 8, 4),
            requested_end_date=date(2026, 9, 3),
            symbols=(
                benchmarks.BenchmarkSymbolEndpointCoverage(
                    symbol="SPY",
                    earliest_available_date=date(2026, 8, 4),
                    latest_available_date=date(2026, 9, 2),
                    endpoint_marks=(endpoint,),
                ),
            ),
        ),
    )
    monkeypatch.setattr(benchmarks, "run_with_coverage", lambda *_args: result)
    monkeypatch.setattr(
        benchmarks,
        "run",
        lambda *_args: (_ for _ in ()).throw(AssertionError("legacy run should not be used")),
    )
    monkeypatch.setattr(prices, "run", lambda *_args: (0, {}))
    monkeypatch.setattr(
        classify_securities,
        "run",
        lambda **_kwargs: {"classified": 0, "no_data": 0},
    )

    status = daily_refresh.run()

    output = capsys.readouterr().out
    assert status == 0
    assert "benchmarks: PARTIAL" in output
    assert "7 rows upserted" in output
    assert "1 endpoint mark(s) unavailable" in output


def test_benchmark_refresh_end_date_steps_back_before_us_market_close() -> None:
    from datetime import UTC, datetime

    # EST Tuesday 05:00 PT = 08:00 ET (13:00 UTC): session not closed -> Monday
    pre_close = datetime(2026, 12, 1, 13, 0, tzinfo=UTC)
    assert daily_refresh._benchmark_refresh_end_date(pre_close) == date(2026, 11, 30)  # pyright: ignore[reportPrivateUsage]

    # Exact 16:30 EST boundary (21:30 UTC): session settled -> Tuesday
    exact_close = datetime(2026, 12, 1, 21, 30, tzinfo=UTC)
    assert daily_refresh._benchmark_refresh_end_date(exact_close) == date(2026, 12, 1)  # pyright: ignore[reportPrivateUsage]

    # EDT summer Tuesday 16:00 EDT (20:00 UTC) vs 16:30 EDT (20:30 UTC)
    assert daily_refresh._benchmark_refresh_end_date(
        datetime(2026, 7, 7, 20, 0, tzinfo=UTC)
    ) == date(2026, 7, 6)  # pyright: ignore[reportPrivateUsage]
    assert daily_refresh._benchmark_refresh_end_date(
        datetime(2026, 7, 7, 20, 30, tzinfo=UTC)
    ) == date(2026, 7, 7)  # pyright: ignore[reportPrivateUsage]

    # Sunday 22:00 PT = Monday 01:00 ET (06:00 UTC): steps back to Sunday
    sunday_night_pt = datetime(2026, 12, 7, 6, 0, tzinfo=UTC)
    assert daily_refresh._benchmark_refresh_end_date(sunday_night_pt) == date(2026, 12, 6)  # pyright: ignore[reportPrivateUsage]

    # Naive datetime is treated as UTC
    assert daily_refresh._benchmark_refresh_end_date(datetime(2026, 12, 1, 13, 0)) == date(  # pyright: ignore[reportPrivateUsage]
        2026, 11, 30
    )

    # Saturday 08:00 ET (13:00 UTC): weekend -> Saturday (resolved to Friday by source date)
    weekend = datetime(2026, 12, 5, 13, 0, tzinfo=UTC)
    assert daily_refresh._benchmark_refresh_end_date(weekend) == date(2026, 12, 5)  # pyright: ignore[reportPrivateUsage]


def test_benchmarks_run_with_coverage_flushes_new_rows_before_assessing(
    monkeypatch,
) -> None:
    from decimal import Decimal

    from sqlalchemy import create_engine
    from sqlalchemy.orm import sessionmaker

    from portfolio_tracker.models import Base, Benchmark

    engine = create_engine("sqlite:///:memory:")
    Base.metadata.create_all(engine)
    session_factory = sessionmaker(bind=engine, autoflush=False, expire_on_commit=False)
    monkeypatch.setattr(benchmarks, "SessionLocal", session_factory)

    target = date(2026, 12, 1)

    def fake_fetch(session, symbol: str, _start: date, _end: date) -> int:
        if symbol in {"SPY", "QQQ"}:
            session.add(
                Benchmark(
                    symbol=symbol,
                    date=target,
                    close=Decimal("100"),
                    total_return_close=Decimal("100"),
                )
            )
            return 1
        return 0

    monkeypatch.setattr(benchmarks, "_fetch_symbol", fake_fetch)
    result = benchmarks.run_with_coverage(target, target)
    assert result.rows_written == 2
    assert result.status == "complete"
    assert result.endpoint_coverage.is_complete


def test_data_quality_transition_diff_is_value_free_and_detects_new_findings(tmp_path) -> None:
    from datetime import UTC, datetime

    from portfolio_tracker.schemas import DataQualityFindingOut, DataQualityReportOut
    from portfolio_tracker.services import data_quality

    state_path = tmp_path / "portfolio.db.dq_state.json"
    info_only = DataQualityFindingOut(
        category=data_quality.MISSING_COST_BASIS,
        severity=data_quality.INFO,
        title="ACME missing cost basis",
        detail="SoFi hides cost basis",
        context={"ticker": "SECRET_TICKER", "account_id": "1"},
    )
    existing_warn = DataQualityFindingOut(
        category=data_quality.ANOMALOUS_BACKFILL_DAY,
        severity=data_quality.WARNING,
        title="Jump on 2026-12-01",
        detail="Value jumped from $999,999 to $1,500,000",
        context={"date": "2026-12-01", "prev_value": "999999", "curr_value": "1500000"},
    )
    new_error = DataQualityFindingOut(
        category=data_quality.OWNER_RULING_CONTRADICTED,
        severity=data_quality.ERROR,
        title="Contradicted ruling on MegaBroker",
        detail="Account holds $250,000 contrary to zero-value ruling",
        context={"account_id": "7", "reason": "non_zero_balance", "institution": "MegaBroker"},
    )

    # 1. Baseline run initializes state without reporting pre-existing items as NEW.
    t1 = data_quality.diff_and_persist_findings(
        DataQualityReportOut(
            generated_at=datetime(2026, 12, 1, tzinfo=UTC),
            findings=[info_only, existing_warn],
            summary_counts={"info": 1, "warning": 1},
        ),
        state_path,
        as_of=date(2026, 12, 1),
    )
    assert t1.baseline_initialized is True
    assert len(t1.active_keys) == 1
    assert t1.new_keys == ()

    # State file must never leak tickers, institution names, or monetary values.
    raw_state = state_path.read_text(encoding="utf-8")
    assert "SECRET_TICKER" not in raw_state
    assert "999999" not in raw_state
    assert "1500000" not in raw_state

    # 2. Unchanged run reports 0 new and 0 resolved.
    t2 = data_quality.diff_and_persist_findings(
        DataQualityReportOut(
            generated_at=datetime(2026, 12, 2, tzinfo=UTC),
            findings=[info_only, existing_warn],
            summary_counts={"info": 1, "warning": 1},
        ),
        state_path,
        as_of=date(2026, 12, 2),
    )
    assert t2.baseline_initialized is False
    assert t2.new_keys == ()
    assert t2.resolved_keys == ()

    # 3. Newly introduced error surfaces in new_keys while prior warning stays quiet.
    t3 = data_quality.diff_and_persist_findings(
        DataQualityReportOut(
            generated_at=datetime(2026, 12, 3, tzinfo=UTC),
            findings=[info_only, existing_warn, new_error],
            summary_counts={"info": 1, "warning": 1, "error": 1},
        ),
        state_path,
        as_of=date(2026, 12, 3),
    )
    assert len(t3.new_keys) == 1
    assert t3.new_by_category == {data_quality.OWNER_RULING_CONTRADICTED: 1}
    assert t3.resolved_keys == ()
    raw_state_3 = state_path.read_text(encoding="utf-8")
    assert "MegaBroker" not in raw_state_3
    assert "250,000" not in raw_state_3
    assert "dismissed_until" not in raw_state_3

    # 4. Resolving both findings reports resolved=2, active=0.
    t4 = data_quality.diff_and_persist_findings(
        DataQualityReportOut(
            generated_at=datetime(2026, 12, 4, tzinfo=UTC),
            findings=[info_only],
            summary_counts={"info": 1},
        ),
        state_path,
        as_of=date(2026, 12, 4),
    )
    assert t4.new_keys == ()
    assert len(t4.resolved_keys) == 2
    assert t4.active_keys == ()

    # 5. Benchmark tickers and option contracts are hashed, never stored verbatim,
    #    and distinct option contracts keep distinct keys.
    missing_benchmark = DataQualityFindingOut(
        category=data_quality.MISSING_POLICY_BENCHMARK,
        severity=data_quality.WARNING,
        title="Policy benchmark missing for: SECRETBENCH",
        detail="No rows",
        context={"missing_tickers": "SECRETBENCH,OTHERBENCH"},
    )
    option_a, option_b = (
        DataQualityFindingOut(
            category=data_quality.OPTION_DIRECTION,
            severity=data_quality.WARNING,
            title="Direction unconfirmed",
            detail="No side",
            context={"account_mask": "4321", "contract": contract, "verdict": "unknown"},
        )
        for contract in ("SECRETOPT_A", "SECRETOPT_B")
    )
    t5 = data_quality.diff_and_persist_findings(
        DataQualityReportOut(
            generated_at=datetime(2026, 12, 5, tzinfo=UTC),
            findings=[missing_benchmark, option_a, option_b],
            summary_counts={"warning": 3},
        ),
        state_path,
        as_of=date(2026, 12, 5),
    )
    assert len(t5.new_keys) == 3
    raw_state_5 = state_path.read_text(encoding="utf-8")
    for leaked in ("SECRETBENCH", "OTHERBENCH", "SECRETOPT", "4321"):
        assert leaked not in raw_state_5


def test_data_quality_corrupt_state_file_is_treated_as_no_baseline(tmp_path) -> None:
    import json
    from datetime import UTC, datetime

    from portfolio_tracker.schemas import DataQualityFindingOut, DataQualityReportOut
    from portfolio_tracker.services import data_quality

    state_path = tmp_path / "portfolio.db.dq_state.json"
    warn = DataQualityFindingOut(
        category=data_quality.ANOMALOUS_BACKFILL_DAY,
        severity=data_quality.WARNING,
        title="Jump",
        detail="Jump",
        context={"date": "2026-12-01"},
    )
    report = DataQualityReportOut(
        generated_at=datetime(2026, 12, 1, tzinfo=UTC),
        findings=[warn],
        summary_counts={"warning": 1},
    )

    for corrupt in (
        "",
        "{not json",
        "[]",
        '{"active_keys": "x"}',
        '{"active_keys": [1, 2]}',
    ):
        state_path.write_text(corrupt, encoding="utf-8")
        t = data_quality.diff_and_persist_findings(report, state_path, as_of=date(2026, 12, 1))
        assert t.baseline_initialized is True, corrupt
        assert t.new_keys == ()
        assert t.resolved_keys == ()
        stored = json.loads(state_path.read_text(encoding="utf-8"))
        assert stored["active_keys"] == list(t.active_keys)

    state_path.write_bytes(b"\xff\xfe\x00garbage")
    t_bytes = data_quality.diff_and_persist_findings(report, state_path, as_of=date(2026, 12, 1))
    assert t_bytes.baseline_initialized is True

    follow_up = data_quality.diff_and_persist_findings(report, state_path, as_of=date(2026, 12, 2))
    assert follow_up.baseline_initialized is False
    assert follow_up.new_keys == ()
    assert follow_up.resolved_keys == ()
    assert len(follow_up.active_keys) == 1


def test_daily_refresh_runs_post_refresh_data_quality_transition(
    monkeypatch,
    capsys,
    tmp_path,
) -> None:
    from datetime import UTC, datetime

    from sqlalchemy import create_engine
    from sqlalchemy.orm import sessionmaker

    from portfolio_tracker.models import Base
    from portfolio_tracker.schemas import DataQualityFindingOut, DataQualityReportOut
    from portfolio_tracker.services import data_quality

    eng = create_engine("sqlite:///:memory:")
    Base.metadata.create_all(eng)
    session_factory = sessionmaker(bind=eng, autoflush=False, expire_on_commit=False)
    monkeypatch.setattr(daily_refresh, "SessionLocal", session_factory)

    monkeypatch.setattr(daily_refresh.snapshot, "run", lambda: 0)
    monkeypatch.setattr(
        backfill,
        "run_with_delivery_receipts",
        lambda **_kwargs: backfill.BackfillRunResult(rows_written=0, item_receipts=()),
    )
    monkeypatch.setattr(
        backfill,
        "check_withdrawn_transactions",
        lambda _end: backfill.WithdrawalCheckResult(0, 0, 0),
    )
    monkeypatch.setattr(daily_refresh.daily_values, "run", lambda **_kwargs: 0)
    monkeypatch.setattr(daily_refresh.reconcile_option_direction, "run", lambda *_a: 0)
    monkeypatch.setattr(
        snaptrade_routes,
        "sync",
        lambda *_args: SimpleNamespace(
            items_synced=0,
            accounts_synced=0,
            holdings_written=0,
            transactions_written=0,
            descriptions_preserved=0,
        ),
    )
    monkeypatch.setattr(
        benchmarks,
        "run_with_coverage",
        lambda *_args: benchmarks.BenchmarkRefreshResult(
            rows_written=0,
            endpoint_coverage=benchmarks.BenchmarkEndpointCoverage(
                requested_start_date=date(2026, 11, 1),
                requested_end_date=date(2026, 12, 1),
                symbols=(),
            ),
        ),
    )
    monkeypatch.setattr(prices, "run", lambda *_args: (0, {}))
    monkeypatch.setattr(
        classify_securities,
        "run",
        lambda **_kwargs: {"classified": 0, "no_data": 0},
    )

    state_path = tmp_path / "portfolio.db.dq_state.json"
    reports = [
        DataQualityReportOut(
            generated_at=datetime(2026, 12, 2, tzinfo=UTC),
            findings=[],
            summary_counts={},
        ),
        DataQualityReportOut(
            generated_at=datetime(2026, 12, 3, tzinfo=UTC),
            findings=[
                DataQualityFindingOut(
                    category=data_quality.OPTION_DIRECTION,
                    severity=data_quality.WARNING,
                    title="Unconfirmed option",
                    detail="Cannot infer side",
                    context={"account_id": "2", "symbol": "PRIVATE_OPT"},
                )
            ],
            summary_counts={"warning": 1},
        ),
    ]
    monkeypatch.setattr(
        data_quality,
        "build_report",
        lambda _session, **_kwargs: reports.pop(0),
    )

    assert daily_refresh.run(dq_state_path=state_path) == 0
    first_out = capsys.readouterr().out
    assert "data_quality: baseline recorded (active=0; none)" in first_out

    assert daily_refresh.run(dq_state_path=state_path) == 0
    second_out = capsys.readouterr().out
    assert (
        "data_quality: ATTENTION — 1 NEW warning/error finding(s) (option_direction=1)"
        in second_out
    )
    assert "PRIVATE_OPT" not in second_out

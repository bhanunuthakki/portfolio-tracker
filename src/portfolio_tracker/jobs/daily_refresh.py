"""One-shot daily refresh: Plaid snapshot + SnapTrade sync + value cache.

This is the script you point Task Scheduler / cron / launchd at. It:

  1. Snapshots every linked Plaid Item (writes today's holdings rows and
     refreshes the market day's `portfolio_values_daily` cache row inline).
  2. Captures Plaid investment activity and its source attestations. The
     snapshot stores balances only, so returns need this capture. Then it
     compares each Item's full retention range with the stored rows and
     records rows that Plaid withdrew (read-only for transactions).
  3. Syncs every configured SnapTrade profile (primary + spouse), pulling
     today's holdings and recent transactions into the same tables.
  4. Refreshes benchmarks and prices, then re-runs the daily-values cache
     update for the market day the morning capture holds, so its row uses
     those closes and whatever SnapTrade pulled.
  5. Runs the data-quality detectors and compares their warning/error
     findings with the previous run, so only new findings get attention.
     Stores value-free, holding-free keys in `<db file>.dq_state.json`.

Prints a one-line summary per step and continues even if one source is
unavailable — a Plaid 500 shouldn't kill the SnapTrade leg, and vice versa.

Run manually:
    python -m portfolio_tracker.jobs.daily_refresh

Schedule daily (Windows, see `scripts/run_daily_refresh.bat`):
    Task Scheduler → Create Basic Task → Daily → 6:00 AM →
    Start a program → wscript "scripts\run_daily_refresh.vbs"
"""

from __future__ import annotations

import contextlib
import traceback
from collections.abc import Callable
from datetime import UTC, date, datetime, time, timedelta, timezone
from pathlib import Path
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from fastapi import HTTPException
from sqlalchemy import inspect as sa_inspect
from sqlalchemy.engine import make_url

from portfolio_tracker.config import get_settings
from portfolio_tracker.db import SessionLocal
from portfolio_tracker.jobs import (
    backfill,
    daily_values,
    reconcile_option_direction,
    snapshot,
)
from portfolio_tracker.jobs._helpers import ItemFailure, ItemsIncompleteError
from portfolio_tracker.services import data_quality
from portfolio_tracker.services.provider_transaction_provenance import (
    ProviderTransactionConflictError,
)
from portfolio_tracker.services.refresh import (
    acquire_refresh_lock,
    finish_refresh_run,
    publish_atomic,
    record_refresh_step,
    start_refresh_run,
)
from portfolio_tracker.services.snaptrade_sync import (
    SnapTradeProfile,
    SnapTradeProfileNotRegisteredError,
    sync_profile,
)

_US_MARKET_CLOSE_SETTLE_ET = time(16, 30)


def _benchmark_refresh_end_date(now_utc: datetime | None = None) -> date:
    """Latest calendar date whose US market close can already exist.

    Scheduled morning refreshes run before the US equity session closes, so
    requesting today's close on a weekday always reports a spurious partial gap.
    """
    current_utc = datetime.now(UTC) if now_utc is None else now_utc
    if current_utc.tzinfo is None:
        current_utc = current_utc.replace(tzinfo=UTC)
    try:
        eastern_tz = ZoneInfo("America/New_York")
    except ZoneInfoNotFoundError:
        eastern_tz = timezone(timedelta(hours=-5))
    eastern = current_utc.astimezone(eastern_tz)
    if eastern.weekday() < 5 and eastern.timetz().replace(tzinfo=None) < _US_MARKET_CLOSE_SETTLE_ET:
        return eastern.date() - timedelta(days=1)
    return eastern.date()


def _data_quality_state_path() -> Path | None:
    """Return the local state file beside a file-backed SQLite DB, else None."""
    url = make_url(get_settings().resolved_database_url)
    if not url.drivername.startswith("sqlite"):
        return None
    db_path = url.database
    if not db_path or db_path == ":memory:":
        return None
    resolved = Path(db_path).expanduser().resolve()
    return resolved.with_name(f"{resolved.name}.dq_state.json")


def _format_category_counts(counts: dict[str, int]) -> str:
    if not counts:
        return "none"
    return ", ".join(f"{cat}={n}" for cat, n in sorted(counts.items()))


def _step(name: str, action: Callable[[], str]) -> int:
    """Run one independent step; print its summary line and return its failure count."""
    try:
        print(f"[daily_refresh]   {name}: {action()}")
    except Exception:
        print(f"[daily_refresh]   {name}: FAILED")
        traceback.print_exc()
        return 1
    return 0


def _plaid_capture_summary(capture: backfill.BackfillRunResult) -> str:
    summary = f"{capture.rows_written} rows written across {len(capture.item_receipts)} item(s)"
    if capture.settlement_dates_moved:
        summary += f"; {capture.settlement_dates_moved} fee date(s) moved to settlement"
    return summary


def _report_failed_items(step: str, error: ItemsIncompleteError, committed: str) -> None:
    """Print the step's failure, what the other Items committed, and each failed Item."""
    items = len({failure.item_id for failure in error.failures})
    print(f"[daily_refresh]   {step}: FAILED for {items} item(s); {committed}")
    for failure in error.failures:
        _report_item_failure(step, failure)


def _report_item_failure(step: str, failure: ItemFailure) -> None:
    prefix = f"[daily_refresh]   {step} item {failure.item_id}: FAILED"
    if not isinstance(failure.error, ProviderTransactionConflictError):
        print(prefix)
        traceback.print_exception(failure.error)
        return
    # The stored row is unchanged and its account unattested. The plan is private.
    plan = failure.error.correction_plan
    print(
        f"{prefix} (provider conflict on "
        f"{len(plan.corrections) if plan is not None else 'unknown'} transaction(s); "
        "inspect the private correction preview)"
    )


def _safe_start_run() -> str | None:
    try:
        return start_refresh_run("cli_daily_refresh")
    except Exception:
        return None


def _safe_record_step(
    run_id: str | None,
    *,
    step_name: str,
    status: str,
    rows_written: int = 0,
    reason_code: str | None = None,
    detail: dict[str, object] | None = None,
) -> None:
    if run_id is None:
        return
    with contextlib.suppress(Exception):
        record_refresh_step(
            run_id,
            step_name=step_name,
            status=status,
            rows_written=rows_written,
            reason_code=reason_code,
            detail=detail,
        )


def _safe_finish_run(
    run_id: str | None,
    *,
    status: str,
    published_revision: str | None = None,
    error_code: str | None = None,
    summary: dict[str, object] | None = None,
) -> None:
    if run_id is None:
        return
    with contextlib.suppress(Exception):
        finish_refresh_run(
            run_id,
            status=status,
            published_revision=published_revision,
            error_code=error_code,
            summary=summary,
        )


def run(*, dq_state_path: Path | None = None) -> int:
    """Run the full daily refresh. Returns 0 on success, nonzero if any
    step failed. Continues through individual failures so a broken
    aggregator doesn't block the others."""
    with acquire_refresh_lock():
        return _run_locked(dq_state_path=dq_state_path)


def _run_locked(*, dq_state_path: Path | None = None) -> int:
    today = date.today()
    print(f"[daily_refresh] {today} starting")
    run_id = _safe_start_run()
    failures = 0
    any_partial = False
    published_revision: str | None = None

    # 1. Plaid snapshot — handles its own session and also refreshes
    #    today's row in `portfolio_values_daily` after committing.
    #    Other Items commit when one fails; their rows alone never make a total.
    try:
        snap_rows = snapshot.run()
        print(f"[daily_refresh]   plaid snapshot: {snap_rows} holdings rows written")
        _safe_record_step(run_id, step_name="plaid_snapshot", status="ok", rows_written=snap_rows)
    except snapshot.SnapshotIncompleteError as exc:
        failures += 1
        _report_failed_items("plaid snapshot", exc, f"{exc.rows_written} holdings rows written")
        _safe_record_step(
            run_id,
            step_name="plaid_snapshot",
            status="partial",
            rows_written=exc.rows_written,
            reason_code="items_incomplete",
        )
    except Exception:
        failures += 1
        print("[daily_refresh]   plaid snapshot: FAILED")
        traceback.print_exc()
        _safe_record_step(
            run_id, step_name="plaid_snapshot", status="failed", reason_code="exception"
        )

    # 1b. Plaid investment activity. The snapshot above stores balances only.
    #     Without this capture, flow evidence for every Plaid account stops at
    #     the last manual backfill and every later return window is unavailable.
    #     SnapTrade already refreshes the same evidence in its sync below.
    try:
        capture = backfill.run_with_delivery_receipts(end_date=today)
        print(f"[daily_refresh]   plaid transactions: {_plaid_capture_summary(capture)}")
        _safe_record_step(
            run_id,
            step_name="plaid_transactions",
            status="ok",
            rows_written=capture.rows_written,
        )
    except backfill.BackfillIncompleteError as exc:
        failures += 1
        _report_failed_items("plaid transactions", exc, _plaid_capture_summary(exc.result))
        _safe_record_step(
            run_id,
            step_name="plaid_transactions",
            status="partial",
            rows_written=exc.result.rows_written,
            reason_code="items_incomplete",
        )
    except Exception:
        failures += 1
        print("[daily_refresh]   plaid transactions: FAILED")
        traceback.print_exc()
        _safe_record_step(
            run_id, step_name="plaid_transactions", status="failed", reason_code="exception"
        )

    # 1b-2. Withdrawn Plaid rows. The capture above asks for about 35 days, but
    #       Plaid withdraws rows from months back. This step reads each Item's
    #       full retention range, writes no transaction, and fails on its own.
    def check_withdrawals() -> str:
        result = backfill.check_withdrawn_transactions(today)
        return (
            f"{result.items_checked} item(s) checked; {result.withdrawn_rows} withdrawn "
            f"row(s); {result.items_changed} change(s) recorded"
        )

    w_fail = _step("plaid withdrawals", check_withdrawals)
    failures += w_fail
    _safe_record_step(
        run_id,
        step_name="plaid_withdrawals",
        status="ok" if w_fail == 0 else "failed",
        reason_code=None if w_fail == 0 else "exception",
    )

    # 1c. Option direction. Plaid omits long/short for SoFi options, so the
    #     sign comes from broker fills; re-check now that today's are captured.
    opt_fail = _step(
        "option direction",
        lambda: f"{reconcile_option_direction.run(today)} row(s) corrected",
    )
    failures += opt_fail
    _safe_record_step(
        run_id,
        step_name="option_direction",
        status="ok" if opt_fail == 0 else "failed",
        reason_code=None if opt_fail == 0 else "exception",
    )

    # 2. SnapTrade sync — once per configured profile. Uses domain service directly
    #    unless the legacy HTTP route symbol was monkeypatched in tests.
    try:
        from portfolio_tracker.api.routes import snaptrade as snaptrade_routes

        use_domain_service = (
            getattr(snaptrade_routes.sync, "__module__", "")
            == "portfolio_tracker.api.routes.snaptrade"
        )
        for profile in SnapTradeProfile:
            try:
                with SessionLocal() as session:
                    if use_domain_service:
                        result = sync_profile(
                            session,
                            profile,
                            refresh_daily_values=False,
                            run_id=run_id,
                            isolate_account_errors=True,
                        )
                    else:
                        result = snaptrade_routes.sync(session, profile)
                failed_accts = int(getattr(result, "accounts_failed", 0) or 0)
                acct_failure_list = list(getattr(result, "account_failures", ()) or ())
                print(
                    f"[daily_refresh]   snaptrade {profile.value}: "
                    f"items={result.items_synced} "
                    f"accounts={result.accounts_synced} "
                    f"holdings={result.holdings_written} "
                    f"txs={result.transactions_written} "
                    f"descriptions_preserved={result.descriptions_preserved}"
                    + (f" failed_accounts={failed_accts}" if failed_accts > 0 else "")
                )
                if failed_accts > 0:
                    failures += 1
                    for fail_info in acct_failure_list:
                        print(
                            f"[daily_refresh]   snaptrade {profile.value} "
                            f"{fail_info.account_ref}: FAILED "
                            f"({fail_info.stage}: {fail_info.error_type} / "
                            f"{fail_info.reason_code})"
                        )
                    step_status = "partial" if result.accounts_synced > 0 else "failed"
                    reason_code = (
                        acct_failure_list[0].reason_code
                        if acct_failure_list
                        else "account_sync_failed"
                    )
                    step_detail: dict[str, object] | None = {
                        "accounts_failed": failed_accts,
                        "account_failures": [f.model_dump(mode="json") for f in acct_failure_list],
                    }
                else:
                    step_status = "ok"
                    reason_code = None
                    step_detail = None
                _safe_record_step(
                    run_id,
                    step_name=f"snaptrade_{profile.value}",
                    status=step_status,
                    rows_written=result.holdings_written + result.transactions_written,
                    reason_code=reason_code,
                    detail=step_detail,
                )
            except SnapTradeProfileNotRegisteredError:
                print(f"[daily_refresh]   snaptrade {profile.value}: skipped (not configured)")
                _safe_record_step(
                    run_id,
                    step_name=f"snaptrade_{profile.value}",
                    status="skipped",
                    reason_code="profile_not_configured",
                )
            except HTTPException as exc:
                # 404 = no SnapTrade user for this profile yet; that's fine.
                if exc.status_code == 404:
                    print(f"[daily_refresh]   snaptrade {profile.value}: skipped (not configured)")
                    _safe_record_step(
                        run_id,
                        step_name=f"snaptrade_{profile.value}",
                        status="skipped",
                        reason_code="profile_not_configured",
                    )
                    continue
                failures += 1
                print(
                    f"[daily_refresh]   snaptrade {profile.value}: "
                    f"FAILED ({exc.status_code} {exc.detail})"
                )
                _safe_record_step(
                    run_id,
                    step_name=f"snaptrade_{profile.value}",
                    status="failed",
                    reason_code=f"http_{exc.status_code}",
                )
            except Exception:
                failures += 1
                print(f"[daily_refresh]   snaptrade {profile.value}: FAILED")
                traceback.print_exc()
                _safe_record_step(
                    run_id,
                    step_name=f"snaptrade_{profile.value}",
                    status="failed",
                    reason_code="exception",
                )
    except Exception:
        failures += 1
        print("[daily_refresh]   snaptrade module: FAILED to import / configure")
        traceback.print_exc()
        _safe_record_step(
            run_id, step_name="snaptrade_module", status="failed", reason_code="import_error"
        )

    # 4. Benchmarks — pull SPY/QQQ + every policy ticker.
    bench_status_holder: list[str] = ["ok"]
    bench_rows_holder: list[int] = [0]

    def refresh_benchmarks() -> str:
        from portfolio_tracker.jobs import benchmarks

        bench_end = _benchmark_refresh_end_date()
        result = benchmarks.run_with_coverage(bench_end - timedelta(days=30), bench_end)
        bench_rows_holder[0] = result.rows_written
        if result.status == "partial":
            bench_status_holder[0] = "partial"
            return (
                "PARTIAL "
                f"({result.rows_written} rows upserted; "
                f"{len(result.endpoint_coverage.missing_marks)} endpoint mark(s) unavailable)"
            )
        return f"{result.rows_written} rows upserted"

    b_fail = _step("benchmarks", refresh_benchmarks)
    failures += b_fail
    if b_fail == 0 and bench_status_holder[0] == "partial":
        any_partial = True
    _safe_record_step(
        run_id,
        step_name="benchmarks",
        status="failed" if b_fail else bench_status_holder[0],
        rows_written=bench_rows_holder[0],
        reason_code="missing_endpoint_marks" if bench_status_holder[0] == "partial" else None,
    )

    # 5. Per-security prices — yfinance/Stooq close history for every held security.
    price_status_holder: list[str] = ["ok"]
    price_rows_holder: list[int] = [0]

    def refresh_prices() -> str:
        from portfolio_tracker.jobs import prices

        price_rows, by_source = prices.run(
            today - timedelta(days=30), today, prices.DAILY_TIME_BUDGET_SECONDS
        )
        price_rows_holder[0] = price_rows
        deferred = by_source.get("deferred", 0)
        if deferred:
            price_status_holder[0] = "partial"
        return (
            f"{'PARTIAL ' if deferred else ''}"
            f"{price_rows} rows written "
            f"(yfinance={by_source.get('yfinance', 0)} "
            f"stooq={by_source.get('stooq', 0)} "
            f"none={by_source.get('none', 0)} deferred={deferred})"
        )

    p_fail = _step("prices", refresh_prices)
    failures += p_fail
    if p_fail == 0 and price_status_holder[0] == "partial":
        any_partial = True
    _safe_record_step(
        run_id,
        step_name="prices",
        status="failed" if p_fail else price_status_holder[0],
        rows_written=price_rows_holder[0],
        reason_code="time_budget_deferred" if price_status_holder[0] == "partial" else None,
    )

    # 5a. Security classification — run BEFORE atomic ledger publish so newly
    #     fetched sector/region rows are committed into the published fingerprint.
    def classify() -> str:
        from portfolio_tracker.jobs import classify_securities

        counts = classify_securities.run(only_missing=True)
        return f"classified={counts['classified']} no_data={counts['no_data']}"

    c_fail = _step("classify_securities", classify)
    failures += c_fail
    _safe_record_step(
        run_id,
        step_name="classify_securities",
        status="ok" if c_fail == 0 else "failed",
        reason_code=None if c_fail == 0 else "exception",
    )

    # 5b. Atomic Publish phase — sync canonical identities and materialize the
    #     epoch-guarded daily ledger inside one BEGIN IMMEDIATE transaction.
    publish_skipped = False

    def run_atomic_publish() -> str:
        nonlocal published_revision, publish_skipped
        with SessionLocal() as session:
            if not sa_inspect(session.get_bind()).has_table("ledger_publications"):
                publish_skipped = True
                return "skipped (schema pre-0037)"
            pub = publish_atomic(session)
            published_revision = pub.published_revision
            return (
                f"revision={pub.published_revision} "
                f"days={pub.publication.account_days_written} "
                f"flows={pub.publication.external_flows_written}"
            )

    pub_fail = _step("ledger publish", run_atomic_publish)
    failures += pub_fail
    _safe_record_step(
        run_id,
        step_name="ledger_publish",
        status="skipped" if publish_skipped else ("ok" if pub_fail == 0 else "failed"),
        reason_code=(
            "schema_pre_0037" if publish_skipped else (None if pub_fail == 0 else "exception")
        ),
    )

    # 5c. Final daily-values cache refresh — idempotent.
    def refresh_daily_values() -> str:
        daily_values.run()
        return "refreshed"

    dv_fail = _step("daily_values cache", refresh_daily_values)
    failures += dv_fail
    _safe_record_step(
        run_id,
        step_name="daily_values",
        status="ok" if dv_fail == 0 else "failed",
        reason_code=None if dv_fail == 0 else "exception",
    )

    # 7. Post-refresh data-quality state-transition diff.
    try:
        resolved_dq_path = (
            dq_state_path if dq_state_path is not None else _data_quality_state_path()
        )
    except Exception:
        resolved_dq_path = None
        failures += 1
        print("[daily_refresh]   data_quality: FAILED")
        traceback.print_exc()
    if resolved_dq_path is not None:
        state_path = resolved_dq_path

        def diff_data_quality() -> str:
            with SessionLocal() as session:
                report = data_quality.build_report(session, today=today)
            transition = data_quality.diff_and_persist_findings(report, state_path, as_of=today)
            if transition.baseline_initialized:
                return (
                    "baseline recorded "
                    f"(active={len(transition.active_keys)}; "
                    f"{_format_category_counts(transition.active_by_category)})"
                )
            if transition.new_keys:
                return (
                    "ATTENTION — "
                    f"{len(transition.new_keys)} NEW warning/error finding(s) "
                    f"({_format_category_counts(transition.new_by_category)}); "
                    f"resolved={len(transition.resolved_keys)} "
                    f"active={len(transition.active_keys)}"
                )
            return (
                "OK "
                f"(0 new; resolved={len(transition.resolved_keys)} "
                f"active={len(transition.active_keys)})"
            )

        dq_fail = _step("data_quality", diff_data_quality)
        failures += dq_fail
        _safe_record_step(
            run_id,
            step_name="data_quality",
            status="ok" if dq_fail == 0 else "failed",
            reason_code=None if dq_fail == 0 else "exception",
        )

    final_run_status = "failed" if failures > 0 else ("partial" if any_partial else "succeeded")
    _safe_finish_run(
        run_id,
        status=final_run_status,
        published_revision=published_revision,
        error_code="step_failed" if failures > 0 else ("step_partial" if any_partial else None),
        summary={
            "failures": failures,
            "partial": any_partial,
            "published_revision": published_revision,
        },
    )

    status = "OK" if failures == 0 else f"{failures} step(s) FAILED"
    print(f"[daily_refresh] {today} done: {status}")
    return failures


if __name__ == "__main__":
    raise SystemExit(0 if run() == 0 else 1)

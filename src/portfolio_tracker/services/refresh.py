"""Two-phase Fetch -> Atomic Publish refresh orchestrator with durable run logs.

Splits daily data refresh into two clear phases:
  1. **Fetch phase** (network I/O): executes per-account/per-item provider pulls,
     benchmarks, prices, and missing security classifications, recording a
     durable ``RefreshRunStep`` (``ok`` | ``partial`` | ``failed`` | ``skipped``)
     for every step.
  2. **Atomic Publish phase** (no network I/O, ``BEGIN IMMEDIATE``): syncs
     canonical identities, compacts any remaining legacy attestation links into
     O(Changes) intervals, and publishes the epoch-guarded materialized ledger
     in one atomic commit. ``daily_refresh`` then updates
     ``portfolio_values_daily``, diffs data-quality findings, and finalizes the
     ``RefreshRun`` + value-free ``OperationRun`` receipt.
"""

from __future__ import annotations

import contextlib
import json
import os
import uuid
from collections.abc import Generator
from dataclasses import dataclass
from datetime import UTC, date, datetime
from pathlib import Path
from typing import Any

from sqlalchemy import select
from sqlalchemy.engine import make_url
from sqlalchemy.orm import Session

from portfolio_tracker.config import get_settings
from portfolio_tracker.db import SessionLocal, begin_immediate
from portfolio_tracker.models import (
    CashFlowSourceAttestationEventLink,
    OperationRun,
    RefreshRun,
    RefreshRunStep,
)
from portfolio_tracker.services.canonical_identity import sync_canonical_identities
from portfolio_tracker.services.capture_store import compact_attestation_event_links_to_intervals
from portfolio_tracker.services.evidence import canonical_sha256
from portfolio_tracker.services.ledger_publication import (
    LedgerPublicationReceipt,
    publish_ledger,
)
from portfolio_tracker.services.revision import get_portfolio_revision


class RefreshAlreadyRunningError(RuntimeError):
    """Another refresh process already holds the single-run file lock."""


def _refresh_lock_path() -> Path | None:
    url = make_url(get_settings().resolved_database_url)
    if not url.drivername.startswith("sqlite"):
        return None
    db_path = url.database
    if not db_path or db_path == ":memory:":
        return None
    resolved = Path(db_path).expanduser().resolve()
    return resolved.with_name(f"{resolved.name}.refresh.lock")


@contextlib.contextmanager
def acquire_refresh_lock(lock_path: Path | None = None) -> Generator[None, None, None]:
    """Cross-platform non-blocking advisory single-run lock beside the SQLite file."""
    path = lock_path if lock_path is not None else _refresh_lock_path()
    if path is None:
        yield
        return
    path.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(str(path), os.O_CREAT | os.O_RDWR, 0o600)
    locked = False
    try:
        if os.name == "posix":
            import fcntl

            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                locked = True
            except BlockingIOError as exc:
                raise RefreshAlreadyRunningError("refresh_already_running") from exc
        else:
            import msvcrt

            try:
                msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)  # type: ignore[attr-defined]
                locked = True
            except OSError as exc:
                raise RefreshAlreadyRunningError("refresh_already_running") from exc
        yield
    finally:
        if locked:
            if os.name == "posix":
                import fcntl

                with contextlib.suppress(OSError):
                    fcntl.flock(fd, fcntl.LOCK_UN)
            else:
                import msvcrt

                with contextlib.suppress(OSError):
                    msvcrt.locking(fd, msvcrt.LK_UNLCK, 1)  # type: ignore[attr-defined]
        os.close(fd)


@dataclass(frozen=True)
class PublishPhaseResult:
    publication: LedgerPublicationReceipt
    published_revision: str
    instruments_created: int
    canonical_accounts_created: int


def publish_atomic(
    session: Session,
    *,
    as_of_date: date | None = None,
) -> PublishPhaseResult:
    """Execute the no-network Publish phase inside a single SQLite write transaction."""
    with begin_immediate(session):
        id_result = sync_canonical_identities(session)
        has_legacy_links = (
            session.scalar(select(CashFlowSourceAttestationEventLink.attestation_id).limit(1))
            is not None
        )
        if has_legacy_links:
            compact_attestation_event_links_to_intervals(session, prune_legacy_links=True)
        publication = publish_ledger(session, end_date=as_of_date)
        rev = get_portfolio_revision(session)
    return PublishPhaseResult(
        publication=publication,
        published_revision=rev.short_revision,
        instruments_created=id_result.instruments_created,
        canonical_accounts_created=id_result.canonical_accounts_created,
    )


def start_refresh_run(trigger_source: str = "cli_daily_refresh") -> str:
    """Create and commit a ``running`` RefreshRun row; returns run_id.

    Because callers hold the single-run refresh lock, any previously left-over
    ``running`` row belongs to a crashed/interrupted process and is marked
    ``failed`` with ``error_code="interrupted"`` before starting the new run.
    """
    run_id = uuid.uuid4().hex
    now = datetime.now(UTC)
    with SessionLocal() as session, begin_immediate(session):
        orphaned = session.scalars(select(RefreshRun).where(RefreshRun.status == "running")).all()
        for prev in orphaned:
            prev.status = "failed"
            prev.error_code = "interrupted"
            prev.finished_at = now
        session.add(
            RefreshRun(
                run_id=run_id,
                trigger_source=trigger_source,
                status="running",
                published_revision=None,
                started_at=now,
                finished_at=None,
                error_code=None,
                summary_json=None,
            )
        )
    return run_id


def record_refresh_step(
    run_id: str,
    *,
    step_name: str,
    status: str,
    rows_written: int = 0,
    reason_code: str | None = None,
    detail: dict[str, Any] | None = None,
    started_at: datetime | None = None,
    finished_at: datetime | None = None,
) -> None:
    """Persist one value-free RefreshRunStep record."""
    now = datetime.now(UTC)
    with SessionLocal() as session, begin_immediate(session):
        session.add(
            RefreshRunStep(
                run_id=run_id,
                step_name=step_name,
                status=status,
                rows_written=rows_written,
                reason_code=reason_code,
                detail_json=json.dumps(detail, sort_keys=True) if detail is not None else None,
                started_at=started_at or now,
                finished_at=finished_at or now,
            )
        )


def finish_refresh_run(
    run_id: str,
    *,
    status: str,
    published_revision: str | None = None,
    error_code: str | None = None,
    summary: dict[str, Any] | None = None,
    record_operation_receipt: bool = True,
) -> None:
    """Finalize RefreshRun and optionally append one value-free OperationRun receipt."""
    now = datetime.now(UTC)
    summary_text = json.dumps(summary, sort_keys=True) if summary is not None else None
    with SessionLocal() as session, begin_immediate(session):
        run = session.get(RefreshRun, run_id)
        if run is not None:
            run.status = status
            run.published_revision = published_revision
            run.finished_at = now
            run.error_code = error_code
            run.summary_json = summary_text
        if record_operation_receipt:
            op_status = status if status in {"succeeded", "partial"} else "failed"
            plan_digest = canonical_sha256(
                {"operation": "daily_refresh", "run_id": run_id, "status": status}
            )
            session.add(
                OperationRun(
                    run_id=run_id[:32],
                    operation="daily_refresh",
                    idempotency_key=f"daily_refresh:{run_id}",
                    plan_digest=plan_digest,
                    status=op_status,
                    requested_at=run.started_at if run is not None else now,
                    finished_at=now,
                    receipt_json=summary_text,
                    error_code=error_code,
                )
            )

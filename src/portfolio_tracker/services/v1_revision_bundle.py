"""Revision watermark, revision-coherent bundle, and sync-run history v1 services."""

from __future__ import annotations

import json
from collections.abc import Sequence
from datetime import date, datetime
from typing import Any, Literal, cast

from pydantic import BaseModel, Field
from sqlalchemy import desc, select
from sqlalchemy.orm import Session

from portfolio_tracker.models import LedgerPublication, OperationRun, RefreshRun, RefreshRunStep
from portfolio_tracker.services.account_ledger import latest_ledger_market_day
from portfolio_tracker.services.revision import get_portfolio_revision
from portfolio_tracker.services.v1_accounts import accounts_envelope, build_accounts_result
from portfolio_tracker.services.v1_common import V1Meta

DEFAULT_BUNDLE_INCLUDE: tuple[str, ...] = ("revision", "portfolio-snapshot", "data-quality")
SUPPORTED_BUNDLE_RESOURCES: frozenset[str] = frozenset(
    {
        "revision",
        "accounts",
        "portfolio-snapshot",
        "positions",
        "securities",
        "data-quality",
        "positioning",
        "performance",
        "position-performance",
        "risk",
        "open-tax-lots",
        "benchmark-estimate",
        "sync-runs",
    }
)


def _empty_sync_steps() -> list[SyncRunStepV1]:
    return []


class RevisionV1Result(BaseModel):
    """``GET /api/v1/revision`` — lightweight pollable watermark for downstream apps."""

    meta: V1Meta
    revision: str
    input_fingerprint_sha256: str
    ledger_published: bool
    published_at: datetime | None
    market_day: date | None
    holdings_as_of: date | None
    is_complete: bool
    is_partial: bool
    is_stale: bool
    included_account_ids: list[int]
    lagging_account_ids: list[int]


class SyncRunStepV1(BaseModel):
    step_name: str
    status: str
    rows_written: int
    reason_code: str | None = None
    started_at: datetime
    finished_at: datetime | None = None


class SyncRunRecordV1(BaseModel):
    run_id: str
    kind: Literal["refresh", "operation"]
    name: str
    status: str
    started_at: datetime
    finished_at: datetime | None = None
    published_revision: str | None = None
    error_code: str | None = None
    steps: list[SyncRunStepV1] = Field(default_factory=_empty_sync_steps)
    summary: dict[str, Any] | None = None


class SyncRunsV1Result(BaseModel):
    """``GET /api/v1/sync-runs`` — value-free run history from refresh_runs & operation_runs."""

    meta: V1Meta
    runs: list[SyncRunRecordV1]


class BundleV1Result(BaseModel):
    """``GET /api/v1/bundle`` — multi-resource payload pinned to one DB snapshot revision."""

    meta: V1Meta
    revision: str
    input_fingerprint_sha256: str
    included: list[str]
    resources: dict[str, Any]


def build_revision_v1(
    session: Session,
    *,
    today: date | None = None,
    generated_at: datetime | None = None,
) -> RevisionV1Result:
    accounts = build_accounts_result(session, today=today, generated_at=generated_at)
    rev = get_portfolio_revision(session)
    pub = session.get(LedgerPublication, 1)
    ledger_published = (
        pub is not None and pub.input_fingerprint_sha256 == rev.input_fingerprint_sha256
    )
    included_ids = accounts.meta.account_coverage.included_account_ids
    lagging_ids = accounts.meta.account_coverage.lagging_account_ids
    mday = (
        latest_ledger_market_day(session, account_ids=frozenset(included_ids))
        if included_ids
        else None
    )
    meta = accounts_envelope(
        accounts,
        as_of=accounts.meta.as_of,
        methodology="revision.watermark",
        methodology_version="1",
        links={
            "portfolio_snapshot": "/api/v1/portfolio-snapshot",
            "bundle": "/api/v1/bundle",
            "sync_runs": "/api/v1/sync-runs",
        },
        today=today,
        generated_at=generated_at,
    )
    return RevisionV1Result(
        meta=meta,
        revision=rev.short_revision,
        input_fingerprint_sha256=rev.input_fingerprint_sha256,
        ledger_published=ledger_published,
        published_at=pub.published_at if ledger_published and pub is not None else None,
        market_day=mday,
        holdings_as_of=accounts.meta.as_of,
        is_complete=bool(included_ids) and not meta.is_partial and not meta.is_stale,
        is_partial=meta.is_partial,
        is_stale=meta.is_stale,
        included_account_ids=included_ids,
        lagging_account_ids=lagging_ids,
    )


def build_sync_runs_v1(
    session: Session,
    *,
    limit: int = 50,
    today: date | None = None,
    generated_at: datetime | None = None,
) -> SyncRunsV1Result:
    accounts = build_accounts_result(session, today=today, generated_at=generated_at)
    meta = accounts_envelope(
        accounts,
        as_of=accounts.meta.as_of,
        methodology="sync_runs.audit_log",
        methodology_version="1",
        links={"health": "/api/v1/health", "revision": "/api/v1/revision"},
        today=today,
        generated_at=generated_at,
    )
    records: list[SyncRunRecordV1] = []

    refresh_rows = session.scalars(
        select(RefreshRun).order_by(desc(RefreshRun.started_at)).limit(limit)
    ).all()
    if refresh_rows:
        run_ids = [r.run_id for r in refresh_rows]
        steps_by_run: dict[str, list[SyncRunStepV1]] = {rid: [] for rid in run_ids}
        for step in session.scalars(
            select(RefreshRunStep)
            .where(RefreshRunStep.run_id.in_(run_ids))
            .order_by(RefreshRunStep.step_id)
        ).all():
            steps_by_run[step.run_id].append(
                SyncRunStepV1(
                    step_name=step.step_name,
                    status=step.status,
                    rows_written=step.rows_written,
                    reason_code=step.reason_code,
                    started_at=step.started_at,
                    finished_at=step.finished_at,
                )
            )
        for run in refresh_rows:
            summary_obj: dict[str, Any] | None = None
            if run.summary_json:
                try:
                    loaded = json.loads(run.summary_json)
                    if isinstance(loaded, dict):
                        summary_obj = cast(dict[str, Any], loaded)
                except ValueError:
                    summary_obj = None
            records.append(
                SyncRunRecordV1(
                    run_id=run.run_id,
                    kind="refresh",
                    name=run.trigger_source,
                    status=run.status,
                    started_at=run.started_at,
                    finished_at=run.finished_at,
                    published_revision=run.published_revision,
                    error_code=run.error_code,
                    steps=steps_by_run.get(run.run_id, []),
                    summary=summary_obj,
                )
            )

    op_rows = session.scalars(
        select(OperationRun)
        .where(OperationRun.operation != "daily_refresh")
        .order_by(desc(OperationRun.requested_at))
        .limit(limit)
    ).all()
    for op in op_rows:
        receipt_obj: dict[str, Any] | None = None
        if op.receipt_json:
            try:
                loaded_op = json.loads(op.receipt_json)
                if isinstance(loaded_op, dict):
                    receipt_obj = cast(dict[str, Any], loaded_op)
            except ValueError:
                receipt_obj = None
        records.append(
            SyncRunRecordV1(
                run_id=op.run_id,
                kind="operation",
                name=op.operation,
                status=op.status,
                started_at=op.requested_at,
                finished_at=op.finished_at,
                published_revision=None,
                error_code=op.error_code,
                steps=[],
                summary=receipt_obj,
            )
        )

    records.sort(key=lambda r: r.started_at.isoformat(), reverse=True)
    return SyncRunsV1Result(meta=meta, runs=records[:limit])


def normalize_bundle_includes(include: Sequence[str] | None) -> list[str]:
    """Parse repeatable or comma-separated resource names; validate against allowlist."""
    if not include:
        return list(DEFAULT_BUNDLE_INCLUDE)
    out: list[str] = []
    for raw in include:
        for part in raw.split(","):
            name = part.strip()
            if name and name not in out:
                out.append(name)
    return out or list(DEFAULT_BUNDLE_INCLUDE)

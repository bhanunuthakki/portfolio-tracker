"""Local SQLite backup job.

Why this matters for a Plaid-backed tracker:

  * Plaid retains investment-transactions data for ~24 months. Anything older
    is permanently inaccessible from their API.
  * Our `investment_transactions` table is the canonical record of every
    buy / sell / dividend / cashflow we've ever ingested. If this table is
    lost, the historical TWR backfill can't be reconstructed.
  * Same goes for `holdings_snapshots` — once we've recorded a daily position
    snapshot, that's an artifact ONLY we have. Plaid won't replay it.

The DB itself is durable on disk (SQLite file), but a single accidental
`rm portfolio.db` or disk failure wipes everything. This job creates an
atomic, transactionally-consistent copy in
`backups/portfolio_<UTC timestamp>.db`
using SQLite's online backup API (works while the API server is running).

Every run gets a distinct filename, so a pre-migration backup cannot overwrite
an earlier backup from the same day. Old backups beyond `--keep` days are NOT
auto-pruned — your call.

Run manually:
    python -m portfolio_tracker.jobs.backup
    python -m portfolio_tracker.jobs.backup --keep 90       # auto-prune
"""

from __future__ import annotations

import contextlib
import os
import re
import sqlite3
from datetime import UTC, date, datetime
from pathlib import Path

import typer

from portfolio_tracker.config import PROJECT_ROOT, get_settings

# Matches standard automatic backup files (`portfolio_YYYY-MM-DD.db` and
# `portfolio_YYYY-MM-DDTHHMMSS.ffffffZ.db`) while excluding governed labeled
# backups such as `portfolio_<timestamp>_pre-0034.db`.
_AUTO_BACKUP_RE = re.compile(r"^portfolio_(\d{4}-\d{2}-\d{2})(?:T\d{6}(?:\.\d+)?Z)?\.db$")


def run(keep_days: int | None = None) -> Path:
    """Take a consistent snapshot of the SQLite DB. Returns the backup path."""
    db_path = _resolve_sqlite_path()
    if not db_path.exists():
        raise FileNotFoundError(f"database not found at {db_path}")

    backups_dir = PROJECT_ROOT / "backups"
    backups_dir.mkdir(exist_ok=True)
    timestamp = datetime.now(UTC).strftime("%Y-%m-%dT%H%M%S.%fZ")
    target = backups_dir / f"portfolio_{timestamp}.db"

    # SQLite's online backup API: copies the DB even while connections are open.
    # Equivalent to `VACUUM INTO`, but works on older SQLite versions too.
    src = sqlite3.connect(str(db_path), timeout=30.0)
    try:
        src.execute("PRAGMA busy_timeout = 30000")
        dest = sqlite3.connect(str(target), timeout=30.0)
        try:
            dest.execute("PRAGMA busy_timeout = 30000")
            src.backup(dest)
        finally:
            dest.close()
    finally:
        src.close()

    with contextlib.suppress(OSError):
        os.chmod(target, 0o600)

    _verify_backup_integrity(target)

    if keep_days is not None:
        _prune(backups_dir, keep_days)

    return target


def _verify_backup_integrity(target: Path) -> None:
    """Confirm the written SQLite backup passes integrity and FK checks."""
    check = sqlite3.connect(f"{target.resolve().as_uri()}?mode=ro", uri=True, timeout=30.0)
    try:
        integrity = check.execute("PRAGMA integrity_check").fetchall()
        fk_violations = check.execute("PRAGMA foreign_key_check").fetchall()
    finally:
        check.close()
    if integrity != [("ok",)] or fk_violations:
        target.unlink(missing_ok=True)
        raise RuntimeError(
            f"backup integrity check failed for {target.name}: "
            f"integrity={integrity!r}, fk_violations={len(fk_violations)}"
        )


def _resolve_sqlite_path() -> Path:
    url = get_settings().resolved_database_url
    prefix = "sqlite:///"
    if not url.startswith(prefix):
        raise ValueError(f"backup job only supports SQLite (got DATABASE_URL prefix in {url!r})")
    return Path(url[len(prefix) :])


def _prune(backups_dir: Path, keep_days: int) -> None:
    """Delete automatic backup files whose embedded ISO date is older than keep_days.

    Governed labeled backups (`portfolio_<ts>_<label>.db`) are never pruned here.
    """
    today = date.today()
    for path in sorted(backups_dir.glob("portfolio_*.db")):
        match = _AUTO_BACKUP_RE.fullmatch(path.name)
        if match is None:
            continue
        try:
            backup_date = date.fromisoformat(match.group(1))
        except ValueError:
            continue
        if (today - backup_date).days > keep_days:
            path.unlink()


def main(
    keep: int | None = typer.Option(None, help="If set, delete backup files older than KEEP days."),
) -> None:
    target = run(keep_days=keep)
    size_mb = target.stat().st_size / (1024 * 1024)
    print(f"backup written: {target}  ({size_mb:.2f} MB)")
    if keep is not None:
        print(f"pruned files older than {keep} days from {target.parent}")


if __name__ == "__main__":
    typer.run(main)

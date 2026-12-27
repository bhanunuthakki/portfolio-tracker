"""Preview and import one account's open tax lots from a broker CSV.

    python -m portfolio_tracker.jobs.import_open_tax_lots preview \\
        --account-id 1 --csv lots.csv --as-of 2026-09-03 --preview lots.preview.json
    python -m portfolio_tracker.jobs.import_open_tax_lots commit \\
        --account-id 1 --csv lots.csv --as-of 2026-09-03 \\
        --expected-plan-digest <digest> --idempotency-key <unique key>

Preview is read-only. Stdout carries only counts and the plan digest; the lots,
unmatched tickers, and differences go to the owner-only preview file. Commit
needs the same arguments as the preview, backs up the database, and refuses a
changed file. File formats and rules: `services/open_tax_lots.py`.
"""

from __future__ import annotations

import argparse
import json
from collections.abc import Sequence
from datetime import date
from pathlib import Path

from portfolio_tracker.db import SessionLocal
from portfolio_tracker.services.evidence import paths_alias, write_private_file
from portfolio_tracker.services.open_tax_lots import (
    FORMATS,
    OpenTaxLotsImportError,
    OpenTaxLotsPlan,
    commit_open_tax_lots_import,
    plan_payload,
    preview_open_tax_lots_import,
)


def _write_preview(plan: OpenTaxLotsPlan, destination: Path, csv_path: Path) -> None:
    if paths_alias(destination, csv_path):
        raise OpenTaxLotsImportError("preview_would_overwrite_csv")
    destination.parent.mkdir(parents=True, exist_ok=True)
    encoded = (json.dumps(plan_payload(plan), indent=2, sort_keys=True) + "\n").encode("utf-8")
    write_private_file(destination, encoded, replace=True)


def _build_argparser() -> argparse.ArgumentParser:
    shared = argparse.ArgumentParser(add_help=False)
    shared.add_argument("--account-id", required=True, type=int)
    shared.add_argument("--csv", required=True, type=Path)
    shared.add_argument(
        "--as-of", required=True, type=date.fromisoformat, help="Date of the export (YYYY-MM-DD)."
    )
    shared.add_argument("--format", choices=FORMATS, help="Default: detected from the headers.")
    shared.add_argument(
        "--replace-account",
        action="store_true",
        help="Also remove the account's lots for positions that are not in the file.",
    )
    parser = argparse.ArgumentParser(prog="portfolio_tracker.jobs.import_open_tax_lots")
    sub = parser.add_subparsers(dest="command", required=True)
    preview = sub.add_parser("preview", parents=[shared])
    preview.add_argument(
        "--preview", required=True, type=Path, help="Owner-only file for the full plan."
    )
    commit = sub.add_parser("commit", parents=[shared])
    commit.add_argument("--expected-plan-digest", required=True)
    commit.add_argument("--idempotency-key", required=True)
    return parser


def _preview(args: argparse.Namespace) -> int:
    with SessionLocal() as session:
        plan = preview_open_tax_lots_import(
            session, args.account_id, args.csv, args.as_of, args.format, args.replace_account
        )
    _write_preview(plan, args.preview, args.csv)
    print(
        f"DRY RUN format={plan.parsed.broker_format} lots={len(plan.parsed.lots)} "
        f"positions={len(plan.positions)} not_matching_holdings={plan.mismatched_positions} "
        f"lots_to_remove={plan.lots_to_remove} "
        f"replaces_newer_positions={plan.replaces_newer_positions} "
        f"skipped_rows={sum(plan.parsed.skipped_rows.values())}"
    )
    print(f"plan_digest={plan.plan_digest}")
    if plan.unresolved:
        print(f"COMMIT BLOCKED: {len(plan.unresolved)} tickers unresolved; see the preview file.")
        return 1
    return 0


def _commit(args: argparse.Namespace) -> int:
    with SessionLocal() as session:
        result = commit_open_tax_lots_import(
            session,
            args.account_id,
            args.csv,
            args.as_of,
            args.format,
            args.replace_account,
            expected_plan_digest=args.expected_plan_digest,
            idempotency_key=args.idempotency_key,
        )
    state = "Already imported" if result.replayed else "Imported"
    print(
        f"{state} lots={result.receipt['lots_written']} removed={result.receipt['lots_removed']} "
        f"run_id={result.run_id}"
    )
    return 0


def main(argv: Sequence[str] | None = None) -> int:
    args = _build_argparser().parse_args(argv)
    try:
        return _preview(args) if args.command == "preview" else _commit(args)
    except OpenTaxLotsImportError as exc:
        print(f"REFUSED: {exc.code}")
        for problem in exc.problems:
            print(f"  {problem}")
        return 1


if __name__ == "__main__":
    raise SystemExit(main())

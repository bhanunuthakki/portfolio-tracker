"""Import open tax lots from a broker's unrealized gain/loss CSV.

Preview -> plan digest -> commit. Preview never writes. A commit needs the exact
preview digest and an idempotency key, takes a verified backup of a file-backed
database, replaces the affected positions' lots as a set, and records a
value-free receipt in `operation_runs`, all in one transaction.

Two file kinds are read:

  * the canonical file:
    `ticker,quantity,acquisition_date,cost_basis,adjusted_cost_basis,covered,`
    `wash_sale_disallowed,term,notes`. Only the ticker, the quantity, and one of
    the two basis columns are required.
  * a broker export, whose headers are matched through one alias table. The
    broker is detected from headers only it uses, or named with `--format`.

A row that is not blank, a total, a cash balance, or footer text must parse in
full; the import refuses the whole file otherwise. Errors name rows and columns,
never values, because the values are holdings.

What reads the lots afterwards: `services/cost_basis.py`.
"""

from __future__ import annotations

import csv
import io
import json
import re
from collections import defaultdict
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, date, datetime
from decimal import Decimal
from pathlib import Path
from typing import Any, Literal, TypeAlias

from sqlalchemy import delete, func, select, text
from sqlalchemy.orm import Session

from portfolio_tracker.models import (
    HoldingSnapshot,
    OpenTaxLot,
    OperationRun,
    Security,
    TickerOverride,
)
from portfolio_tracker.services.account_ledger import is_option_security
from portfolio_tracker.services.active_items import active_account_ids
from portfolio_tracker.services.cost_basis import (
    load_lots_bases,
    load_override_bases,
    quantity_diverged,
    resolve_basis,
)
from portfolio_tracker.services.evidence import (
    canonical_sha256,
    decimal_text,
    optional_decimal_text,
    sha256_hex,
)
from portfolio_tracker.services.provider_transaction_corrections import record_operation_run
from portfolio_tracker.services.schema_migration import (
    MigrationRefusedError,
    take_verified_backup,
)

OPERATION = "import_open_tax_lots"
CANONICAL = "canonical"

LotStatus: TypeAlias = Literal["matched", "quantity_mismatch", "not_held", "no_snapshot"]

_MAX_KEY_LENGTH = 128
_MAX_REPORTED_PROBLEMS = 20
# Some exports put a title and a timestamp above the header.
_HEADER_SEARCH_ROWS = 20

_CANONICAL_COLUMNS = frozenset(
    {
        "ticker",
        "quantity",
        "acquisition_date",
        "cost_basis",
        "adjusted_cost_basis",
        "covered",
        "wash_sale_disallowed",
        "term",
        "notes",
    }
)

# Normalized header -> field. Per-share columns ("Cost/Share", "Average Cost
# Basis") are deliberately absent: they must never be read as a total.
_ALIASES: dict[str, str] = {
    "ticker": "ticker",
    "symbol": "ticker",
    "instrument": "ticker",
    "security symbol": "ticker",
    "quantity": "quantity",
    "qty": "quantity",
    "qty quantity": "quantity",
    "shares": "quantity",
    "open quantity": "quantity",
    "current quantity": "quantity",
    "acquisition date": "acquisition_date",
    "date acquired": "acquisition_date",
    "acquired date": "acquisition_date",
    "acquired": "acquisition_date",
    "open date": "acquisition_date",
    "opened date": "acquisition_date",
    "date opened": "acquisition_date",
    "purchase date": "acquisition_date",
    "cost basis": "cost_basis",
    "cost basis total": "cost_basis",
    "total cost basis": "cost_basis",
    "total cost": "cost_basis",
    "original cost basis": "cost_basis",
    "adjusted cost basis": "adjusted_cost_basis",
    "adjusted cost": "adjusted_cost_basis",
    "adjusted basis": "adjusted_cost_basis",
    "covered": "covered",
    "covered noncovered": "covered",
    "covered uncovered": "covered",
    "covered status": "covered",
    "wash sale disallowed": "wash_sale_disallowed",
    "wash sale loss disallowed": "wash_sale_disallowed",
    "wash sale adjustment": "wash_sale_disallowed",
    "wash sale": "wash_sale_disallowed",
    "disallowed loss": "wash_sale_disallowed",
    "term": "term",
    "holding period": "term",
    "notes": "notes",
    "account": "account",
    "account number": "account",
    "account name": "account",
}

# Headers that identify a broker: any one full set is enough. These have not been
# checked against a real export; `--format` skips them when a broker differs.
_BROKER_MARKERS: dict[str, tuple[frozenset[str], ...]] = {
    "schwab": (frozenset({"holding period"}), frozenset({"cost share"})),
    "fidelity": (frozenset({"cost basis total"}), frozenset({"average cost basis"})),
    "robinhood": (frozenset({"instrument"}),),
    "sofi": (frozenset({"covered noncovered"}), frozenset({"total cost", "adjusted cost"})),
}
FORMATS: tuple[str, ...] = (CANONICAL, *_BROKER_MARKERS)

_BLANKS = frozenset({"", "n/a", "na", "-", "--", "---", "—", "unknown", "not available"})
_TOTAL_LABEL = re.compile(
    r"(?:(?:grand|sub|account|positions?)[ -]?)?totals?(?: (?:long|short)[ -]term)?:?",
    re.IGNORECASE,
)
_CASH_LABELS = frozenset(
    {
        "cash",
        "usd",
        "cur:usd",
        "cash & cash investments",
        "cash and cash investments",
        "cash balance",
        "pending activity",
    }
)
_AMOUNT = re.compile(r"(?:\d{1,3}(?:,\d{3})+|\d+)(?:\.\d*)?|\.\d+")
_OCC_SYMBOL = re.compile(r"[A-Z0-9]{1,6}\d{6}[CP]\d{8}")
_TERMS: dict[str, str] = {
    "short": "short",
    "short term": "short",
    "st": "short",
    "long": "long",
    "long term": "long",
    "lt": "long",
    "unknown": "unknown",
    "mixed": "unknown",
    "various": "unknown",
}
_COVERED: dict[str, bool] = {
    "covered": True,
    "yes": True,
    "y": True,
    "true": True,
    "noncovered": False,
    "non covered": False,
    "uncovered": False,
    "not covered": False,
    "no": False,
    "n": False,
    "false": False,
}

# The columns' scale and integer digits (`models.OpenTaxLot`).
_QUANTITY_STEP = Decimal("1e-10")
_MONEY_STEP = Decimal("1e-6")
_QUANTITY_LIMIT = Decimal("1e8")
_MONEY_LIMIT = Decimal("1e12")
_CENT = Decimal("0.01")


class OpenTaxLotsImportError(RuntimeError):
    """A stable refusal code, plus value-free problem lines for the operator."""

    def __init__(self, code: str, problems: Sequence[str] = ()) -> None:
        super().__init__("; ".join((code, *problems)))
        self.code = code
        self.problems = tuple(problems)


@dataclass(frozen=True, slots=True)
class ParsedLot:
    row_number: int
    ticker: str
    quantity: Decimal
    adjusted_cost_basis: Decimal
    cost_basis: Decimal | None = None
    acquisition_date: date | None = None
    covered: bool | None = None
    wash_sale_disallowed: Decimal | None = None
    term: str | None = None
    notes: str | None = None


@dataclass(frozen=True, slots=True)
class ParsedFile:
    broker_format: str
    source_sha256: str
    lots: tuple[ParsedLot, ...]
    skipped_rows: Mapping[str, int]
    ignored_columns: tuple[str, ...]


@dataclass(frozen=True, slots=True)
class UnresolvedTicker:
    ticker: str
    reason: Literal["not_found", "ambiguous"]
    lot_count: int


@dataclass(frozen=True, slots=True)
class PositionComparison:
    """One position's imported lots against the latest snapshot and current basis."""

    security_id: int
    ticker: str
    lot_count: int
    lot_quantity: Decimal
    held_quantity: Decimal | None
    quantity_delta: Decimal | None
    status: LotStatus
    adjusted_cost_basis: Decimal
    current_cost_basis: Decimal | None
    current_cost_basis_source: str | None
    cost_basis_delta: Decimal | None


@dataclass(frozen=True, slots=True)
class OpenTaxLotsPlan:
    account_id: int
    as_of_date: date
    replace_account: bool
    parsed: ParsedFile
    resolved: tuple[tuple[int, ParsedLot], ...]  # (security_id, lot)
    unresolved: tuple[UnresolvedTicker, ...]
    positions: tuple[PositionComparison, ...]
    holdings_as_of: date | None
    lots_to_remove: int
    # Positions whose stored lots carry a later as-of date than this file.
    replaces_newer_positions: int
    plan_digest: str

    @property
    def mismatched_positions(self) -> int:
        return sum(position.status != "matched" for position in self.positions)


@dataclass(frozen=True, slots=True)
class OpenTaxLotsImportResult:
    run_id: str
    replayed: bool
    receipt: dict[str, Any]


# --- cells -------------------------------------------------------------------


def _is_blank(cell: str) -> bool:
    return cell.strip().lower() in _BLANKS


def _words(cell: str) -> str:
    """Lowercase words only: `Covered/Noncovered` -> `covered noncovered`."""
    return " ".join(re.findall(r"[a-z0-9]+", cell.lower()))


def _parse_amount(cell: str) -> Decimal | None:
    """A number, or None for a blank. Raises ValueError on anything else."""
    if _is_blank(cell):
        return None
    raw = cell.strip().replace("$", "").replace(" ", "")
    negative = raw.startswith("(") and raw.endswith(")")
    if negative:
        raw = raw[1:-1]
    if raw[:1] in ("-", "+"):
        if negative:
            raise ValueError("two signs")
        negative = raw[0] == "-"
        raw = raw[1:]
    if _AMOUNT.fullmatch(raw) is None:
        raise ValueError("not a number")
    value = Decimal(raw.replace(",", ""))
    return -value if negative else value


def _parse_scaled(cell: str, step: Decimal, limit: Decimal) -> Decimal | None:
    value = _parse_amount(cell)
    if value is None:
        return None
    if abs(value) >= limit:
        raise ValueError("too large")
    return value.quantize(step)


def _parse_date(cell: str) -> date | None:
    # "Various" is how brokers label a lot merged from several purchases.
    if _is_blank(cell) or cell.strip().lower() == "various":
        return None
    for pattern in ("%m/%d/%Y", "%Y-%m-%d"):
        try:
            return datetime.strptime(cell.strip(), pattern).date()
        except ValueError:
            continue
    raise ValueError("not a date")


def _parse_term(cell: str) -> str | None:
    words = _words(cell)
    if words in _TERMS:
        return _TERMS[words]
    if _is_blank(cell):
        return None
    raise ValueError("not a term")


def _parse_covered(cell: str) -> bool | None:
    if _is_blank(cell):
        return None
    words = _words(cell)
    if words not in _COVERED:
        raise ValueError("not a covered status")
    return _COVERED[words]


def ticker_key(ticker: str) -> str:
    """Compare tickers across brokers: `brk/b`, `BRK B`, `BRK.B` are one key."""
    raw = ticker.strip().upper().rstrip("*")
    compact = re.sub(r"\s+", "", raw)
    if _OCC_SYMBOL.fullmatch(compact):
        return compact
    return re.sub(r"[\s./-]+", ".", raw)


# --- file --------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class _Header:
    row_index: int
    names: tuple[str, ...]  # normalized header of each column
    fields: Mapping[str, int]  # field -> column index
    ignored: tuple[str, ...]


def _read_rows(csv_path: Path) -> tuple[list[tuple[int, list[str]]], str]:
    try:
        payload = csv_path.read_bytes()
    except OSError as exc:
        raise OpenTaxLotsImportError("csv_unreadable") from exc
    try:
        decoded = payload.decode("utf-8-sig")
        reader = csv.reader(io.StringIO(decoded, newline=""), strict=True)
        rows = [(reader.line_num, [cell.strip() for cell in row]) for row in reader]
    except UnicodeDecodeError as exc:
        raise OpenTaxLotsImportError("csv_not_utf8") from exc
    except csv.Error as exc:
        raise OpenTaxLotsImportError("csv_malformed") from exc
    return rows, sha256_hex(payload)


def _find_header(rows: Sequence[tuple[int, list[str]]]) -> _Header:
    for index, (_line, cells) in enumerate(rows[:_HEADER_SEARCH_ROWS]):
        names = tuple(_words(cell) for cell in cells)
        columns: dict[str, list[int]] = defaultdict(list)
        for position, name in enumerate(names):
            if name in _ALIASES:
                columns[_ALIASES[name]].append(position)
        if not {"ticker", "quantity"} <= columns.keys():
            continue
        if not {"cost_basis", "adjusted_cost_basis"} & columns.keys():
            continue
        # Account name and number both describe the account; one of them is enough.
        repeated = sorted(f for f, at in columns.items() if len(at) > 1 and f != "account")
        if repeated:
            raise OpenTaxLotsImportError(
                "duplicate_columns", [f"more than one column holds {f}" for f in repeated]
            )
        ignored = tuple(name for name in names if name and name not in _ALIASES)
        return _Header(index, names, {f: at[0] for f, at in columns.items()}, ignored)
    raise OpenTaxLotsImportError(
        "header_not_found", ["need columns for the ticker, the quantity, and a total cost basis"]
    )


def _detect_format(header: _Header, requested: str | None) -> str:
    present = frozenset(name for name in header.names if name)
    is_canonical = {name.replace(" ", "_") for name in present} <= _CANONICAL_COLUMNS
    if requested is not None:
        if requested not in FORMATS:
            raise OpenTaxLotsImportError("unknown_format", [f"use one of {', '.join(FORMATS)}"])
        if requested == CANONICAL and not is_canonical:
            raise OpenTaxLotsImportError("not_canonical", ["the file has other column names"])
        return requested
    if is_canonical:
        return CANONICAL
    matches = [
        name for name, markers in _BROKER_MARKERS.items() if any(m <= present for m in markers)
    ]
    if len(matches) != 1:
        raise OpenTaxLotsImportError(
            "format_not_detected", [f"pass --format with one of {', '.join(FORMATS)}"]
        )
    return matches[0]


def _skip_reason(cells: Sequence[str], header: _Header) -> str | None:
    """Why a row holds no lot, or None when it must parse as one."""
    filled = [cell for cell in cells if cell]
    if not filled:
        return "blank"
    if tuple(_words(cell) for cell in cells) == header.names:
        return "repeated_header"

    def cell(field: str) -> str:
        position = header.fields.get(field)
        return cells[position] if position is not None and position < len(cells) else ""

    ticker = cell("ticker")
    if _TOTAL_LABEL.fullmatch(ticker or filled[0]):
        return "total"
    basis_blank = _is_blank(cell("cost_basis")) and _is_blank(cell("adjusted_cost_basis"))
    # `**` is the core cash position; a cash row states a balance, not a basis.
    if basis_blank and (ticker.lower() in _CASH_LABELS or ticker.endswith("**")):
        return "cash"
    # Disclaimers and timestamps are one sentence in one cell. A lone word could
    # be a lot whose other cells are missing, so that still has to parse.
    if len(filled) == 1 and " " in filled[0]:
        return "footer"
    return None


def _parse_lot(
    line: int, cells: Sequence[str], header: _Header, *, canonical: bool, as_of_date: date
) -> tuple[ParsedLot | None, list[str]]:
    problems: list[str] = []

    def problem(message: str) -> None:
        problems.append(f"row {line}: {message}")

    if len(cells) < len(header.names) or any(cells[len(header.names) :]):
        problem("cell count differs from the header")
        return None, problems

    def cell(field: str) -> str:
        position = header.fields.get(field)
        return cells[position] if position is not None else ""

    ticker = cell("ticker")
    if _is_blank(ticker):
        problem("ticker is blank")

    def amount(field: str, step: Decimal, limit: Decimal) -> Decimal | None:
        try:
            return _parse_scaled(cell(field), step, limit)
        except ValueError:
            problem(f"{field} is not a valid number")
            return None

    quantity = amount("quantity", _QUANTITY_STEP, _QUANTITY_LIMIT)
    original = amount("cost_basis", _MONEY_STEP, _MONEY_LIMIT)
    adjusted = amount("adjusted_cost_basis", _MONEY_STEP, _MONEY_LIMIT)
    wash_sale = amount("wash_sale_disallowed", _MONEY_STEP, _MONEY_LIMIT)
    acquired: date | None = None
    try:
        acquired = _parse_date(cell("acquisition_date"))
    except ValueError:
        problem("acquisition_date is not MM/DD/YYYY or YYYY-MM-DD")
    if acquired is not None and acquired > as_of_date:
        problem("acquisition_date is after the as-of date")
    term: str | None = None
    try:
        term = _parse_term(cell("term"))
    except ValueError:
        problem("term is not short or long")
    covered: bool | None = None
    try:
        covered = _parse_covered(cell("covered"))
    except ValueError:
        problem("covered is not covered or noncovered")
    if problems:
        return None, problems

    if quantity is None or quantity == 0:
        problem("quantity is blank or zero")
        return None, problems
    if wash_sale is not None:
        wash_sale = abs(wash_sale)
    if adjusted is None and original is not None:
        if canonical:
            if wash_sale and quantity < 0:
                problem("a short lot with a wash sale needs adjusted_cost_basis")
            adjusted = original + (wash_sale or 0)
        elif wash_sale:
            # Brokers differ on whether the one basis they print includes it.
            problem("a wash sale is stated without an adjusted cost basis")
        else:
            adjusted, original = original, None
    if adjusted is None:
        if not problems:
            problem("cost basis is blank")
        return None, problems
    if quantity < 0:
        # Brokers print short proceeds with either sign; they are stored negative.
        adjusted = -abs(adjusted)
        original = None if original is None else -abs(original)
    elif adjusted < 0 or (original is not None and original < 0):
        problem("cost basis is negative on a long lot")
    if problems:
        return None, problems
    lot = ParsedLot(
        row_number=line,
        ticker=ticker,
        quantity=quantity,
        adjusted_cost_basis=adjusted,
        cost_basis=original,
        acquisition_date=acquired,
        covered=covered,
        wash_sale_disallowed=wash_sale,
        term=term,
        notes=cell("notes") or None,
    )
    return lot, problems


def _drop_position_summaries(lots: Sequence[ParsedLot]) -> tuple[list[ParsedLot], int]:
    """Drop a position's own summary row when the file also lists its lots.

    The summary has no acquisition date and repeats the sum of the other rows;
    keeping it would count the position twice.
    """
    by_ticker: dict[str, list[ParsedLot]] = defaultdict(list)
    for lot in lots:
        by_ticker[ticker_key(lot.ticker)].append(lot)
    summaries: set[int] = set()
    for group in by_ticker.values():
        undated = [lot for lot in group if lot.acquisition_date is None]
        others = [lot for lot in group if lot.acquisition_date is not None]
        if len(undated) != 1 or not others:
            continue
        summary = undated[0]
        basis_gap = abs(
            summary.adjusted_cost_basis
            - sum((lot.adjusted_cost_basis for lot in others), Decimal(0))
        )
        if summary.quantity == sum(
            (lot.quantity for lot in others), Decimal(0)
        ) and basis_gap <= _CENT * len(others):
            summaries.add(summary.row_number)
    return [lot for lot in lots if lot.row_number not in summaries], len(summaries)


def parse_open_tax_lots_csv(
    csv_path: Path, *, as_of_date: date, broker_format: str | None = None
) -> ParsedFile:
    """Read one account's lots. Refuses the whole file on any malformed row."""
    rows, source_sha256 = _read_rows(csv_path)
    header = _find_header(rows)
    detected = _detect_format(header, broker_format)
    lots: list[ParsedLot] = []
    problems: list[str] = []
    skipped: dict[str, int] = defaultdict(int)
    accounts: set[str] = set()
    account_column = header.fields.get("account")
    for line, cells in rows[header.row_index + 1 :]:
        reason = _skip_reason(cells, header)
        if reason is not None:
            skipped[reason] += 1
            continue
        lot, row_problems = _parse_lot(
            line, cells, header, canonical=detected == CANONICAL, as_of_date=as_of_date
        )
        problems.extend(row_problems)
        if lot is None:
            continue
        lots.append(lot)
        if account_column is not None and cells[account_column]:
            accounts.add(cells[account_column])
    if problems:
        shown = problems[:_MAX_REPORTED_PROBLEMS]
        if len(problems) > len(shown):
            shown.append(f"and {len(problems) - len(shown)} more")
        raise OpenTaxLotsImportError("malformed_rows", shown)
    if len(accounts) > 1:
        raise OpenTaxLotsImportError(
            "several_accounts_in_file", ["export or keep one account per file"]
        )
    lots, summaries = _drop_position_summaries(lots)
    if summaries:
        skipped["position_summary"] = summaries
    if not lots:
        raise OpenTaxLotsImportError("no_lots_in_file")
    return ParsedFile(detected, source_sha256, tuple(lots), dict(skipped), header.ignored)


# --- plan --------------------------------------------------------------------


def lot_status(
    lot_quantity: Decimal, held_quantity: Decimal | None, *, has_snapshot: bool
) -> LotStatus:
    if not has_snapshot:
        return "no_snapshot"
    if held_quantity is None or held_quantity == 0:
        return "not_held"
    return "quantity_mismatch" if quantity_diverged(held_quantity, lot_quantity) else "matched"


def latest_account_holdings(
    session: Session, account_id: int
) -> tuple[date | None, dict[int, HoldingSnapshot]]:
    """The account's own latest snapshot, by security."""
    latest = session.scalar(
        select(func.max(HoldingSnapshot.snapshot_date)).where(
            HoldingSnapshot.account_id == account_id
        )
    )
    if latest is None:
        return None, {}
    rows = session.scalars(
        select(HoldingSnapshot)
        .where(HoldingSnapshot.account_id == account_id)
        .where(HoldingSnapshot.snapshot_date == latest)
    )
    return latest, {row.security_id: row for row in rows}


def _resolve_tickers(
    session: Session, lots: Sequence[ParsedLot], held: Mapping[int, HoldingSnapshot]
) -> tuple[list[tuple[int, ParsedLot]], list[UnresolvedTicker]]:
    candidates: dict[str, set[int]] = defaultdict(set)
    for security_id, ticker in session.execute(select(Security.security_id, Security.ticker)):
        if ticker:
            candidates[ticker_key(ticker)].add(security_id)
    for security_id, ticker in session.execute(
        select(TickerOverride.security_id, TickerOverride.ticker)
    ):
        candidates[ticker_key(ticker)].add(security_id)

    by_ticker: dict[str, list[ParsedLot]] = defaultdict(list)
    for lot in lots:
        by_ticker[ticker_key(lot.ticker)].append(lot)
    resolved: list[tuple[int, ParsedLot]] = []
    unresolved: list[UnresolvedTicker] = []
    for key, group in by_ticker.items():
        found = candidates.get(key, set())
        # Two providers can each have a row for one ticker; the held one is meant.
        matches = {sid for sid in found if sid in held and held[sid].quantity != 0} or found
        if len(matches) == 1:
            security_id = next(iter(matches))
            resolved.extend((security_id, lot) for lot in group)
        else:
            unresolved.append(
                UnresolvedTicker(
                    group[0].ticker, "ambiguous" if matches else "not_found", len(group)
                )
            )
    return resolved, unresolved


def _lot_payload(security_id: int | None, lot: ParsedLot) -> dict[str, object]:
    return {
        "security_id": security_id,
        "ticker": ticker_key(lot.ticker),
        "quantity": decimal_text(lot.quantity),
        "acquisition_date": lot.acquisition_date.isoformat() if lot.acquisition_date else None,
        "cost_basis": optional_decimal_text(lot.cost_basis),
        "adjusted_cost_basis": decimal_text(lot.adjusted_cost_basis),
        "covered": lot.covered,
        "wash_sale_disallowed": optional_decimal_text(lot.wash_sale_disallowed),
        "term": lot.term,
        "notes": lot.notes,
    }


def _plan_digest(
    account_id: int,
    as_of_date: date,
    replace_account: bool,
    parsed: ParsedFile,
    resolved: Sequence[tuple[int, ParsedLot]],
) -> str:
    """Binds the lots and where they go, not their order in the file."""
    security_by_row = {lot.row_number: security_id for security_id, lot in resolved}
    lots = [_lot_payload(security_by_row.get(lot.row_number), lot) for lot in parsed.lots]
    return canonical_sha256(
        {
            "operation": OPERATION,
            "account_id": account_id,
            "as_of_date": as_of_date.isoformat(),
            "replace_account": replace_account,
            "broker_format": parsed.broker_format,
            "lots": sorted(lots, key=lambda lot: json.dumps(lot, sort_keys=True)),
        }
    )


def _compare_positions(
    session: Session,
    account_id: int,
    resolved: Sequence[tuple[int, ParsedLot]],
    held: Mapping[int, HoldingSnapshot],
    *,
    has_snapshot: bool,
) -> list[PositionComparison]:
    overrides = load_override_bases(session)
    stored_lots = load_lots_bases(session)
    grouped: dict[int, list[ParsedLot]] = defaultdict(list)
    for security_id, lot in resolved:
        grouped[security_id].append(lot)
    out: list[PositionComparison] = []
    for security_id, group in grouped.items():
        security = session.get_one(Security, security_id)
        holding = held.get(security_id)
        lot_quantity = sum((lot.quantity for lot in group), Decimal(0))
        basis = sum((lot.adjusted_cost_basis for lot in group), Decimal(0))
        current = (
            None
            if holding is None
            else resolve_basis(
                quantity=holding.quantity,
                market_value=holding.institution_value,
                broker_cost_basis=holding.cost_basis,
                override=overrides.get((account_id, security_id)),
                lots=stored_lots.get((account_id, security_id)),
                is_option=is_option_security(security),
            )
        )
        current_amount = current.amount if current is not None else None
        out.append(
            PositionComparison(
                security_id=security_id,
                ticker=security.ticker or group[0].ticker,
                lot_count=len(group),
                lot_quantity=lot_quantity,
                held_quantity=holding.quantity if holding is not None else None,
                quantity_delta=lot_quantity - holding.quantity if holding is not None else None,
                status=lot_status(
                    lot_quantity,
                    holding.quantity if holding is not None else None,
                    has_snapshot=has_snapshot,
                ),
                adjusted_cost_basis=basis,
                current_cost_basis=current_amount,
                current_cost_basis_source=current.source if current is not None else None,
                cost_basis_delta=None if current_amount is None else basis - current_amount,
            )
        )
    return sorted(out, key=lambda position: position.ticker)


def preview_open_tax_lots_import(
    session: Session,
    account_id: int,
    csv_path: Path,
    as_of_date: date,
    broker_format: str | None = None,
    replace_account: bool = False,
) -> OpenTaxLotsPlan:
    """Parse, match tickers, and compare with the latest snapshot. Never writes."""
    if account_id not in active_account_ids(session):
        raise OpenTaxLotsImportError("account_not_active")
    if as_of_date > date.today():
        raise OpenTaxLotsImportError("as_of_date_in_future")
    parsed = parse_open_tax_lots_csv(csv_path, as_of_date=as_of_date, broker_format=broker_format)
    holdings_as_of, held = latest_account_holdings(session, account_id)
    resolved, unresolved = _resolve_tickers(session, parsed.lots, held)
    affected = {security_id for security_id, _lot in resolved}
    replaced = [
        (security_id, stored_as_of)
        for security_id, stored_as_of in session.execute(
            select(OpenTaxLot.security_id, OpenTaxLot.as_of_date).where(
                OpenTaxLot.account_id == account_id
            )
        )
        if replace_account or security_id in affected
    ]
    return OpenTaxLotsPlan(
        account_id=account_id,
        as_of_date=as_of_date,
        replace_account=replace_account,
        parsed=parsed,
        resolved=tuple(resolved),
        unresolved=tuple(unresolved),
        positions=tuple(
            _compare_positions(
                session, account_id, resolved, held, has_snapshot=holdings_as_of is not None
            )
        ),
        holdings_as_of=holdings_as_of,
        lots_to_remove=len(replaced),
        replaces_newer_positions=len({sid for sid, stored in replaced if stored > as_of_date}),
        plan_digest=_plan_digest(account_id, as_of_date, replace_account, parsed, resolved),
    )


def plan_payload(plan: OpenTaxLotsPlan) -> dict[str, object]:
    """The full plan with holdings values. For an owner-only file, never stdout."""
    security_by_row = {lot.row_number: security_id for security_id, lot in plan.resolved}
    return {
        "operation": OPERATION,
        "plan_digest": plan.plan_digest,
        "account_id": plan.account_id,
        "as_of_date": plan.as_of_date.isoformat(),
        "replace_account": plan.replace_account,
        "broker_format": plan.parsed.broker_format,
        "source_sha256": plan.parsed.source_sha256,
        "skipped_rows": dict(plan.parsed.skipped_rows),
        "ignored_columns": list(plan.parsed.ignored_columns),
        "holdings_as_of": plan.holdings_as_of.isoformat() if plan.holdings_as_of else None,
        "lots_to_remove": plan.lots_to_remove,
        "replaces_newer_positions": plan.replaces_newer_positions,
        "unresolved_tickers": [
            {"ticker": item.ticker, "reason": item.reason, "lot_count": item.lot_count}
            for item in plan.unresolved
        ],
        "positions": [
            {
                "security_id": position.security_id,
                "ticker": position.ticker,
                "status": position.status,
                "lot_count": position.lot_count,
                "lot_quantity": decimal_text(position.lot_quantity),
                "held_quantity": optional_decimal_text(position.held_quantity),
                "quantity_delta": optional_decimal_text(position.quantity_delta),
                "adjusted_cost_basis": decimal_text(position.adjusted_cost_basis),
                "current_cost_basis": optional_decimal_text(position.current_cost_basis),
                "current_cost_basis_source": position.current_cost_basis_source,
                "cost_basis_delta": optional_decimal_text(position.cost_basis_delta),
            }
            for position in plan.positions
        ],
        "lots": [
            {
                "row_number": lot.row_number,
                **_lot_payload(security_by_row.get(lot.row_number), lot),
            }
            for lot in plan.parsed.lots
        ],
    }


# --- commit ------------------------------------------------------------------


def _replay(
    session: Session, idempotency_key: str, expected_plan_digest: str
) -> OpenTaxLotsImportResult | None:
    run = session.scalars(
        select(OperationRun).where(OperationRun.idempotency_key == idempotency_key)
    ).one_or_none()
    if run is None:
        return None
    if run.operation != OPERATION or run.plan_digest != expected_plan_digest:
        raise OpenTaxLotsImportError("idempotency_key_reused")
    return OpenTaxLotsImportResult(run.run_id, True, json.loads(run.receipt_json or "{}"))


def _database_file(session: Session) -> Path | None:
    """The SQLite file behind the session, or None for an in-memory database."""
    rows = session.execute(text("PRAGMA database_list")).all()
    main_file = next((str(row[2] or "") for row in rows if row[1] == "main"), "")
    return Path(main_file) if main_file else None


def commit_open_tax_lots_import(
    session: Session,
    account_id: int,
    csv_path: Path,
    as_of_date: date,
    broker_format: str | None = None,
    replace_account: bool = False,
    *,
    expected_plan_digest: str,
    idempotency_key: str,
    backup_dir: Path | None = None,
) -> OpenTaxLotsImportResult:
    """Replace the affected positions' lots with a previewed file's lots.

    A repeated key returns the first run's receipt. The rows of a position not
    in the file stay, unless `replace_account` clears the whole account.
    """
    key = idempotency_key.strip()
    if not key or len(key) > _MAX_KEY_LENGTH:
        raise OpenTaxLotsImportError("invalid_idempotency_key")
    session.rollback()
    try:
        # Taken before planning, so nothing changes between the check and the write.
        session.execute(text("BEGIN IMMEDIATE"))
        replayed = _replay(session, key, expected_plan_digest)
        if replayed is not None:
            session.rollback()
            return replayed
        plan = preview_open_tax_lots_import(
            session, account_id, csv_path, as_of_date, broker_format, replace_account
        )
        if plan.plan_digest != expected_plan_digest:
            raise OpenTaxLotsImportError("plan_digest_mismatch")
        if plan.unresolved:
            raise OpenTaxLotsImportError("unresolved_tickers")
        database = _database_file(session)
        backup: dict[str, object] | None = None
        if database is not None:
            ref = take_verified_backup(
                database, backup_dir or database.parent / "backups", label="pre-open-tax-lots"
            )
            backup = {"file_name": ref.file_name, "sha256": ref.sha256, "integrity": ref.integrity}
        receipt: dict[str, Any] = {
            "account_id": account_id,
            "as_of_date": as_of_date.isoformat(),
            "broker_format": plan.parsed.broker_format,
            "replace_account": replace_account,
            "source_sha256": plan.parsed.source_sha256,
            "lots_written": len(plan.resolved),
            "lots_removed": plan.lots_to_remove,
            "positions": len(plan.positions),
            "positions_not_matching_holdings": plan.mismatched_positions,
            "backup": backup,
        }
        run_id = record_operation_run(
            session, OPERATION, plan.plan_digest, receipt, idempotency_key=key
        )
        stale = delete(OpenTaxLot).where(OpenTaxLot.account_id == account_id)
        if not replace_account:
            affected = {security_id for security_id, _lot in plan.resolved}
            stale = stale.where(OpenTaxLot.security_id.in_(affected))
        session.execute(stale)
        now = datetime.now(UTC)
        session.add_all(
            OpenTaxLot(
                account_id=account_id,
                security_id=security_id,
                quantity=lot.quantity,
                acquisition_date=lot.acquisition_date,
                cost_basis=lot.cost_basis,
                adjusted_cost_basis=lot.adjusted_cost_basis,
                covered=lot.covered,
                wash_sale_disallowed=lot.wash_sale_disallowed,
                term=lot.term,
                broker_format=plan.parsed.broker_format,
                as_of_date=as_of_date,
                import_batch_id=run_id,
                notes=lot.notes,
                created_at=now,
                updated_at=now,
            )
            for security_id, lot in plan.resolved
        )
        session.commit()
    except MigrationRefusedError as exc:
        session.rollback()
        raise OpenTaxLotsImportError(exc.code) from exc
    except BaseException:
        session.rollback()
        raise
    return OpenTaxLotsImportResult(run_id, False, receipt)

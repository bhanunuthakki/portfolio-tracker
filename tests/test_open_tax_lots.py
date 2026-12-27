"""Open tax-lot import: file reading, governed preview and commit, CLI, endpoint."""

from __future__ import annotations

import json
from collections.abc import Generator
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace

import pytest
from alembic import command
from alembic.config import Config
from sqlalchemy import create_engine, select
from sqlalchemy.orm import Session, sessionmaker
from tests.factories import holding

from portfolio_tracker.config import get_settings
from portfolio_tracker.jobs import import_open_tax_lots as cli
from portfolio_tracker.models import (
    Account,
    CostBasisOverride,
    Item,
    OpenTaxLot,
    OperationRun,
    Security,
    TickerOverride,
)
from portfolio_tracker.services.open_tax_lots import (
    OpenTaxLotsImportError,
    ParsedFile,
    commit_open_tax_lots_import,
    parse_open_tax_lots_csv,
    plan_payload,
    preview_open_tax_lots_import,
    ticker_key,
)

_AS_OF = date(2025, 6, 2)
_CANONICAL_HEADER = (
    "ticker,quantity,acquisition_date,cost_basis,adjusted_cost_basis,covered,"
    "wash_sale_disallowed,term,notes"
)


def _file(tmp_path: Path, *lines: str, name: str = "lots.csv") -> Path:
    path = tmp_path / name
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return path


def _parse(tmp_path: Path, *lines: str, broker_format: str | None = None) -> ParsedFile:
    return parse_open_tax_lots_csv(
        _file(tmp_path, *lines), as_of_date=_AS_OF, broker_format=broker_format
    )


def _refusal(tmp_path: Path, *lines: str, broker_format: str | None = None):
    with pytest.raises(OpenTaxLotsImportError) as refused:
        _parse(tmp_path, *lines, broker_format=broker_format)
    return refused.value


# --- reading files -----------------------------------------------------------


def test_canonical_file(tmp_path: Path) -> None:
    parsed = _parse(
        tmp_path,
        _CANONICAL_HEADER,
        'AAAA,"1,000.5",2024-01-02,"$1,000.25",$1010.25,Covered,10,Long,first',
        "BBBB,2,01/31/2025,50,,no,(5.00),short-term,",
        "BBBB,3,N/A,--,60,Unknown,,,",
    )

    assert parsed.broker_format == "canonical"
    first, second, third = parsed.lots
    assert (first.quantity, first.cost_basis, first.adjusted_cost_basis) == (
        Decimal("1000.5"),
        Decimal("1000.25"),
        Decimal("1010.25"),
    )
    assert (first.acquisition_date, first.covered, first.term, first.notes) == (
        date(2024, 1, 2),
        True,
        "long",
        "first",
    )
    # A blank adjusted basis is the cost plus the disallowed wash sale.
    assert (second.adjusted_cost_basis, second.wash_sale_disallowed) == (55, 5)
    assert (second.covered, second.term) == (False, "short")
    assert (third.acquisition_date, third.cost_basis, third.covered, third.term) == (None,) * 4


@pytest.mark.parametrize(
    ("broker", "lines", "skipped"),
    [
        (
            "schwab",
            [
                '"Lot details for account ...000 as of 06/02/2025"',
                "",
                '"Symbol","Open Date","Quantity","Price","Cost/Share","Market Value",'
                '"Cost Basis","Gain/Loss $","Gain/Loss %","Holding Period"',
                '"AAAA","01/02/2024","10","$20.00","$15.00","$200.00","$150.00","$50.00",'
                '"33.3%","Long Term"',
                '"AAAA","03/04/2025","5","$20.00","$18.00","$100.00","$90.00","$10.00",'
                '"11.1%","Short Term"',
                '"Account Total","","","","","$300.00","$240.00","$60.00","25%",""',
            ],
            {"total": 1},
        ),
        (
            "fidelity",
            [
                "Account Number,Account Name,Symbol,Description,Quantity,Last Price,"
                "Current Value,Cost Basis Total,Average Cost Basis,Date Acquired,Term",
                "X00,Brokerage,SPAXX**,CORE CASH,,,$500.00,,,,",
                "X00,Brokerage,AAAA,EXAMPLE,10,$20.00,$200.00,$150.00,$15.00,01/02/2024,Long",
                "X00,Brokerage,AAAA,EXAMPLE,5,$20.00,$100.00,$90.00,$18.00,03/04/2025,Short",
                "",
                '"Date downloaded 06/02/2025 5:00 PM ET"',
            ],
            {"cash": 1, "blank": 1, "footer": 1},
        ),
        (
            "robinhood",
            [
                "Instrument,Quantity,Date Acquired,Cost Basis,Market Value,Unrealized Gain,Term",
                "AAAA,10,2024-01-02,$150.00,$200.00,$50.00,Long",
                "AAAA,5,2025-03-04,$90.00,$100.00,$10.00,Short",
                "Total,,,$240.00,$300.00,$60.00,",
            ],
            {"total": 1},
        ),
        (
            "sofi",
            [
                "Symbol,Qty,Acquired Date,Total Cost,Adjusted Cost,Covered/Noncovered,Term",
                "AAAA,10,01/02/2024,$140.00,$150.00,Covered,Long",
                "AAAA,5,03/04/2025,$90.00,$90.00,Noncovered,Short",
                "Grand Total,15,,$230.00,$240.00,,",
            ],
            {"total": 1},
        ),
    ],
)
def test_broker_exports(
    tmp_path: Path, broker: str, lines: list[str], skipped: dict[str, int]
) -> None:
    parsed = _parse(tmp_path, *lines)

    assert parsed.broker_format == broker
    assert parsed.skipped_rows == skipped
    assert [
        (lot.ticker, lot.quantity, lot.adjusted_cost_basis, lot.acquisition_date, lot.term)
        for lot in parsed.lots
    ] == [
        ("AAAA", 10, 150, date(2024, 1, 2), "long"),
        ("AAAA", 5, 90, date(2025, 3, 4), "short"),
    ]
    assert parsed.lots == _parse(tmp_path, *lines, broker_format=broker).lots


def test_a_position_summary_row_is_not_counted_as_a_lot(tmp_path: Path) -> None:
    parsed = _parse(
        tmp_path,
        "Instrument,Quantity,Date Acquired,Cost Basis",
        "AAAA,15,,$240.00",
        "AAAA,10,2024-01-02,$150.00",
        "AAAA,5,2025-03-04,$90.00",
        "BBBB,3,Various,$30.00",
    )

    assert parsed.skipped_rows == {"position_summary": 1}
    assert [(lot.ticker, lot.quantity) for lot in parsed.lots] == [
        ("AAAA", 10),
        ("AAAA", 5),
        ("BBBB", 3),
    ]


def test_short_lots_store_a_negative_basis(tmp_path: Path) -> None:
    parsed = _parse(
        tmp_path, "ticker,quantity,cost_basis,adjusted_cost_basis", "AAAA,-10,,50", "BBBB,(5),,(20)"
    )

    assert [(lot.quantity, lot.adjusted_cost_basis) for lot in parsed.lots] == [
        (-10, -50),
        (-5, -20),
    ]


@pytest.mark.parametrize(
    ("row", "problem"),
    [
        (",1,2024-01-02,10,10,,,,", "ticker is blank"),
        ("AAAA,ten,2024-01-02,10,10,,,,", "quantity is not a valid number"),
        ('AAAA,"1,00",2024-01-02,10,10,,,,', "quantity is not a valid number"),
        ("AAAA,,2024-01-02,10,10,,,,", "quantity is blank or zero"),
        ("AAAA,0,2024-01-02,10,10,,,,", "quantity is blank or zero"),
        ("AAAA,1,2024-13-02,10,10,,,,", "acquisition_date is not MM/DD/YYYY or YYYY-MM-DD"),
        ("AAAA,1,2025-06-03,10,10,,,,", "acquisition_date is after the as-of date"),
        ("AAAA,1,2024-01-02,,--,,,,", "cost basis is blank"),
        ("AAAA,1,2024-01-02,10,(10),,,,", "cost basis is negative on a long lot"),
        ("AAAA,1,2024-01-02,10,10,maybe,,,", "covered is not covered or noncovered"),
        ("AAAA,1,2024-01-02,10,10,,,weekly,", "term is not short or long"),
        ("AAAA,1,2024-01-02,10", "cell count differs from the header"),
        ("AAAA", "cell count differs from the header"),
    ],
)
def test_a_malformed_row_refuses_the_file(tmp_path: Path, row: str, problem: str) -> None:
    refusal = _refusal(tmp_path, _CANONICAL_HEADER, "AAAA,1,2024-01-02,10,10,,,,", row)

    assert refusal.code == "malformed_rows"
    assert refusal.problems == (f"row 3: {problem}",)


def test_a_broker_wash_sale_needs_an_adjusted_column(tmp_path: Path) -> None:
    refusal = _refusal(
        tmp_path,
        "Instrument,Quantity,Date Acquired,Cost Basis,Wash Sale",
        "AAAA,1,2024-01-02,10,2",
    )

    assert refusal.problems == ("row 2: a wash sale is stated without an adjusted cost basis",)


@pytest.mark.parametrize(
    ("lines", "broker_format", "code"),
    [
        (["Date,Amount", "2025-01-01,5"], None, "header_not_found"),
        (["Symbol,Quantity,Cost/Share", "AAAA,1,5"], None, "header_not_found"),
        (["Symbol,Quantity,Cost Basis,Account", "AAAA,1,5,X"], None, "format_not_detected"),
        (["Symbol,Quantity,Cost Basis,Total Cost", "AAAA,1,5,5"], None, "duplicate_columns"),
        (["Instrument,Quantity,Cost Basis", "AAAA,1,5"], "canonical", "not_canonical"),
        (["Instrument,Quantity,Cost Basis", "AAAA,1,5"], "etrade", "unknown_format"),
        (["Instrument,Quantity,Cost Basis", "Total,,5"], None, "no_lots_in_file"),
        (
            ["Instrument,Quantity,Cost Basis,Account", "AAAA,1,5,X", "AAAA,1,5,Y"],
            None,
            "several_accounts_in_file",
        ),
        (["ticker,quantity,cost_basis", 'AAAA,1,"5'], None, "csv_malformed"),
    ],
)
def test_a_file_that_cannot_be_read_is_refused(
    tmp_path: Path, lines: list[str], broker_format: str | None, code: str
) -> None:
    assert _refusal(tmp_path, *lines, broker_format=broker_format).code == code


def test_unreadable_bytes_are_refused(tmp_path: Path) -> None:
    with pytest.raises(OpenTaxLotsImportError, match="csv_unreadable"):
        parse_open_tax_lots_csv(tmp_path / "missing.csv", as_of_date=_AS_OF)
    (tmp_path / "bad.csv").write_bytes(b"ticker,quantity\xff")
    with pytest.raises(OpenTaxLotsImportError, match="csv_not_utf8"):
        parse_open_tax_lots_csv(tmp_path / "bad.csv", as_of_date=_AS_OF)


def test_ticker_spelling_does_not_matter() -> None:
    assert {ticker_key(t) for t in ("BRK.B", "brk/b", "BRK B", "BRK-B")} == {"BRK.B"}


# --- preview and commit ------------------------------------------------------


@pytest.fixture
def db(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Generator[SimpleNamespace]:
    """A migrated database file, because commit locks and backs up a real file."""
    path = tmp_path / "db" / "portfolio.db"
    path.parent.mkdir()
    monkeypatch.setenv("DATABASE_URL", f"sqlite:///{path.as_posix()}")
    get_settings.cache_clear()
    command.upgrade(Config(str(Path(__file__).parents[1] / "alembic.ini")), "head")
    get_settings.cache_clear()
    engine = create_engine(f"sqlite:///{path.as_posix()}")
    with Session(engine, expire_on_commit=False) as session:
        item = Item(
            source="plaid", plaid_item_id="i", institution_name="Example", is_data_active=True
        )
        session.add(item)
        session.flush()
        account = Account(
            item_id=item.item_id,
            plaid_account_id="a",
            name="Taxable",
            type="investment",
            subtype="brokerage",
        )
        securities = {
            ticker: Security(
                plaid_security_id=ticker, ticker=ticker, type="cs", is_cash_equivalent=False
            )
            for ticker in ("AAAA", "BRK.B", "OLD")
        }
        session.add_all([account, *securities.values()])
        session.flush()
        session.add_all(
            [
                holding(
                    account,
                    securities["AAAA"],
                    _AS_OF,
                    15,
                    institution_value=3000,
                    cost_basis=1000,
                ),
                holding(
                    account,
                    securities["BRK.B"],
                    _AS_OF,
                    4,
                    institution_value=2000,
                    cost_basis=None,
                ),
            ]
        )
        session.commit()
        yield SimpleNamespace(
            path=path,
            engine=engine,
            session=session,
            account=account,
            securities=securities,
            backups=path.parent / "backups",
        )
    engine.dispose()


_LINES = (
    _CANONICAL_HEADER,
    "AAAA,10,2024-01-02,140,150,Covered,,Long,",
    "AAAA,5,2025-03-04,90,90,Covered,,Short,",
    "BRK/B,3,2023-05-06,1200,1200,Noncovered,,Long,",
)


def _preview(db: SimpleNamespace, csv_path: Path, **options):
    return preview_open_tax_lots_import(
        db.session, db.account.account_id, csv_path, _AS_OF, **options
    )


def _commit(db: SimpleNamespace, csv_path: Path, digest: str, key: str, **options):
    return commit_open_tax_lots_import(
        db.session,
        db.account.account_id,
        csv_path,
        _AS_OF,
        expected_plan_digest=digest,
        idempotency_key=key,
        **options,
    )


def _stored(db: SimpleNamespace) -> list[tuple[int, Decimal]]:
    return [
        (security_id, quantity)
        for security_id, quantity in db.session.execute(
            select(OpenTaxLot.security_id, OpenTaxLot.quantity).order_by(OpenTaxLot.lot_id)
        )
    ]


def test_preview_compares_with_holdings_and_writes_nothing(db, tmp_path: Path) -> None:
    db.session.add(
        CostBasisOverride(
            account_id=db.account.account_id,
            security_id=db.securities["AAAA"].security_id,
            total_cost_basis=Decimal(200),
            source="manual",
        )
    )
    db.session.commit()
    before = db.path.read_bytes()

    plan = _preview(db, _file(tmp_path, *_LINES))

    assert db.path.read_bytes() == before
    assert not db.backups.exists()
    aaaa, brk = plan.positions
    assert (aaaa.status, aaaa.quantity_delta, aaaa.adjusted_cost_basis) == ("matched", 0, 240)
    # Compared with the override in use, not the broker's 1000.
    assert (aaaa.current_cost_basis_source, aaaa.cost_basis_delta) == ("manual", 40)
    assert (brk.status, brk.quantity_delta) == ("quantity_mismatch", -1)
    assert (brk.current_cost_basis, brk.cost_basis_delta) == (None, None)
    assert plan.mismatched_positions == 1
    assert json.loads(json.dumps(plan_payload(plan)))["plan_digest"] == plan.plan_digest


def test_digest_binds_the_lots_and_target_but_not_row_order(db, tmp_path: Path) -> None:
    header, *rows = _LINES
    digest = _preview(db, _file(tmp_path, *_LINES)).plan_digest

    reordered = _file(tmp_path, header, *reversed(rows), name="reordered.csv")
    assert _preview(db, reordered).plan_digest == digest
    changed = _file(tmp_path, header, rows[0].replace("150", "151"), *rows[1:], name="changed.csv")
    assert _preview(db, changed).plan_digest != digest
    assert _preview(db, reordered, replace_account=True).plan_digest != digest
    earlier = preview_open_tax_lots_import(
        db.session, db.account.account_id, reordered, _AS_OF - timedelta(days=1)
    )
    assert earlier.plan_digest != digest


def test_commit_backs_up_writes_the_lots_and_replays_by_key(db, tmp_path: Path) -> None:
    csv_path = _file(tmp_path, *_LINES)
    digest = _preview(db, csv_path).plan_digest

    first = _commit(db, csv_path, digest, "k-1")
    again = _commit(db, csv_path, digest, "k-1")

    aaaa, brk = db.securities["AAAA"].security_id, db.securities["BRK.B"].security_id
    assert _stored(db) == [(aaaa, 10), (aaaa, 5), (brk, 3)]
    lots = db.session.scalars(select(OpenTaxLot)).all()
    assert {lot.import_batch_id for lot in lots} == {first.run_id}
    assert (first.replayed, again.replayed, again.run_id) == (False, True, first.run_id)
    assert again.receipt == first.receipt
    assert first.receipt["lots_written"] == 3
    assert first.receipt["positions_not_matching_holdings"] == 1
    assert first.receipt["backup"]["integrity"] == "ok"
    [backup] = db.backups.iterdir()
    assert backup.name == first.receipt["backup"]["file_name"]
    run = db.session.scalars(select(OperationRun)).one()
    assert (run.operation, run.idempotency_key) == ("import_open_tax_lots", "k-1")
    # Value-free: no ticker and no amount from the file.
    assert "AAAA" not in run.receipt_json and "1200" not in run.receipt_json


def test_commit_refusals_change_nothing(db, tmp_path: Path) -> None:
    csv_path = _file(tmp_path, *_LINES)
    digest = _preview(db, csv_path).plan_digest
    _commit(db, csv_path, digest, "k-1")
    stored = _stored(db)
    other = _file(tmp_path, *_LINES[:2], name="other.csv")
    other_digest = _preview(db, other).plan_digest

    for options, code in (
        ((other, digest, "k-2"), "plan_digest_mismatch"),
        ((other, other_digest, "k-1"), "idempotency_key_reused"),
        ((other, other_digest, "  "), "invalid_idempotency_key"),
    ):
        with pytest.raises(OpenTaxLotsImportError) as refused:
            _commit(db, *options)
        assert refused.value.code == code

    assert _stored(db) == stored
    assert len(list(db.backups.iterdir())) == 1


def test_an_unknown_ticker_blocks_the_commit(db, tmp_path: Path) -> None:
    csv_path = _file(tmp_path, *_LINES, "ZZZZ,1,2024-01-02,10,10,,,,")
    plan = _preview(db, csv_path)

    assert [(u.ticker, u.reason) for u in plan.unresolved] == [("ZZZZ", "not_found")]
    with pytest.raises(OpenTaxLotsImportError, match="unresolved_tickers"):
        _commit(db, csv_path, plan.plan_digest, "k-1")
    assert _stored(db) == []

    db.session.add(
        TickerOverride(
            security_id=db.securities["OLD"].security_id,
            ticker="ZZZZ",
            updated_at=datetime.now(UTC),
        )
    )
    db.session.commit()
    assert _preview(db, csv_path).unresolved == ()


def test_a_ticker_on_two_securities_means_the_held_one(db, tmp_path: Path) -> None:
    for number in (1, 2):
        db.session.add(
            Security(
                plaid_security_id=f"dup-{number}",
                ticker="DUPE",
                type="cs",
                is_cash_equivalent=False,
            )
        )
    db.session.add(
        Security(plaid_security_id="twin", ticker="AAAA", type="cs", is_cash_equivalent=False)
    )
    db.session.commit()

    plan = _preview(db, _file(tmp_path, *_LINES, "DUPE,1,2024-01-02,10,10,,,,"))

    assert [(u.ticker, u.reason) for u in plan.unresolved] == [("DUPE", "ambiguous")]
    assert db.securities["AAAA"].security_id in {sid for sid, _lot in plan.resolved}


def test_import_replaces_only_the_positions_in_the_file_unless_told(db, tmp_path: Path) -> None:
    everything = _file(tmp_path, *_LINES)
    _commit(db, everything, _preview(db, everything).plan_digest, "k-1")
    aaaa, brk = db.securities["AAAA"].security_id, db.securities["BRK.B"].security_id
    one = _file(tmp_path, _CANONICAL_HEADER, "AAAA,15,,240,240,,,,", name="one.csv")

    plan = _preview(db, one)
    assert plan.lots_to_remove == 2
    _commit(db, one, plan.plan_digest, "k-2")
    assert _stored(db) == [(brk, 3), (aaaa, 15)]

    plan = _preview(db, one, replace_account=True)
    assert plan.lots_to_remove == 2
    _commit(db, one, plan.plan_digest, "k-3", replace_account=True)
    assert _stored(db) == [(aaaa, 15)]


def test_preview_says_when_an_older_file_replaces_newer_lots(db, tmp_path: Path) -> None:
    csv_path = _file(tmp_path, *_LINES)
    _commit(db, csv_path, _preview(db, csv_path).plan_digest, "k-1")

    older = preview_open_tax_lots_import(
        db.session, db.account.account_id, csv_path, _AS_OF - timedelta(days=1)
    )

    assert older.replaces_newer_positions == 2


def test_target_account_and_date_are_checked(db, tmp_path: Path) -> None:
    csv_path = _file(tmp_path, *_LINES)
    with pytest.raises(OpenTaxLotsImportError, match="account_not_active"):
        preview_open_tax_lots_import(db.session, 999, csv_path, _AS_OF)
    with pytest.raises(OpenTaxLotsImportError, match="as_of_date_in_future"):
        preview_open_tax_lots_import(
            db.session, db.account.account_id, csv_path, date.today() + timedelta(days=2)
        )


def test_cli_preview_then_commit(db, tmp_path: Path, monkeypatch, capsys) -> None:
    monkeypatch.setattr(cli, "SessionLocal", sessionmaker(bind=db.engine))
    csv_path = _file(tmp_path, *_LINES)
    preview_path = tmp_path / "lots.preview.json"
    shared = [
        "--account-id",
        str(db.account.account_id),
        "--csv",
        str(csv_path),
        "--as-of",
        _AS_OF.isoformat(),
    ]

    assert cli.main(["preview", *shared, "--preview", str(preview_path)]) == 0
    out = capsys.readouterr().out
    assert "lots=3 positions=2 not_matching_holdings=1" in out
    assert "AAAA" not in out and "1200" not in out
    plan = json.loads(preview_path.read_text(encoding="utf-8"))
    assert f"plan_digest={plan['plan_digest']}" in out
    assert preview_path.stat().st_mode & 0o077 == 0

    commit = ["commit", *shared, "--idempotency-key", "cli-1", "--expected-plan-digest"]
    assert cli.main([*commit, "0" * 64]) == 1
    assert "REFUSED: plan_digest_mismatch" in capsys.readouterr().out
    assert cli.main([*commit, plan["plan_digest"]]) == 0
    assert "Imported lots=3 removed=0" in capsys.readouterr().out
    assert cli.main([*commit, plan["plan_digest"]]) == 0
    assert "Already imported" in capsys.readouterr().out

    assert cli.main(["preview", *shared, "--preview", str(csv_path)]) == 1
    assert "REFUSED: preview_would_overwrite_csv" in capsys.readouterr().out
    assert csv_path.read_text(encoding="utf-8").startswith("ticker,")

    csv_path.write_text(
        "\n".join([*_LINES, "ZZZZ,1,2024-01-02,10,10,,,,"]) + "\n", encoding="utf-8"
    )
    assert cli.main(["preview", *shared, "--preview", str(preview_path)]) == 1
    out = capsys.readouterr().out
    assert "COMMIT BLOCKED: 1 tickers unresolved" in out and "ZZZZ" not in out


# --- endpoint ----------------------------------------------------------------


def test_endpoint_reports_lots_and_their_reconciliation(client, session) -> None:
    item = Item(source="plaid", plaid_item_id="i", institution_name="Example", is_data_active=True)
    session.add(item)
    session.flush()
    first, second = (
        Account(
            item_id=item.item_id,
            plaid_account_id=name,
            name=name,
            type="investment",
            subtype="brokerage",
        )
        for name in ("One", "Two")
    )
    aaaa, bbbb, cccc = (
        Security(plaid_security_id=t, ticker=t, type="cs", is_cash_equivalent=False)
        for t in ("AAAA", "BBBB", "CCCC")
    )
    session.add_all([first, second, aaaa, bbbb, cccc])
    session.flush()
    session.add_all(
        [
            holding(first, aaaa, _AS_OF, 10, institution_value=2000),
            holding(first, bbbb, _AS_OF, 10, institution_value=2000),
            holding(second, aaaa, _AS_OF, 4, institution_value=800),
        ]
    )
    session.add_all(
        OpenTaxLot(
            account_id=first.account_id,
            security_id=security.security_id,
            quantity=Decimal(quantity),
            adjusted_cost_basis=Decimal(100),
            as_of_date=_AS_OF,
            import_batch_id="batch",
        )
        for security, quantity in ((aaaa, 6), (aaaa, 4), (bbbb, 7), (cccc, 1))
    )
    session.commit()

    body = client.get("/api/v1/open-tax-lots").json()

    assert body["meta"]["schema_version"] == "1.5.0"
    assert {
        p["ticker"]: (
            p["status"],
            p["lot_count"],
            p["quantity_delta"] and float(p["quantity_delta"]),
        )
        for p in body["positions"]
    } == {
        "AAAA": ("matched", 2, 0.0),
        "BBBB": ("quantity_mismatch", 1, -3.0),
        "CCCC": ("not_held", 1, None),
    }
    assert body["coverage"] == {
        "positions_held": 3,
        "positions_held_with_lots": 2,
        "positions_matched": 1,
        "positions_quantity_mismatch": 1,
        "positions_not_held": 1,
    }
    assert len(body["lots"]) == 4

    by_ticker = client.get("/api/v1/open-tax-lots", params={"ticker": "aaaa"}).json()
    assert {lot["ticker"] for lot in by_ticker["lots"]} == {"AAAA"}
    assert by_ticker["coverage"]["positions_held"] == 2
    by_account = client.get(
        "/api/v1/open-tax-lots", params={"account_id": second.account_id}
    ).json()
    assert by_account["lots"] == []
    assert by_account["coverage"]["positions_held"] == 1

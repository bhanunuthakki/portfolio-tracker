"""One failed Plaid connection must not stop the others or understate a total."""

from __future__ import annotations

import os
import subprocess
import sys
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal

import pytest
from factories import benchmark_rows, morning_capture, yfinance_split_adjusted_price
from sqlalchemy import create_engine, select, update
from sqlalchemy.orm import sessionmaker

from portfolio_tracker import plaid_client
from portfolio_tracker.jobs import daily_values, snapshot
from portfolio_tracker.models import (
    Account,
    Base,
    HoldingSnapshot,
    Item,
    PortfolioValueDaily,
    Security,
)
from portfolio_tracker.plaid_client import (
    HoldingsResponse,
    PlaidAccount,
    PlaidHolding,
    PlaidSecurity,
)
from portfolio_tracker.services.active_items import unrefreshed_account_ids
from portfolio_tracker.services.performance import compute_performance_series
from portfolio_tracker.services.position_alpha import compute_position_alpha
from portfolio_tracker.services.positioning import compute_positioning
from portfolio_tracker.services.v1_snapshot import build_portfolio_snapshot, build_positions

# Snapshot labels. A 05:00 Pacific capture on a label holds the previous
# market day, which is what calculations and the value cache use.
TODAY = date.today()
YESTERDAY = TODAY - timedelta(days=1)
TODAY_CLOSE = TODAY - timedelta(days=1)
YESTERDAY_CLOSE = YESTERDAY - timedelta(days=1)
LOGIN_REQUIRED = RuntimeError("ITEM_LOGIN_REQUIRED")


def _response(name: str, value: int = 100, *, holds: bool = True) -> HoldingsResponse:
    return HoldingsResponse(
        accounts=[
            PlaidAccount(
                plaid_account_id=name,
                name=name,
                type="investment",
                provider_balance_currency="USD",
                provider_total_value=Decimal(value if holds else 0),
            )
        ],
        securities=[PlaidSecurity(plaid_security_id=f"s-{name}", ticker=f"T{name}", type="cs")],
        holdings=[
            PlaidHolding(
                plaid_account_id=name,
                plaid_security_id=f"s-{name}",
                quantity=Decimal(1),
                institution_price=Decimal(value),
                institution_value=Decimal(value),
            )
        ]
        if holds
        else [],
        item_id=name,
        institution_id=name,
    )


class Book:
    """Three linked Items, each with one account, on a temporary database."""

    def __init__(self, monkeypatch, tmp_path) -> None:
        engine = create_engine(f"sqlite:///{tmp_path / 'tracker.db'}")
        Base.metadata.create_all(engine)
        self.factory = sessionmaker(bind=engine, autoflush=False, expire_on_commit=False)
        self.outcomes: dict[str, HoldingsResponse | Exception] = {
            name: _response(name) for name in "abc"
        }
        self.day = TODAY
        book = self

        class Clock(date):
            @classmethod
            def today(cls) -> date:
                return book.day

        class CaptureClock(datetime):
            @classmethod
            def now(cls, tz=None) -> datetime:  # pyright: ignore[reportIncompatibleMethodOverride]
                return morning_capture(book.day - timedelta(days=1))

        def provider(token: str) -> HoldingsResponse:
            outcome = book.outcomes[token]
            if isinstance(outcome, Exception):
                raise outcome
            return outcome

        monkeypatch.setattr(snapshot, "SessionLocal", self.factory)
        monkeypatch.setattr(daily_values, "SessionLocal", self.factory)
        monkeypatch.setattr(snapshot, "date", Clock)
        monkeypatch.setattr(snapshot, "datetime", CaptureClock)
        monkeypatch.setattr(
            daily_values, "current_market_day", lambda: book.day - timedelta(days=1)
        )
        monkeypatch.setattr(snapshot, "decrypt_token", lambda value: value)
        monkeypatch.setattr(plaid_client, "get_holdings", provider)
        with self.factory() as session:
            session.add_all(
                Item(source="plaid", plaid_item_id=name, plaid_access_token_encrypted=name)
                for name in "abc"
            )
            session.commit()

    def complete_yesterday(self) -> None:
        self.day = YESTERDAY
        assert snapshot.run() == 3
        with self.factory() as session:
            session.execute(
                update(Item).values(last_refreshed_at=datetime.now(UTC) - timedelta(days=1))
            )
            session.commit()
        self.day = TODAY

    def fail(self, *names: str) -> snapshot.SnapshotIncompleteError:
        self.outcomes |= dict.fromkeys(names, LOGIN_REQUIRED)
        with pytest.raises(snapshot.SnapshotIncompleteError) as error:
            snapshot.run()
        return error.value

    def values(self, day: date) -> dict[str, Decimal | None]:
        with self.factory() as session:
            return {
                name: value
                for name, value in session.execute(
                    select(Account.name, HoldingSnapshot.institution_value)
                    .join(Account, Account.account_id == HoldingSnapshot.account_id)
                    .where(HoldingSnapshot.snapshot_date == day)
                )
            }

    def cached(self) -> dict[date, tuple[Decimal, str]]:
        with self.factory() as session:
            return {
                row.date: (row.total_value, row.source)
                for row in session.scalars(select(PortfolioValueDaily))
            }


@pytest.fixture
def book(monkeypatch, tmp_path) -> Book:
    return Book(monkeypatch, tmp_path)


_COMPLETE = (Decimal(300), "snapshot")


def test_run_without_failures_writes_every_item_and_the_total(book):
    assert snapshot.run() == 3
    assert book.values(TODAY) == dict.fromkeys("abc", Decimal(100))
    assert book.cached() == {TODAY_CLOSE: _COMPLETE}


@pytest.mark.parametrize(
    ("failed", "item_ids"), [("a", [1]), ("b", [2]), ("c", [3]), ("ac", [1, 3]), ("abc", [1, 2, 3])]
)
def test_failed_items_roll_back_alone_and_leave_no_total(book, failed, item_ids):
    book.complete_yesterday()

    error = book.fail(*failed)

    assert str(error) == "snapshot failed for item(s) " + ", ".join(map(str, item_ids))
    assert [failure.item_id for failure in error.failures] == item_ids
    assert all(failure.error is LOGIN_REQUIRED for failure in error.failures)
    assert error.rows_written == 3 - len(failed)
    assert set(book.values(TODAY)) == set("abc") - set(failed)
    # The later `daily_values cache` step and the SnapTrade sync make this same call.
    assert daily_values.run() == 0
    assert book.cached() == {YESTERDAY_CLOSE: _COMPLETE}


def test_failure_of_the_only_item(book):
    with book.factory() as session:
        for item in session.scalars(select(Item).where(Item.plaid_item_id != "a")):
            session.delete(item)
        session.commit()

    error = book.fail("a")

    assert str(error) == "snapshot failed for item(s) 1"
    assert error.rows_written == 0
    assert book.values(TODAY) == {}
    assert book.cached() == {}


def test_failure_after_the_item_started_to_write_rolls_it_back(book, monkeypatch):
    """The failed Item deletes its rows for the day before it fails."""
    snapshot.run()
    book.outcomes = {name: _response(name, 110) for name in "abc"}
    apply_signs = snapshot.apply_inferred_short_signs

    def fail_for_b(session, day, account_ids):
        names = set(
            session.scalars(select(Account.name).where(Account.account_id.in_(list(account_ids))))
        )
        if names == {"b"}:
            raise LOGIN_REQUIRED
        return apply_signs(session, day, account_ids)

    monkeypatch.setattr(snapshot, "apply_inferred_short_signs", fail_for_b)

    with pytest.raises(snapshot.SnapshotIncompleteError, match=r"item\(s\) 2$"):
        snapshot.run()

    assert book.values(TODAY) == {"a": Decimal(110), "b": Decimal(100), "c": Decimal(110)}
    # Every account still has a row from today, so the total omits nothing.
    assert book.cached() == {TODAY_CLOSE: (Decimal(320), "snapshot")}


def test_new_connection_without_any_snapshot_blocks_the_total(book):
    """The link step stored the account, then its first snapshot failed."""
    with book.factory() as session:
        item_id = session.scalar(select(Item.item_id).where(Item.plaid_item_id == "c"))
        assert item_id is not None
        session.add(Account(item_id=item_id, plaid_account_id="c", name="c", type="investment"))
        session.commit()

    book.fail("c")

    assert set(book.values(TODAY)) == {"a", "b"}
    assert book.cached() == {}


def test_failed_inactive_item_does_not_block_the_total(book):
    book.complete_yesterday()
    with book.factory() as session:
        session.execute(update(Item).where(Item.plaid_item_id == "c").values(is_data_active=False))
        session.commit()

    book.fail("c")

    assert book.cached()[TODAY_CLOSE] == (Decimal(200), "snapshot")
    with book.factory() as session:
        assert unrefreshed_account_ids(session, TODAY) == frozenset()


def _positioning_notes(session) -> list[str]:
    return compute_positioning(session, YESTERDAY, TODAY).notes


def _marked_incomplete(notes: list[str]) -> bool:
    return notes[0].startswith("INCOMPLETE: 1 account(s)") and "account ids 2)" in notes[0]


def test_readers_do_not_present_a_partial_day_as_the_whole_book(book):
    book.complete_yesterday()
    with book.factory() as session:
        days = [TODAY_CLOSE - timedelta(days=offset) for offset in range(2)]
        session.add_all(
            yfinance_split_adjusted_price(security, day, 100)
            for security in session.scalars(select(Security))
            for day in days
        )
        session.add_all(benchmark_rows(["SPY", "QQQ"], dict.fromkeys(days, 10)))
        session.commit()
    book.fail("b")

    with book.factory() as session:
        series = compute_performance_series(session, YESTERDAY_CLOSE, TODAY_CLOSE)
        assert series.calculation_status == "unavailable"
        assert "partial_snapshot_end_date" in series.calculation_reason_codes
        assert [(p.date, p.portfolio_value) for p in series.points] == [
            (YESTERDAY_CLOSE, Decimal(300))
        ]

        # Without the gate, the missing position reads as a 100 loss.
        alpha = compute_position_alpha(session, YESTERDAY_CLOSE, TODAY_CLOSE)
        assert alpha.calculation_status == "unavailable"
        assert alpha.calculation_reason_codes == ["partial_snapshot_end_date"]
        assert alpha.total_actual_pl is None
        assert (
            compute_position_alpha(
                session, YESTERDAY_CLOSE - timedelta(days=1), YESTERDAY_CLOSE
            ).calculation_reason_codes
            != alpha.calculation_reason_codes
        )

        assert _marked_incomplete(_positioning_notes(session))
        assert _marked_incomplete(build_positions(session).notes)
        bulk = build_portfolio_snapshot(session)
        assert bulk.meta.is_partial and bulk.equity_fraction.is_partial
        assert bulk.meta.account_coverage.lagging_account_ids == [2]

    book.outcomes["b"] = _response("b")
    assert snapshot.run() == 3
    with book.factory() as session:
        assert compute_position_alpha(session, YESTERDAY_CLOSE, TODAY_CLOSE).total_actual_pl == 0
        assert not _positioning_notes(session)[0].startswith("INCOMPLETE")
        assert not build_positions(session).notes[0].startswith("INCOMPLETE")
        assert not build_portfolio_snapshot(session).meta.is_partial


def test_emptied_account_is_not_a_missing_connection(book):
    book.complete_yesterday()
    book.outcomes["b"] = _response("b", holds=False)

    assert snapshot.run() == 2

    with book.factory() as session:
        assert unrefreshed_account_ids(session, TODAY) == frozenset()


def test_manual_run_exits_nonzero_and_names_the_item(tmp_path):
    """The token cannot be decrypted, so the job fails before any provider call."""
    url = f"sqlite:///{tmp_path / 'manual.db'}"
    engine = create_engine(url)
    Base.metadata.create_all(engine)
    with sessionmaker(bind=engine)() as session:
        session.add(Item(source="plaid", plaid_item_id="a", plaid_access_token_encrypted="bad"))
        session.commit()

    result = subprocess.run(
        [sys.executable, "-m", "portfolio_tracker.jobs.snapshot"],
        env={**os.environ, "DATABASE_URL": url},
        cwd=tmp_path,
        capture_output=True,
        text=True,
        check=False,
    )

    assert result.returncode == 1
    assert "snapshot failed for item(s) 1" in result.stderr
    assert "snapshot complete" not in result.stdout

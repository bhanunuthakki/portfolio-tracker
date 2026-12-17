"""Single-ledger account history, conservation bridge, and < 0.1% fault tolerance tests.

Every case is worked by hand on synthetic data. Covers all four AccountDay
methods (``snapshot``, ``carried``, ``rebuilt``, ``statement``), all broker
accounting shapes (SnapTrade cash, total-only accounts, internal transfers,
splits, options, ADR-netted DRIPs, inferred DRIPs), and all six fault classes
at both ``< 0.1%`` of assets (published with a note) and ``>= 0.1%`` (withheld
with ``error_budget_exceeded`` naming account, dates, and dollar amount).
"""

from __future__ import annotations

from datetime import UTC, date, datetime, timedelta
from decimal import Decimal

import pytest
from factories import (
    benchmark_rows,
    holding,
    label_carrying,
    morning_capture,
    transaction,
    yfinance_split_adjusted_price,
)

from portfolio_tracker.models import (
    Account,
    AccountValuationSourceKind,
    Item,
    Security,
    StockSplit,
)
from portfolio_tracker.services.account_ledger import (
    LEDGER_ERROR_BUDGET_EXCEEDED,
    assess_portfolio_window,
    build_account_ledger,
)
from portfolio_tracker.services.account_valuations import (
    NewAccountValuationObservation,
    record_account_valuation_observation,
)
from portfolio_tracker.services.performance import compute_performance_series

START = date(2025, 3, 3)  # Monday
END = date(2025, 4, 30)  # Wednesday


def _days(first: date, last: date) -> list[date]:
    return [first + timedelta(days=n) for n in range((last - first).days + 1)]


class Book:
    """Synthetic multi-account book with constant prices and daily snapshots."""

    def __init__(self, session, start: date = START, end: date = END) -> None:
        self.session = session
        self.start = start
        self.end = end
        self.price_days = _days(start - timedelta(days=60), end + timedelta(days=3))
        self.prices: dict[int, Decimal] = {}
        self._count = 0
        session.add_all(
            benchmark_rows(
                ("SPY", "QQQ"),
                {day: 100 for day in self.price_days if day.weekday() < 5},
            )
        )
        self.cash = self.security("USD", 1, cash=True)

    def _next(self) -> int:
        self._count += 1
        return self._count

    def account(self, name: str, *, source: str = "plaid", institution: str = "Broker") -> Account:
        n = self._next()
        item = (
            Item(
                source="snaptrade",
                snaptrade_authorization_id=f"auth-{n}",
                institution_name=institution,
                is_data_active=True,
            )
            if source == "snaptrade"
            else Item(
                source="plaid",
                plaid_item_id=f"item-{n}",
                institution_name=institution,
                is_data_active=True,
            )
        )
        account = Account(item=item, plaid_account_id=f"account-{n}", name=name, type="investment")
        self.session.add_all([item, account])
        self.session.flush()
        return account

    def security(
        self, ticker: str, price: int, *, cash: bool = False, kind: str = "equity"
    ) -> Security:
        security = Security(
            plaid_security_id=f"security-{ticker}-{self._next()}",
            ticker=ticker,
            type="cash" if cash else kind,
            is_cash_equivalent=cash,
        )
        self.session.add(security)
        self.session.flush()
        self.prices[security.security_id] = Decimal(price)
        if not cash:
            self.session.add_all(
                yfinance_split_adjusted_price(security, day, price)
                for day in self.price_days
                if day.weekday() < 5
            )
        return security

    def snap(self, account: Account, rows: dict[Security, Decimal | int], days: list[date]) -> None:
        for day in days:
            for security, qty in rows.items():
                self.session.add(
                    holding(
                        account,
                        security,
                        label_carrying(day),
                        qty,
                        institution_value=Decimal(qty) * self.prices[security.security_id],
                    )
                )

    def snaptrade_cash(
        self, account: Account, day: date, total: Decimal | int, cash: Decimal | int
    ) -> None:
        record_account_valuation_observation(
            self.session,
            NewAccountValuationObservation(
                account_id=account.account_id,
                as_of_date=label_carrying(day),
                as_of_at=None,
                total_value=Decimal(total),
                cash_value=Decimal(cash),
                currency="USD",
                source_kind=AccountValuationSourceKind.PROVIDER_API,
                source_provider="snaptrade",
                source_reference="account.balance.total",
                source_record_id=f"st-{account.account_id}-{day.isoformat()}",
                source_payload_sha256=None,
                fetched_at=morning_capture(day),
                is_complete=True,
                is_empty=False,
            ),
        )

    def statement(self, account: Account, day: date, total: Decimal | int) -> None:
        record_account_valuation_observation(
            self.session,
            NewAccountValuationObservation(
                account_id=account.account_id,
                as_of_date=day,
                as_of_at=datetime(day.year, day.month, day.day, 20, tzinfo=UTC),
                total_value=Decimal(total),
                cash_value=None,
                currency="USD",
                source_kind=AccountValuationSourceKind.BROKERAGE_STATEMENT,
                source_provider="statement",
                source_reference="statement.pdf",
                source_record_id=f"stmt-{account.account_id}-{day.isoformat()}",
                source_payload_sha256=None,
                fetched_at=datetime(day.year, day.month, day.day, 21, tzinfo=UTC),
                is_complete=True,
                is_empty=False,
            ),
        )

    def tx(self, account: Account, day: date, kind: str, **fields):
        tx_id = f"tx-{self._next()}"
        fields.setdefault("amount", 0)
        row = transaction(tx_id, account, day, kind, **fields)
        self.session.add(row)
        return row

    def result(self, start: date | None = None, end: date | None = None):
        self.session.commit()
        self.session.info.clear()
        return compute_performance_series(self.session, start or self.start, end or self.end)


def _ret(series) -> Decimal:
    assert series.equation_receipt is not None
    return series.equation_receipt.portfolio_return_pct


# --- Methods: snapshot, carried, rebuilt, statement -------------------------


def test_late_connected_account_rebuilt_from_own_transactions(session):
    """Account A has daily snapshots ($1,000); Account B connects Apr 1 after depositing $500 on Mar 10."""
    book = Book(session)
    big = book.security("BIG", 100)
    main = book.account("main")
    late = book.account("late")
    book.snap(main, {big: 10}, _days(START, END))
    book.snap(late, {big: 5, book.cash: 5}, _days(date(2025, 4, 1), END))
    book.tx(late, date(2025, 3, 10), "cash", subtype="deposit", amount=-500)
    book.tx(late, date(2025, 3, 10), "buy", security=big, quantity=5, amount=500)
    book.tx(late, date(2025, 3, 25), "cash", subtype="dividend", amount=5)
    session.commit()

    ledger = build_account_ledger(session, START, END)
    assert ledger.day(main.account_id, START).method == "snapshot"
    assert ledger.day(late.account_id, START).method == "rebuilt"
    assert ledger.day(late.account_id, START).value == Decimal(0)
    assert ledger.day(late.account_id, date(2025, 3, 17)).value == Decimal(500)

    res = book.result()
    assert res.calculation_status == "available"
    assert res.error_usd == Decimal(0)
    assert [r.method for r in res.rebuilt_accounts] == ["rebuilt"]
    assert res.net_external_cashflow_in == Decimal(500)
    # Opening $1,000 + $500 deposit on Mar 10 -> ending $1,505 (+$5 dividend gain).
    assert _ret(res) == pytest.approx(
        Decimal(5) / res.equation_receipt.modified_dietz_denominator * 100
    )


def test_snaptrade_settled_cash_carry_and_missing_interior_gap_day(session):
    """SnapTrade carries cash from settled anchors; interior missing days carry with zero error."""
    book = Book(session)
    big = book.security("BIG", 100)
    st = book.account("snap", source="snaptrade")
    missing_snap = date(2025, 4, 8)
    book.snap(st, {big: 10}, [d for d in _days(START, END) if d != missing_snap])
    for d in _days(date(2025, 4, 1), END):
        if d != date(2025, 4, 10):
            book.snaptrade_cash(st, d, 1110, 110)
    book.tx(st, date(2025, 3, 20), "cash", subtype="dividend", amount=10)
    session.commit()

    ledger = build_account_ledger(session, START, END)
    assert ledger.day(st.account_id, START).method == "carried"
    assert ledger.day(st.account_id, START).value == Decimal(1100)
    assert ledger.day(st.account_id, missing_snap).method == "carried"
    assert ledger.day(st.account_id, missing_snap).value == Decimal(1110)
    assert ledger.day(st.account_id, date(2025, 4, 10)).method == "carried"
    assert ledger.day(st.account_id, date(2025, 4, 10)).value == Decimal(1110)

    res = book.result()
    assert res.calculation_status == "available"
    assert _ret(res) == pytest.approx(Decimal(10) / Decimal(1100) * 100)


def test_total_only_statement_account_interpolates_with_statement_method(session):
    """A total-only account uses ``statement`` on statement days and ``carried`` between them."""
    book = Book(session)
    acct = book.account("plan401k")
    book.statement(acct, START, 100000)
    book.statement(acct, END, 100000)
    session.commit()

    ledger = build_account_ledger(session, START, END)
    assert ledger.day(acct.account_id, START).method == "statement"
    assert ledger.day(acct.account_id, date(2025, 4, 1)).method == "carried"
    assert ledger.day(acct.account_id, END).method == "statement"

    res = book.result()
    assert res.calculation_status == "available"
    assert res.error_usd == Decimal(0)
    assert _ret(res) == Decimal(0)


# --- Accounting shapes: internal transfers, splits, ADR DRIPs, options ------


def test_in_kind_internal_transfer_between_accounts_is_zero_flow(session):
    book = Book(session)
    big = book.security("BIG", 100)
    src = book.account("src")
    dst = book.account("dst")
    tday = date(2025, 4, 1)
    book.snap(src, {big: 10, book.cash: 100}, _days(START, tday - timedelta(days=1)))
    book.snap(src, {book.cash: 100}, _days(tday, END))
    book.snap(dst, {big: 10}, _days(tday, END))
    book.tx(src, tday, "transfer", subtype="transfer", security=big, quantity=-10)
    book.tx(dst, tday, "transfer", subtype="transfer", security=big, quantity=10)

    res = book.result()
    assert res.calculation_status == "available"
    assert res.net_external_cashflow_in == Decimal(0)
    assert res.base_value == Decimal(1100)
    assert _ret(res) == Decimal(0)


def test_adr_foreign_tax_netted_drip_closes_conservation_bridge(session):
    """Gross dividend $100 - $20 tax - $2 fee = $78 cash/rei closes to $0 residual."""
    book = Book(session)
    adr = book.security("ADR", 100)
    acct = book.account("adr")
    d = date(2025, 4, 1)
    book.snap(acct, {adr: 100, book.cash: 1000}, _days(START, d - timedelta(days=1)))
    book.snap(acct, {adr: Decimal("100.78"), book.cash: 1000}, _days(d, END))
    book.tx(acct, d, "cash", subtype="dividend", security=adr, amount=100)
    book.tx(acct, d, "fee", subtype="tax", security=adr, amount=20)
    book.tx(acct, d, "fee", subtype="fee", security=adr, amount=2)
    book.tx(acct, d, "cash", subtype="rei", security=adr, quantity=Decimal("0.78"), amount=-78)

    res = book.result()
    assert res.calculation_status == "available"
    assert res.error_usd == Decimal(0)


def test_stock_split_normalizes_quantities_across_snapshots_and_trades(session):
    book = Book(session)
    splt = book.security("SPLT", 50)  # split-adjusted price = $50
    acct = book.account("split")
    split_day = date(2025, 4, 1)
    session.add(StockSplit(security_id=splt.security_id, split_date=split_day, ratio=Decimal(2)))
    # Before split: 100 pre-split shares (200 split-adjusted * $50 = $10,000).
    for d in _days(START, split_day - timedelta(days=1)):
        session.add(holding(acct, splt, label_carrying(d), 100, institution_value=10000))
    # After split: 200 post-split shares ($10,000).
    for d in _days(split_day, END):
        session.add(holding(acct, splt, label_carrying(d), 200, institution_value=10000))

    res = book.result()
    assert res.calculation_status == "available"
    assert res.error_usd == Decimal(0)
    assert res.base_value == Decimal(10000)
    assert _ret(res) == Decimal(0)


# --- Fault tolerance: < 0.1% publishes with note; >= 0.1% withholds ---------


def _base_large_book(session) -> tuple[Book, Account, Security]:
    """$1,000,000 book so 0.1% budget = $1,000 ($300 passes, $3,000 blocks)."""
    book = Book(session)
    big = book.security("BIG", 100)
    acct = book.account("core")
    book.snap(acct, {big: 9900, book.cash: 10000}, _days(START, END))
    return book, acct, big


@pytest.mark.parametrize(("fault_usd", "expect_available"), [(300, True), (3000, False)])
def test_missing_deposit_fault_tolerance(session, fault_usd: int, expect_available: bool):
    book = Book(session)
    big = book.security("BIG", 100)
    acct = book.account("core")
    mid = date(2025, 4, 1)
    book.snap(acct, {big: 9900, book.cash: 10000}, _days(START, mid - timedelta(days=1)))
    book.snap(acct, {big: 9900, book.cash: 10000 + fault_usd}, _days(mid, END))

    res = book.result()
    assert res.error_usd == Decimal(fault_usd)
    assert any(f"Account #{acct.account_id}" in n for n in res.notes)
    if expect_available:
        assert res.calculation_status == "available"
    else:
        assert res.calculation_status == "unavailable"
        assert LEDGER_ERROR_BUDGET_EXCEEDED in res.calculation_reason_codes


@pytest.mark.parametrize(("fault_usd", "expect_available"), [(300, True), (3000, False)])
def test_missing_trade_fault_tolerance(session, fault_usd: int, expect_available: bool):
    book = Book(session)
    big = book.security("BIG", 100)
    acct = book.account("core")
    mid = date(2025, 4, 1)
    shares_bought = fault_usd // 100
    book.snap(acct, {big: 9900, book.cash: 10000}, _days(START, mid - timedelta(days=1)))
    book.snap(
        acct,
        {big: 9900 + shares_bought, book.cash: 10000 - fault_usd},
        _days(mid, END),
    )

    res = book.result()
    assert res.error_usd == Decimal(fault_usd)
    assert any(f"Account #{acct.account_id}" in n for n in res.notes)
    if expect_available:
        assert res.calculation_status == "available"
    else:
        assert res.calculation_status == "unavailable"
        assert LEDGER_ERROR_BUDGET_EXCEEDED in res.calculation_reason_codes


@pytest.mark.parametrize(("acct_value", "expect_available"), [(300, True), (3000, False)])
def test_unrefreshed_account_fault_tolerance(session, acct_value: int, expect_available: bool):
    book, _core, _big = _base_large_book(session)
    lagging = book.account("lagging")
    # Lagging account stops refreshing 1 day before END.
    book.snap(lagging, {book.cash: acct_value}, _days(START, END - timedelta(days=1)))

    res = book.result()
    assert res.error_usd == Decimal(acct_value)
    assert any(f"Account #{lagging.account_id}" in n for n in res.notes)
    if expect_available:
        assert res.calculation_status == "available"
    else:
        assert res.calculation_status == "unavailable"
        assert LEDGER_ERROR_BUDGET_EXCEEDED in res.calculation_reason_codes


@pytest.mark.parametrize(("opt_val", "expect_available"), [(150, True), (1500, False)])
def test_wrong_option_sign_fault_tolerance(session, opt_val: int, expect_available: bool):
    """Short option reported positive on non-omitting broker carries 2 * abs(val) sign error."""
    book, acct, _big = _base_large_book(session)
    opt_px = Decimal(opt_val) / Decimal(100)
    opt = book.security("BIG250620C00100000", 1, kind="option")
    # Confirmed short fill before START (negative quantity), held short at START, flipped positive at END.
    book.tx(
        acct,
        START - timedelta(days=5),
        "sell",
        subtype="sell",
        security=opt,
        quantity=-1,
        price=opt_px,
        amount=-opt_val,
    )
    session.add_all(
        [
            holding(
                acct,
                opt,
                label_carrying(START),
                -1,
                institution_value=-opt_val,
                institution_price=opt_px,
            ),
            holding(
                acct,
                opt,
                label_carrying(END),
                1,
                institution_value=opt_val,
                institution_price=opt_px,
            ),
        ]
    )

    res = book.result()
    assert res.error_usd >= Decimal(opt_val * 2)
    assert any(f"Account #{acct.account_id}" in n and "option sign" in n for n in res.notes)
    if expect_available:
        assert res.calculation_status == "available"
    else:
        assert res.calculation_status == "unavailable"
        assert LEDGER_ERROR_BUDGET_EXCEEDED in res.calculation_reason_codes


@pytest.mark.parametrize(("holding_val", "expect_available"), [(300, True), (3000, False)])
def test_unpriced_holding_fault_tolerance(session, holding_val: int, expect_available: bool):
    book, acct, _big = _base_large_book(session)
    illiquid = Security(
        plaid_security_id="sec-illiquid",
        ticker="ILLQ",
        type="equity",
        is_cash_equivalent=False,
    )
    session.add(illiquid)
    session.flush()
    session.add(
        holding(
            acct,
            illiquid,
            label_carrying(END),
            10,
            institution_value=None,
            institution_price=None,
            cost_basis=holding_val,
        )
    )
    session.add(
        holding(
            acct,
            illiquid,
            label_carrying(START),
            10,
            institution_value=holding_val,
        )
    )

    assessment = assess_portfolio_window(session, START, END)
    assert assessment.error_usd >= Decimal(holding_val)
    assert any(f"Account #{acct.account_id}" in n for n in assessment.notes)
    assert assessment.within_budget is expect_available


@pytest.mark.parametrize(("diff_usd", "expect_available"), [(300, True), (3000, False)])
def test_statement_contradiction_on_rebuilt_history_fault_tolerance(
    session, diff_usd: int, expect_available: bool
):
    book, _core, big = _base_large_book(session)
    late = book.account("late")
    # Late account starts snapshots Apr 1 with $10,000; statement on Mar 15 disagrees by diff_usd.
    book.snap(late, {big: 100}, _days(date(2025, 4, 1), END))
    book.tx(late, START, "cash", subtype="deposit", amount=-10000)
    book.tx(late, START, "buy", security=big, quantity=100, amount=10000)
    book.statement(late, date(2025, 3, 15), 10000 + diff_usd)

    res = book.result(start=date(2025, 3, 10), end=END)
    assert res.error_usd == Decimal(diff_usd)
    assert any(f"Account #{late.account_id}" in n and "statement" in n for n in res.notes)
    if expect_available:
        assert res.calculation_status == "available"
    else:
        assert res.calculation_status == "unavailable"
        assert LEDGER_ERROR_BUDGET_EXCEEDED in res.calculation_reason_codes


def test_per_contract_option_institution_price_normalizes_to_underlying_shares(session):
    """SnapTrade per-contract institution_price (-2 @ $313 = -$626) normalizes to -200 shares."""
    book = Book(session)
    acct = book.account("snap-opt", source="snaptrade")
    eq = book.security("ACME", 100)
    opt = Security(
        plaid_security_id="sec-snap-opt",
        ticker="ACME250620P00095000",
        type="option",
        is_cash_equivalent=False,
    )
    session.add(opt)
    session.flush()
    # Per-share option closes in prices table (stale by 6d on mid-gap day to test anchor interpolation).
    session.add_all(
        [
            yfinance_split_adjusted_price(opt, date(2025, 4, 21), Decimal("3.50")),
            yfinance_split_adjusted_price(opt, END, Decimal("3.15")),
        ]
    )

    # Opening day (START): 100 shares of ACME ($10,000), $0 cash, no option yet.
    book.snap(acct, {eq: 100}, [START])
    book.snaptrade_cash(acct, START, 10000, 0)

    # Sell 2 short put contracts (200 underlying share units) at $30.70/share -> +$6,140 cash.
    book.tx(
        acct,
        date(2025, 4, 10),
        "sell",
        subtype="sell",
        security=opt,
        quantity=-200,
        amount=-6140,
        price=Decimal("30.70"),
    )

    # Snapshots on 2025-04-28 and END (2025-04-30), hiding 2025-04-29 (1-day gap).
    # Provider reports quantity=-2 contracts and institution_price per contract ($455 and $313).
    day_prev = date(2025, 4, 28)
    day_gap = date(2025, 4, 29)
    session.add_all(
        [
            holding(acct, eq, label_carrying(day_prev), 100, institution_value=10000),
            holding(
                acct,
                opt,
                label_carrying(day_prev),
                -2,
                institution_value=-910,
                institution_price=455,
            ),
            holding(acct, eq, label_carrying(END), 100, institution_value=10000),
            holding(
                acct,
                opt,
                label_carrying(END),
                -2,
                institution_value=-626,
                institution_price=313,
            ),
        ]
    )
    book.snaptrade_cash(acct, day_prev, 10000 + 6140 - 910, 6140)
    book.snaptrade_cash(acct, END, 10000 + 6140 - 626, 6140)

    ledger = build_account_ledger(session, START, END)
    d_end = ledger.day(acct.account_id, END)
    assert d_end is not None
    assert d_end.positions["ACME250620P00095000"] == Decimal("-200")
    assert d_end.position_values["ACME250620P00095000"] == Decimal("-626")

    # Carried gap day (2025-04-29) interpolates between -$910 (Apr 28) and -$626 (Apr 30) -> -$768.
    d_gap = ledger.day(acct.account_id, day_gap)
    assert d_gap is not None
    assert d_gap.method == "carried"
    assert d_gap.positions["ACME250620P00095000"] == Decimal("-200")
    assert d_gap.position_values["ACME250620P00095000"] == Decimal("-768")
    assert d_gap.error_usd == Decimal(0)

    # Full window START..END has zero conservation residual and is available.
    assessment = assess_portfolio_window(session, START, END)
    assert assessment.within_budget is True
    assert assessment.error_usd == Decimal(0)


def test_weekend_pending_deposit_carried_gap_anchors_on_settled_friday(session):
    """Weekend pending-deposit cash settled on Monday must not double-count across a hidden Monday."""
    book = Book(session)
    acct = book.account("broker-weekend")
    eq = book.security("ACME", 100)
    fri = date(2025, 4, 4)  # Friday (market session)
    sat = date(2025, 4, 5)  # Saturday (pending weekend deposit shows in cash)
    sun = date(2025, 4, 6)  # Sunday (pending weekend deposit shows in cash)
    mon = date(2025, 4, 7)  # Monday (hidden snapshot; deposit + buy settle)
    tue = date(2025, 4, 8)  # Tuesday (observed snapshot after Monday buy)

    book.snap(acct, {eq: 100, book.cash: 10}, [fri])
    book.snap(acct, {eq: 100, book.cash: 6760}, [sat, sun])
    # Hide Monday snapshot; Tuesday shows 167.5 shares + $10 cash.
    book.snap(acct, {eq: Decimal("167.5"), book.cash: 10}, [tue])
    book.tx(acct, mon, "cash", subtype="deposit", amount=-6750)
    book.tx(acct, mon, "buy", security=eq, quantity=Decimal("67.5"), amount=6750)

    ledger = build_account_ledger(session, mon, mon)
    d_mon = ledger.day(acct.account_id, mon)
    assert d_mon is not None
    assert d_mon.method == "carried"
    assert d_mon.cash == Decimal("10")
    assert d_mon.value == Decimal("16760")
    assert d_mon.error_usd == Decimal("0")


def test_raw_data_adjustments_are_recorded_on_ledger_without_mutating_rows(session):
    """Every query-time provider normalization is logged on AccountLedger.adjustments without mutating DB rows."""
    from sqlalchemy import select

    from portfolio_tracker.models import InvestmentTransaction

    book = Book(session)
    acct = book.account("broker-audit")
    eq = book.security("ACME", 100)
    opt = Security(
        plaid_security_id="sec-audit-opt",
        ticker="ACME250620C00110000",
        type="option",
        is_cash_equivalent=False,
    )
    session.add(opt)
    session.flush()
    session.add(yfinance_split_adjusted_price(opt, END, Decimal("2.00")))

    fri = date(2025, 4, 4)
    sat = date(2025, 4, 5)
    mon = date(2025, 4, 7)
    tue = date(2025, 4, 8)
    wed = date(2025, 4, 9)

    # Opening state on START: 100 shares ACME + $100 cash.
    book.snap(acct, {eq: 100, book.cash: 100}, [START])
    # 1. ACATS in (+10 shares) + duplicate bare transfer within 5 days (superseded).
    acats_tx = book.tx(
        acct,
        date(2025, 3, 10),
        "cash",
        subtype="external_asset_transfer_in",
        security=eq,
        quantity=10,
        amount=0,
    )
    dup_acats = book.tx(
        acct,
        date(2025, 3, 12),
        "transfer",
        subtype="transfer",
        security=eq,
        quantity=10,
        amount=0,
    )
    # 2. Margin balance sub-ledger journal row (security-less transfer).
    margin_tx = book.tx(
        acct,
        date(2025, 3, 12),
        "transfer",
        subtype="transfer",
        amount=100,
        name="ACATS Margin Balance Adjustment",
    )
    # 3. ADR foreign-tax-netted DRIP: $100 dividend + $85 rei on same security -> +0.85 shares, +$15 cash.
    book.tx(acct, date(2025, 3, 20), "cash", subtype="dividend", security=eq, amount=-100)
    rei_tx = book.tx(
        acct,
        date(2025, 3, 20),
        "cash",
        subtype="rei",
        security=eq,
        quantity=Decimal("0.85"),
        amount=85,
    )
    # 4. Duplicate 1x/100x option buy+sell fill on same day.
    opt_tx = book.tx(
        acct,
        date(2025, 3, 25),
        "buy",
        subtype="buy",
        security=opt,
        quantity=1,
        amount=200,
        price=Decimal("2.00"),
    )
    dup_opt = book.tx(
        acct,
        date(2025, 3, 25),
        "buy",
        subtype="buy",
        security=opt,
        quantity=100,
        amount=200,
        price=Decimal("2.00"),
    )
    book.tx(
        acct,
        date(2025, 3, 26),
        "sell",
        subtype="sell",
        security=opt,
        quantity=1,
        amount=-200,
        price=Decimal("2.00"),
    )
    # 5. Weekend pending deposit settled on Monday + hidden Monday snapshot.
    book.snap(acct, {eq: Decimal("110.85"), book.cash: 115}, [fri])
    book.snap(acct, {eq: Decimal("110.85"), book.cash: 1115}, [sat])
    book.tx(acct, mon, "cash", subtype="deposit", amount=-1000)
    book.tx(acct, mon, "buy", security=eq, quantity=10, amount=1000)
    book.snap(acct, {eq: Decimal("120.85"), book.cash: 115}, [tue])
    # 6. Inferred DRIP on Wednesday (cash/dividend + cash/withdrawal on cash security, +0.5 share jump).
    book.tx(acct, wed, "cash", subtype="dividend", security=book.cash, amount=-50)
    book.tx(acct, wed, "cash", subtype="withdrawal", security=book.cash, amount=50)
    book.snap(acct, {eq: Decimal("121.35"), book.cash: 115}, [wed, END])

    before_txs = [
        (t.plaid_investment_transaction_id, t.type, t.subtype, t.quantity, t.amount)
        for t in session.scalars(
            select(InvestmentTransaction).order_by(
                InvestmentTransaction.plaid_investment_transaction_id
            )
        )
    ]

    ledger = build_account_ledger(session, START, END)
    assessment = assess_portfolio_window(session, START, END)

    kinds = {a.kind for a in ledger.adjustments}
    by_kind = {a.kind: a for a in ledger.adjustments}
    assert {
        "superseded_acats_duplicate",
        "acats_margin_journal_ignored",
        "paired_drip_rei",
        "duplicate_option_fill_collapsed",
        "settled_market_session_carry_anchor",
        "inferred_drip_shares",
    } <= kinds
    assert by_kind["superseded_acats_duplicate"].source_record_id == (
        dup_acats.plaid_investment_transaction_id
    )
    assert by_kind["superseded_acats_duplicate"].source_record_id != (
        acats_tx.plaid_investment_transaction_id
    )
    assert by_kind["acats_margin_journal_ignored"].source_record_id == (
        margin_tx.plaid_investment_transaction_id
    )
    assert by_kind["paired_drip_rei"].source_record_id == rei_tx.plaid_investment_transaction_id
    assert by_kind["duplicate_option_fill_collapsed"].source_record_id in {
        opt_tx.plaid_investment_transaction_id,
        dup_opt.plaid_investment_transaction_id,
    }
    assert assessment.within_budget is True
    assert assessment.error_usd == Decimal("0")

    # Confirm zero raw DB rows were mutated.
    after_txs = [
        (t.plaid_investment_transaction_id, t.type, t.subtype, t.quantity, t.amount)
        for t in session.scalars(
            select(InvestmentTransaction).order_by(
                InvestmentTransaction.plaid_investment_transaction_id
            )
        )
    ]
    assert after_txs == before_txs

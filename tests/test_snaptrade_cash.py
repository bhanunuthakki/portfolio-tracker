"""SnapTrade cash in holdings-based values.

SnapTrade holdings omit cash (Robinhood, Schwab) or carry a money-market row
that moves only at settlement (Fidelity). The same capture's ``cash_value`` is
right, so it replaces the cash-equivalent rows. Plaid's ``cash_value`` is
buying power and is never used. Every expected value is worked out by hand.
"""

from __future__ import annotations

from datetime import UTC, date, datetime, time, timedelta
from decimal import Decimal
from zoneinfo import ZoneInfo

from factories import holding, label_carrying, morning_capture, transaction
from factories import yfinance_split_adjusted_price as price

from portfolio_tracker.models import Account, AccountValuationSourceKind, Item, Security
from portfolio_tracker.services.account_ledger import build_account_ledger
from portfolio_tracker.services.account_valuations import (
    NewAccountValuationObservation,
    record_account_valuation_observation,
)
from portfolio_tracker.services.weekly_values import build_daily_value_points

# Monday and Tuesday; each is held by the 05:00 Pacific capture on the next day.
START, END = date(2026, 3, 9), date(2026, 3, 10)
PACIFIC = ZoneInfo("America/Los_Angeles")


def _account(session, key: str, source: str = "snaptrade") -> Account:
    item = Item(
        source=source,
        plaid_item_id=f"item-{key}" if source == "plaid" else None,
        snaptrade_authorization_id=f"auth-{key}" if source == "snaptrade" else None,
        institution_name="Broker",
        is_data_active=True,
    )
    account = Account(item=item, plaid_account_id=f"acct-{key}", name=key, type="investment")
    session.add(account)
    session.flush()
    return account


def _security(session, ticker: str, *, cash: bool = False) -> Security:
    security = Security(
        plaid_security_id=f"sec-{ticker}",
        ticker=ticker,
        type="mutual fund" if cash else "cs",
        is_cash_equivalent=cash,
    )
    session.add(security)
    session.flush()
    return security


def _capture(
    session,
    account: Account,
    fetched_at: datetime,
    *,
    total: int,
    cash: int | None,
    provider: str = "snaptrade",
) -> None:
    record_account_valuation_observation(
        session,
        NewAccountValuationObservation(
            account_id=account.account_id,
            as_of_date=fetched_at.astimezone(PACIFIC).date(),
            as_of_at=None,
            total_value=Decimal(total),
            cash_value=None if cash is None else Decimal(cash),
            currency="USD",
            source_kind=AccountValuationSourceKind.PROVIDER_API,
            source_provider=provider,
            source_reference="synthetic.balance",
            source_record_id=f"rec-{account.account_id}-{fetched_at.isoformat()}",
            source_payload_sha256=None,
            fetched_at=fetched_at,
            is_complete=True,
            is_empty=False,
        ),
    )


def _prices(session, security: Security, closes: dict[date, int]) -> None:
    session.add_all(price(security, day, close) for day, close in closes.items())


def _values(session, *accounts: Account) -> dict[date, Decimal]:
    accts = frozenset(a.account_id for a in accounts)
    ledger = build_account_ledger(session, START, END, account_ids=accts)
    out: dict[date, Decimal] = {}
    for day in (START, END):
        days = [ledger.day(aid, day) for aid in accts]
        if all(d is not None and d.method == "snapshot" and not d.unbounded for d in days):
            out[day] = sum((d.value for d in days if d is not None), Decimal(0))
    return out


def test_a_sale_with_the_cash_left_idle_is_not_a_loss(session) -> None:
    account = _account(session, "robinhood")
    stock = _security(session, "AAA")
    _prices(session, stock, {START: 100, END: 100})
    # Robinhood: no cash row. Monday 10 shares + 200 cash; Tuesday sold 5 at 100.
    session.add_all(
        [
            holding(account, stock, label_carrying(START), 10, institution_value=1000),
            holding(account, stock, label_carrying(END), 5, institution_value=500),
        ]
    )
    _capture(session, account, morning_capture(START), total=1200, cash=200)
    _capture(session, account, morning_capture(END), total=1200, cash=700)
    session.commit()

    # 1000 + 200 and 500 + 700: no market move, so no change.
    assert _values(session, account) == {START: Decimal(1200), END: Decimal(1200)}


def test_a_buy_before_the_money_market_row_settles_is_not_a_gain(session) -> None:
    account = _account(session, "fidelity-buy")
    stock = _security(session, "AAA")
    money_market = _security(session, "SPAXX", cash=True)
    _prices(session, stock, {START: 100, END: 100})
    session.add_all(
        [
            holding(account, stock, label_carrying(START), 10, institution_value=1000),
            holding(account, money_market, label_carrying(START), 1000, institution_value=1000),
            # Bought 5 at 100 on Tuesday; the money-market row still shows 1000.
            holding(account, stock, label_carrying(END), 15, institution_value=1500),
            holding(account, money_market, label_carrying(END), 1000, institution_value=1000),
        ]
    )
    _capture(session, account, morning_capture(START), total=2000, cash=1000)
    _capture(session, account, morning_capture(END), total=2000, cash=500)
    session.commit()

    # 1000 + 1000, then 1500 + 500; summing the rows would give 2500.
    assert _values(session, account) == {START: Decimal(2000), END: Decimal(2000)}


def test_a_sale_whose_proceeds_are_in_no_row_is_not_a_loss(session) -> None:
    account = _account(session, "fidelity-sell")
    stock = _security(session, "AAA")
    money_market = _security(session, "SPAXX", cash=True)
    _prices(session, stock, {START: 100, END: 100})
    session.add_all(
        [
            holding(account, stock, label_carrying(START), 10, institution_value=1000),
            holding(account, money_market, label_carrying(START), 1000, institution_value=1000),
            # Sold 5 at 100 on Tuesday; the 500 proceeds are not settled into any row.
            holding(account, stock, label_carrying(END), 5, institution_value=500),
            holding(account, money_market, label_carrying(END), 1000, institution_value=1000),
        ]
    )
    _capture(session, account, morning_capture(START), total=2000, cash=1000)
    _capture(session, account, morning_capture(END), total=2000, cash=1500)
    session.commit()

    # 1000 + 1000, then 500 + 1500; summing the rows would give 1500.
    assert _values(session, account) == {START: Decimal(2000), END: Decimal(2000)}


def test_negative_cash_on_margin_is_subtracted(session) -> None:
    account = _account(session, "margin")
    stock = _security(session, "AAA")
    _prices(session, stock, {START: 100, END: 110})
    session.add_all(
        [
            holding(account, stock, label_carrying(START), 20, institution_value=2000),
            holding(account, stock, label_carrying(END), 20, institution_value=2200),
        ]
    )
    _capture(session, account, morning_capture(START), total=1500, cash=-500)
    _capture(session, account, morning_capture(END), total=1700, cash=-500)
    session.commit()

    # 20 x 100 - 500 and 20 x 110 - 500.
    assert _values(session, account) == {START: Decimal(1500), END: Decimal(1700)}


def test_plaid_cash_value_is_buying_power_and_is_ignored(session) -> None:
    account = _account(session, "plaid", source="plaid")
    stock = _security(session, "AAA")
    cash = Security(plaid_security_id="sec-usd", ticker="CUR:USD", type="cash")
    cash.is_cash_equivalent = True
    session.add(cash)
    session.flush()
    _prices(session, stock, {START: 100, END: 100})
    for day in (START, END):
        session.add_all(
            [
                holding(account, stock, label_carrying(day), 10, institution_value=1000),
                holding(account, cash, label_carrying(day), 300, institution_value=300),
            ]
        )
        _capture(session, account, morning_capture(day), total=1300, cash=50000, provider="plaid")
    session.commit()

    # 1000 + the 300 cash row; the 50000 buying power is not cash.
    assert _values(session, account) == {START: Decimal(1300), END: Decimal(1300)}


def test_a_snaptrade_day_without_an_observation_is_not_complete(session) -> None:
    account = _account(session, "no-capture")
    stock = _security(session, "AAA")
    _prices(session, stock, {START: 100, END: 100})
    session.add_all(
        [
            holding(account, stock, label_carrying(START), 10, institution_value=1000),
            holding(account, stock, label_carrying(END), 10, institution_value=1000),
        ]
    )
    _capture(session, account, morning_capture(START), total=1200, cash=200)
    session.commit()
    accounts = frozenset({account.account_id})

    assert _values(session, account) == {START: Decimal(1200)}
    ledger = build_account_ledger(session, START, END, account_ids=accounts)
    end_day = ledger.day(account.account_id, END)
    assert end_day is not None
    assert end_day.method == "carried"
    assert end_day.value == Decimal(1200)


def test_a_snaptrade_account_holding_only_cash_is_reported_at_its_cash(session) -> None:
    cash_only = _account(session, "cash-only")
    for day in (START, END):
        _capture(session, cash_only, morning_capture(day), total=5000, cash=5000)
    # A snapshot of a SnapTrade account with stock but no rows that day is not
    # cash-only: its total is not its cash.
    held = _account(session, "rows-missing")
    _capture(session, held, morning_capture(END), total=3000, cash=100)
    session.commit()

    # A SnapTrade account with holdings rows missing reports a total-only observation
    # when it has no holding snapshots, so cash_only alone is 5000 on both days.
    assert _values(session, cash_only) == {START: Decimal(5000), END: Decimal(5000)}
    held_ledger = build_account_ledger(
        session, START, END, account_ids=frozenset({cash_only.account_id, held.account_id})
    )
    assert held_ledger.day(held.account_id, START) is not None
    assert held_ledger.day(held.account_id, START).method == "rebuilt"


def test_cash_comes_from_the_capture_that_wrote_the_label(session) -> None:
    account = _account(session, "reruns")
    stock = _security(session, "AAA")
    _prices(session, stock, {START: 100, END: 100})
    session.add_all(
        [
            # Evening rerun on Tuesday: it replaced the 05:00 rows labelled
            # Tuesday, so that label now holds Tuesday, not Monday.
            holding(account, stock, END, 10, institution_value=1000),
            # The 05:00 run on Wednesday also holds Tuesday, after a correction
            # by the broker: 5 shares and 700 cash. The later label is used.
            holding(account, stock, label_carrying(END), 5, institution_value=500),
        ]
    )
    _capture(session, account, morning_capture(START), total=1200, cash=200)
    _capture(
        session,
        account,
        datetime.combine(END, time(14), PACIFIC).astimezone(UTC),
        total=1200,
        cash=200,
    )
    _capture(session, account, morning_capture(END), total=1200, cash=700)
    session.commit()

    # 500 + 700. Mixing runs would give 500 + 200 or 1000 + 700. Monday's
    # rows were overwritten, so Monday has no holdings value.
    assert _values(session, account) == {END: Decimal(1200)}


def test_a_midday_sync_that_rewrote_the_label_supplies_its_own_cash(session) -> None:
    account = _account(session, "midday")
    stock = _security(session, "AAA")
    _prices(session, stock, {START: 100, END: 100})
    label = label_carrying(END)
    session.add_all(
        [
            holding(account, stock, label_carrying(START), 10, institution_value=1000),
            # A manual sync at 10:00 Pacific rewrote Wednesday's rows after a
            # Wednesday-morning sale of 5 shares.
            holding(account, stock, label, 5, institution_value=500),
        ]
    )
    _capture(session, account, morning_capture(START), total=1200, cash=200)
    _capture(session, account, morning_capture(END), total=1200, cash=200)
    _capture(
        session,
        account,
        datetime.combine(label, time(10), PACIFIC).astimezone(UTC),
        total=1200,
        cash=700,
    )
    session.commit()

    # The rows and the cash both come from the 10:00 sync: 500 + 700. The
    # 05:00 total (the observation preferred for totals) would give 500 + 200.
    assert _values(session, account) == {START: Decimal(1200), END: Decimal(1200)}


def test_the_reconstruction_anchor_uses_snaptrade_cash(session) -> None:
    account = _account(session, "anchor")
    stock = _security(session, "AAA")
    before = START - timedelta(days=1)
    _prices(session, stock, {before - timedelta(days=2): 100, START: 100})
    # Monday: bought 5 at 100. The capture holds 10 shares and 500 cash.
    session.add_all(
        [
            holding(account, stock, label_carrying(START), 10, institution_value=1000),
            transaction("buy", account, START, "buy", security=stock, quantity=5, amount=500),
        ]
    )
    _capture(session, account, morning_capture(START), total=1500, cash=500)
    session.commit()

    ledger = build_account_ledger(
        session, before, before, account_ids=frozenset({account.account_id})
    )

    # Sunday: 5 shares x 100 + 500 + the 500 not yet spent.
    assert ledger.portfolio_value(before) == Decimal(1500)


def test_weekly_marked_positions_use_snaptrade_cash(session) -> None:
    account = _account(session, "weekly")
    stock = _security(session, "AAA")
    money_market = _security(session, "SPAXX", cash=True)
    session.add_all(
        [
            holding(account, stock, label_carrying(START), 10, institution_value=1000),
            holding(account, money_market, label_carrying(START), 1000, institution_value=1000),
            holding(account, stock, label_carrying(END), 15, institution_value=1500),
            holding(account, money_market, label_carrying(END), 1000, institution_value=1000),
        ]
    )
    _capture(session, account, morning_capture(START), total=2000, cash=1000)
    session.commit()

    _expected, points = build_daily_value_points(session, START, END)

    marked = {p.as_of: p.value for p in points if p.basis == "marked_positions"}
    # Monday 1000 + 1000. Tuesday has no capture, so its cash is unknown.
    assert marked == {START: Decimal(2000)}

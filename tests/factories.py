"""Small row builders for tests.

Each builder sets only the columns its caller passes, plus the foreign keys of
the account and security it is given. Numeric values go through ``Decimal``,
so a call site may pass ``100`` or ``"0.25"`` where the model wants a Decimal.
A builder never supplies a value the caller did not pass: every other column
keeps its model default.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from datetime import UTC, date, datetime, time, timedelta
from decimal import Decimal
from typing import Any
from zoneinfo import ZoneInfo

from portfolio_tracker.models import (
    Account,
    Benchmark,
    HoldingSnapshot,
    InvestmentTransaction,
    Price,
    PriceAdjustmentBasis,
    PriceSource,
    Security,
)

Number = Decimal | int | str


def label_carrying(market_day: date) -> date:
    """The label of the 05:00 Pacific snapshot that holds ``market_day``'s close."""
    return market_day + timedelta(days=1)


def morning_capture(market_day: date) -> datetime:
    """The 05:00 Pacific capture time that holds ``market_day``'s close, in UTC."""
    return datetime.combine(
        label_carrying(market_day), time(5), ZoneInfo("America/Los_Angeles")
    ).astimezone(UTC)


def _decimals(fields: dict[str, Any], names: tuple[str, ...]) -> dict[str, Any]:
    for name in names:
        if fields.get(name) is not None:
            fields[name] = Decimal(fields[name])
    return fields


def holding(
    account: Account,
    security: Security,
    snapshot_date: date,
    quantity: Number,
    **fields: Any,
) -> HoldingSnapshot:
    """One holding-snapshot row. ``fields`` passes any other column unchanged."""
    return HoldingSnapshot(
        snapshot_date=snapshot_date,
        account_id=account.account_id,
        security_id=security.security_id,
        quantity=Decimal(quantity),
        **_decimals(fields, ("institution_price", "institution_value", "cost_basis")),
    )


def transaction(
    transaction_id: str,
    account: Account,
    on: date,
    kind: str,
    *,
    amount: Number,
    security: Security | None = None,
    quantity: Number | None = None,
    **fields: Any,
) -> InvestmentTransaction:
    """One investment-transaction row of type ``kind``.

    ``security`` and ``quantity`` are set only when given; ``fields`` passes any
    other column unchanged.
    """
    if security is not None:
        fields["security_id"] = security.security_id
    if quantity is not None:
        fields["quantity"] = Decimal(quantity)
    return InvestmentTransaction(
        plaid_investment_transaction_id=transaction_id,
        account_id=account.account_id,
        date=on,
        type=kind,
        amount=Decimal(amount),
        **_decimals(fields, ("price", "fees")),
    )


def price(security: Security, on: date, close: Number, **fields: Any) -> Price:
    """One price row. ``fields`` passes source, adjustment basis, and so on."""
    return Price(security_id=security.security_id, date=on, close=Decimal(close), **fields)


def yfinance_split_adjusted_price(security: Security, on: date, close: Number) -> Price:
    """One price row from yfinance on the split-adjusted basis."""
    return price(
        security,
        on,
        close,
        source=PriceSource.YFINANCE.value,
        adjustment_basis=PriceAdjustmentBasis.SPLIT_ADJUSTED.value,
    )


def benchmark_rows(symbols: Iterable[str], closes: Mapping[date, Number]) -> list[Benchmark]:
    """The same dated closes for each symbol, in symbol order."""
    return [
        Benchmark(symbol=symbol, date=on, close=Decimal(close))
        for symbol in symbols
        for on, close in closes.items()
    ]

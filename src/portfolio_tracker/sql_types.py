"""Exact SQLite-safe SQLAlchemy TypeDecorators for financial values.

SQLAlchemy's default ``Numeric`` binds ``Decimal`` through IEEE-754 binary
floats on SQLite, losing low-order precision on wide quantities and making SQL
``SUM()`` accumulate binary floating-point rounding error. New tables use:

* ``MoneyMicros``: exact 64-bit integer micro-dollars (10^6 scale, ±$9.22e12),
  enabling exact SQL integer ``SUM()`` with zero float drift.
* ``ExactDecimalText``: canonical normalized decimal text (10^-10 scale) for
  wide share/option quantities without IEEE-754 truncation.
"""

from __future__ import annotations

from decimal import ROUND_HALF_EVEN, Decimal, InvalidOperation
from typing import Any

from sqlalchemy import BigInteger, String
from sqlalchemy.engine import Dialect
from sqlalchemy.types import TypeDecorator

_MICROS_SCALE = Decimal("1000000")
_MONEY_QUANTUM = Decimal("0.000001")
_QTY_QUANTUM = Decimal("0.0000000001")


class MoneyMicros(TypeDecorator[Decimal]):
    """Store exact USD money as integer micro-dollars (``INTEGER`` / ``BIGINT``)."""

    impl = BigInteger
    cache_ok = True

    def process_bind_param(
        self, value: Decimal | int | float | str | None, dialect: Dialect
    ) -> int | None:
        if value is None:
            return None
        dec = value if isinstance(value, Decimal) else Decimal(str(value))
        if not dec.is_finite():
            raise ValueError(f"MoneyMicros requires a finite number, got {value!r}")
        scaled = (dec * _MICROS_SCALE).quantize(Decimal("1"), rounding=ROUND_HALF_EVEN)
        return int(scaled)

    def process_result_value(self, value: Any, dialect: Dialect) -> Decimal | None:
        if value is None:
            return None
        return (Decimal(int(value)) / _MICROS_SCALE).quantize(_MONEY_QUANTUM)


class ExactDecimalText(TypeDecorator[Decimal]):
    """Store exact wide decimal quantities as canonical fixed-scale text."""

    impl = String(64)
    cache_ok = True

    def process_bind_param(
        self, value: Decimal | int | float | str | None, dialect: Dialect
    ) -> str | None:
        if value is None:
            return None
        try:
            dec = value if isinstance(value, Decimal) else Decimal(str(value))
        except (InvalidOperation, ValueError) as exc:
            raise ValueError(f"ExactDecimalText requires a valid decimal, got {value!r}") from exc
        if not dec.is_finite():
            raise ValueError(f"ExactDecimalText requires a finite number, got {value!r}")
        return format(dec.quantize(_QTY_QUANTUM, rounding=ROUND_HALF_EVEN), "f")

    def process_result_value(self, value: Any, dialect: Dialect) -> Decimal | None:
        if value is None:
            return None
        return Decimal(str(value))

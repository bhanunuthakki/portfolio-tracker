"""Which cost basis a held position uses, and whether it can be trusted.

One rule for every reader (Holdings, `/api/v1`, data quality, the lot importer).
For one (account, security) the first source present wins:

  1. imported open tax lots (`open_tax_lots`) — `broker_lots`
  2. an override (`cost_basis_overrides`) — `manual` / `inferred_acats` / `inferred_1099`
  3. the broker snapshot's `cost_basis` — no source label

Lots and overrides describe a fixed number of shares. When the held quantity has
moved away from that number, the amount is still reported but marked unreliable.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date
from decimal import Decimal
from typing import TypeAlias

from sqlalchemy import select
from sqlalchemy.orm import Session

from portfolio_tracker.models import CostBasisOverride, OpenTaxLot

BROKER_LOTS = "broker_lots"

# --- why a cost basis is unreliable -----------------------------------------

MISSING = "missing_cost_basis"
NON_POSITIVE = "non_positive_cost_basis"
IMPLAUSIBLY_LOW = "implausibly_low_cost_basis"
OVERRIDE_QUANTITY_DRIFT = "override_quantity_drift"
LOTS_QUANTITY_MISMATCH = "open_tax_lots_quantity_mismatch"
# Position level only: some accounts have a basis and at least one has none.
PARTIAL_MISSING = "partial_missing_cost_basis"

# Below this dollar size a missing or low basis isn't worth flagging.
MATERIAL_VALUE = Decimal("1000")
# Reported cost basis must be at least this fraction of market value to be
# considered plausible. Tuned against the observed pattern of broker rows
# returning $15–$100 cost for positions worth thousands.
_PLAUSIBLE_COST_RATIO = Decimal("0.05")

# Both must be exceeded, so rounding of a tiny holding or a small dividend
# reinvestment doesn't read as a trade.
_QUANTITY_RELATIVE_TOLERANCE = Decimal("0.005")
_QUANTITY_ABSOLUTE_TOLERANCE = Decimal("0.0001")
_QUANTITY_FLOOR = Decimal("1e-9")

PositionKey: TypeAlias = tuple[int, int]  # (account_id, security_id)


@dataclass(frozen=True)
class OverrideBasis:
    total_cost_basis: Decimal
    source: str
    # None on rows that predate the column: such an override can't be checked.
    basis_quantity: Decimal | None = None
    as_of_date: date | None = None


@dataclass(frozen=True)
class LotsBasis:
    """The open lots of one position, summed."""

    adjusted_cost_basis: Decimal
    quantity: Decimal
    lot_count: int
    as_of_date: date


@dataclass(frozen=True)
class EffectiveBasis:
    amount: Decimal | None
    source: str | None
    unreliable_reason: str | None

    @property
    def unreliable(self) -> bool:
        return self.unreliable_reason is not None


def quantity_diverged(held: Decimal, covered: Decimal) -> bool:
    """True when `held` is no longer the quantity a basis was recorded for."""
    difference = abs(held - covered)
    return (
        difference > _QUANTITY_ABSOLUTE_TOLERANCE
        and difference / max(abs(covered), _QUANTITY_FLOOR) > _QUANTITY_RELATIVE_TOLERANCE
    )


def broker_basis_issue(
    cost_basis: Decimal | None,
    market_value: Decimal | None,
    quantity: Decimal,
    *,
    is_option: bool,
) -> str | None:
    """Why the broker-reported cost basis can't be trusted, or None.

    Plaid/SnapTrade emit NULL, $0, or a tiny figure for ACATS-in and
    outside-retention positions. NULL and low figures are flagged only on
    positions worth at least $1k, so trivial junk doesn't add noise. A
    non-positive total on a held long is wrong at any size, unless the position
    is itself worth nothing. A short option without its opening proceeds has no
    P&L at any size.
    """
    if quantity < 0:
        return MISSING if is_option and cost_basis is None else None
    material = market_value is not None and market_value >= MATERIAL_VALUE
    if cost_basis is None:
        return MISSING if material else None
    if cost_basis <= 0:
        return NON_POSITIVE if quantity > 0 and market_value != 0 else None
    if material and market_value and cost_basis / market_value < _PLAUSIBLE_COST_RATIO:
        return IMPLAUSIBLY_LOW
    return None


def resolve_basis(
    *,
    quantity: Decimal,
    market_value: Decimal | None,
    broker_cost_basis: Decimal | None,
    override: OverrideBasis | None,
    lots: LotsBasis | None,
    is_option: bool = False,
) -> EffectiveBasis:
    """The cost basis one account's holding uses."""
    if lots is not None:
        reason = LOTS_QUANTITY_MISMATCH if quantity_diverged(quantity, lots.quantity) else None
        if reason is None and quantity > 0 and lots.adjusted_cost_basis <= 0 and market_value != 0:
            reason = NON_POSITIVE
        return EffectiveBasis(lots.adjusted_cost_basis, BROKER_LOTS, reason)
    if override is not None:
        # An override wins over $0 / wrong broker values: an ACATS-in position
        # often gets `cost_basis=0` from the receiving broker, which inflates P&L.
        drifted = override.basis_quantity is not None and quantity_diverged(
            quantity, override.basis_quantity
        )
        return EffectiveBasis(
            override.total_cost_basis,
            override.source,
            OVERRIDE_QUANTITY_DRIFT if drifted else None,
        )
    return EffectiveBasis(
        broker_cost_basis,
        None,
        broker_basis_issue(broker_cost_basis, market_value, quantity, is_option=is_option),
    )


def load_override_bases(session: Session) -> dict[PositionKey, OverrideBasis]:
    return {
        (row.account_id, row.security_id): OverrideBasis(
            row.total_cost_basis, row.source, row.basis_quantity, row.as_of_date
        )
        for row in session.scalars(select(CostBasisOverride))
    }


def load_lots_bases(session: Session) -> dict[PositionKey, LotsBasis]:
    rows = session.execute(
        select(
            OpenTaxLot.account_id,
            OpenTaxLot.security_id,
            OpenTaxLot.adjusted_cost_basis,
            OpenTaxLot.quantity,
            OpenTaxLot.as_of_date,
        )
    ).all()
    # Summed here, not in SQL: SQLite would add the amounts as floats.
    totals: dict[PositionKey, LotsBasis] = {}
    for account_id, security_id, basis, quantity, as_of in rows:
        key = (account_id, security_id)
        prior = totals.get(key)
        totals[key] = (
            LotsBasis(basis, quantity, 1, as_of)
            if prior is None
            else LotsBasis(
                prior.adjusted_cost_basis + basis,
                prior.quantity + quantity,
                prior.lot_count + 1,
                min(prior.as_of_date, as_of),
            )
        )
    return totals

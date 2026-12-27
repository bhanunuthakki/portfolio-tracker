"""Consolidated positions for the additive `/api/v1` namespace.

Moves two derivations the companion `earnings-summary` client used to compute
locally — by joining `GET /api/portfolio/holdings` with `GET /api/plaid/items`
— onto the server, so the tracker owns the contract:

  * each position's ``percent_of_portfolio`` (market value / total book), and
  * a per-account-lot ``tax_treatment`` in the ratified five-way detailed enum
    (``taxable`` / ``pretax`` / ``roth`` / ``hsa`` / ``unknown``).

The five-way enum is the Phase 0 SC-1 ruling: Roth and HSA stay distinct because
wealthplan models their cash-flow and withdrawal behavior separately. The rules
live in ``services.tax_treatment``; ``services.account_tax`` adds owner choices.

This module is split so the math is testable without a database: the pure
:func:`build_positions_result` assembler knows nothing about SQLAlchemy; the thin DB-facing `services/v1_snapshot.build_positions`
(used by `api/routes/positions_v1.py`) fetches + consolidates and calls the assembler.
"""

from __future__ import annotations

from collections.abc import Mapping
from datetime import date
from decimal import Decimal

from pydantic import BaseModel

from portfolio_tracker.schemas import ConsolidatedHoldingOut
from portfolio_tracker.services.option_contracts import OptionContract, QuantityUnit, contracts
from portfolio_tracker.services.tax_treatment import TAX_TREATMENTS


class PositionLotV1(BaseModel):
    """One account's slice of a consolidated position, tagged with its tax
    treatment. One position can span accounts with different treatments (e.g.
    the same name held in a Roth IRA and a taxable brokerage)."""

    account_id: int
    account_name: str
    quantity: Decimal
    quantity_unit: QuantityUnit = "shares"
    contract_quantity: Decimal | None = None
    market_value: Decimal | None
    cost_basis: Decimal | None
    cost_basis_source: str | None
    cost_basis_unreliable: bool = False
    cost_basis_unreliable_reason: str | None = None
    tax_treatment: str


class PositionV1(BaseModel):
    """A position rolled up across every account that holds the security."""

    security_id: int
    instrument_id: int | None = None
    ticker: str | None
    name: str | None
    quantity: Decimal
    quantity_unit: QuantityUnit = "shares"
    contract_quantity: Decimal | None = None
    market_value: Decimal | None
    # A partial sum when the reason is "partial_missing_cost_basis"; then
    # unrealized_pnl is None.
    cost_basis: Decimal | None
    cost_basis_unreliable: bool = False
    cost_basis_unreliable_reason: str | None = None
    unrealized_pnl: Decimal | None
    option_contract: OptionContract | None = None
    # Signed share of the net book in percent; liabilities can be negative
    # and assets can exceed 100 percent. None when the
    # position has no market value, or the book total is 0.
    percent_of_portfolio: Decimal | None
    accounts: list[PositionLotV1]


class PositionsV1Result(BaseModel):
    """``GET /api/v1/portfolio/positions`` — consolidated positions with
    server-computed weights + per-lot tax treatment."""

    snapshot_date: date | None
    total_market_value: Decimal
    positions: list[PositionV1]
    # Market value summed into each treatment, bucketed at the LOT level so a
    # position split across a Roth and a taxable account contributes to both.
    by_tax_treatment: dict[str, Decimal]
    notes: list[str]


_PERCENT_QUANT = Decimal("0.0001")


def build_positions_result(
    snapshot_date: date | None,
    consolidated: list[ConsolidatedHoldingOut],
    account_tax: Mapping[int, str],
    security_instruments: Mapping[int, int | None] | None = None,
) -> PositionsV1Result:
    """Assemble the v1 payload from already-consolidated holdings.

    Pure (no DB): ``consolidated`` is the output of
    `api/routes/portfolio.py:_consolidate_holdings`; ``account_tax`` maps each
    contributing ``account_id`` to its five-way tax treatment. The
    total book is the sum of position market values; ``percent_of_portfolio``
    is ``market_value / total × 100`` (matching the earnings-summary client's
    100× percent convention and the codebase's ``weight_pct`` cuts).
    """
    total = sum((c.total_value or Decimal(0) for c in consolidated), Decimal(0))
    by_tax: dict[str, Decimal] = {bucket: Decimal(0) for bucket in TAX_TREATMENTS}

    positions: list[PositionV1] = []
    for c in consolidated:
        lots: list[PositionLotV1] = []
        for a in c.accounts:
            treatment = account_tax.get(a.account_id, "unknown")
            by_tax[treatment] = by_tax.get(treatment, Decimal(0)) + (
                a.institution_value or Decimal(0)
            )
            lots.append(
                PositionLotV1(
                    account_id=a.account_id,
                    account_name=a.account_name,
                    quantity=a.quantity,
                    quantity_unit=a.quantity_unit,
                    contract_quantity=contracts(a.quantity, a.quantity_unit, c.option_contract),
                    market_value=a.institution_value,
                    cost_basis=a.cost_basis,
                    cost_basis_source=a.cost_basis_source,
                    cost_basis_unreliable=a.cost_basis_unreliable,
                    cost_basis_unreliable_reason=a.cost_basis_unreliable_reason,
                    tax_treatment=treatment,
                )
            )
        percent = (
            (c.total_value / total * Decimal(100)).quantize(_PERCENT_QUANT)
            if c.total_value is not None and total > 0
            else None
        )
        units = {lot.quantity_unit for lot in lots}
        unit: QuantityUnit = (
            "shares"
            if units == {"shares"}
            else "underlying_units"
            if units == {"underlying_units"}
            else "unknown"
        )
        positions.append(
            PositionV1(
                security_id=c.security_id,
                instrument_id=(
                    security_instruments.get(c.security_id)
                    if security_instruments is not None
                    else None
                ),
                ticker=c.ticker,
                name=c.name,
                quantity=c.total_quantity,
                quantity_unit=unit,
                contract_quantity=contracts(c.total_quantity, unit, c.option_contract),
                option_contract=c.option_contract,
                market_value=c.total_value,
                cost_basis=c.total_cost_basis,
                cost_basis_unreliable=c.has_unreliable_cost_basis,
                cost_basis_unreliable_reason=c.cost_basis_unreliable_reason,
                unrealized_pnl=c.unrealized_pnl,
                percent_of_portfolio=percent,
                accounts=lots,
            )
        )

    notes = [
        "percent_of_portfolio is market_value / total book × 100 (percent), "
        "over the latest snapshot's positions; a position with no market value "
        "is omitted from the total and reports null.",
        "tax_treatment is the detailed five-way value (taxable / pretax / roth "
        "/ hsa / unknown) from the owner's choice for the account or, without "
        "one, from its provider subtype, name and type; see /api/v1/accounts "
        "for the evidence.",
    ]
    if not consolidated:
        notes = ["No active holdings in the latest snapshot."]

    return PositionsV1Result(
        snapshot_date=snapshot_date,
        total_market_value=total,
        positions=positions,
        by_tax_treatment=by_tax,
        notes=notes,
    )

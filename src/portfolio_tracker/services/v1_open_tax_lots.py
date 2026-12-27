"""`GET /api/v1/open-tax-lots` — imported open lots and their reconciliation.

Lots come from `jobs.import_open_tax_lots`; this module only reads them. Each
position's lots are compared with the account's own latest snapshot, because a
trade after the import leaves the lots describing a quantity no longer held.
"""

from __future__ import annotations

from collections import defaultdict
from datetime import date, datetime
from decimal import Decimal

from pydantic import BaseModel
from sqlalchemy import select
from sqlalchemy.orm import Session

from portfolio_tracker.models import OpenTaxLot, Security, TickerOverride
from portfolio_tracker.services.account_ledger import is_cash_equivalent_security
from portfolio_tracker.services.active_items import active_account_ids
from portfolio_tracker.services.open_tax_lots import (
    LotStatus,
    latest_account_holdings,
    lot_status,
    ticker_key,
)
from portfolio_tracker.services.v1_accounts import accounts_envelope, build_accounts_result
from portfolio_tracker.services.v1_common import V1Meta


class OpenTaxLotV1(BaseModel):
    lot_id: int
    account_id: int
    security_id: int
    ticker: str | None
    # Negative for a short lot, like both basis totals.
    quantity: Decimal
    acquisition_date: date | None
    # The original total, when the file stated it apart from the adjusted one.
    cost_basis: Decimal | None
    # The total used for P&L.
    adjusted_cost_basis: Decimal
    covered: bool | None
    wash_sale_disallowed: Decimal | None
    term: str | None
    source: str
    broker_format: str | None
    as_of_date: date
    import_batch_id: str
    notes: str | None


class OpenTaxLotPositionV1(BaseModel):
    """One position's lots, summed and compared with the quantity held."""

    account_id: int
    security_id: int
    ticker: str | None
    lot_count: int
    lot_quantity: Decimal
    held_quantity: Decimal | None
    # lot_quantity - held_quantity; None when the position is not held.
    quantity_delta: Decimal | None
    adjusted_cost_basis: Decimal
    lots_as_of: date
    holdings_as_of: date | None
    status: LotStatus


class OpenTaxLotCoverageV1(BaseModel):
    """Counts over the held, non-cash positions the filters select."""

    positions_held: int
    positions_held_with_lots: int
    positions_matched: int
    positions_quantity_mismatch: int
    positions_not_held: int


class OpenTaxLotsV1Result(BaseModel):
    meta: V1Meta
    coverage: OpenTaxLotCoverageV1
    positions: list[OpenTaxLotPositionV1]
    lots: list[OpenTaxLotV1]


def _matching_securities(session: Session, ticker: str) -> set[int]:
    key = ticker_key(ticker)
    return {
        security_id
        for model in (Security, TickerOverride)
        for security_id, stored in session.execute(select(model.security_id, model.ticker))
        if stored and ticker_key(stored) == key
    }


def build_open_tax_lots_result(
    session: Session,
    *,
    account_id: int | None = None,
    ticker: str | None = None,
    today: date | None = None,
    generated_at: datetime | None = None,
) -> OpenTaxLotsV1Result:
    accounts = build_accounts_result(session, today=today)
    active = active_account_ids(session)
    selected = active if account_id is None else active & {account_id}
    wanted = None if ticker is None else _matching_securities(session, ticker)

    lots = [
        (lot, security)
        for lot, security in session.execute(
            select(OpenTaxLot, Security)
            .join(Security, Security.security_id == OpenTaxLot.security_id)
            .where(OpenTaxLot.account_id.in_(selected))
            .order_by(
                OpenTaxLot.account_id,
                Security.ticker,
                OpenTaxLot.acquisition_date,
                OpenTaxLot.lot_id,
            )
        )
        if wanted is None or security.security_id in wanted
    ]
    grouped: dict[tuple[int, int], list[tuple[OpenTaxLot, Security]]] = defaultdict(list)
    for lot, security in lots:
        grouped[(lot.account_id, lot.security_id)].append((lot, security))

    holdings = {aid: latest_account_holdings(session, aid) for aid in sorted(selected)}
    cash_ids = {
        security.security_id
        for security in session.scalars(select(Security))
        if is_cash_equivalent_security(security)
    }
    held_keys = {
        (aid, security_id)
        for aid, (_as_of, held) in holdings.items()
        for security_id, holding in held.items()
        if holding.quantity != 0
        and security_id not in cash_ids
        and (wanted is None or security_id in wanted)
    }

    positions: list[OpenTaxLotPositionV1] = []
    for (aid, security_id), group in grouped.items():
        holdings_as_of, held = holdings[aid]
        holding = held.get(security_id)
        held_quantity = holding.quantity if holding is not None else None
        lot_quantity = sum((lot.quantity for lot, _security in group), Decimal(0))
        positions.append(
            OpenTaxLotPositionV1(
                account_id=aid,
                security_id=security_id,
                ticker=group[0][1].ticker,
                lot_count=len(group),
                lot_quantity=lot_quantity,
                held_quantity=held_quantity,
                quantity_delta=None if held_quantity is None else lot_quantity - held_quantity,
                adjusted_cost_basis=sum(
                    (lot.adjusted_cost_basis for lot, _security in group), Decimal(0)
                ),
                lots_as_of=min(lot.as_of_date for lot, _security in group),
                holdings_as_of=holdings_as_of,
                status=lot_status(
                    lot_quantity, held_quantity, has_snapshot=holdings_as_of is not None
                ),
            )
        )

    statuses = [position.status for position in positions]
    meta = accounts_envelope(
        accounts,
        # The holdings date the lots are compared with; `lots_as_of` dates the lots.
        as_of=accounts.meta.as_of,
        links={
            "accounts": "/api/v1/accounts",
            "positions": "/api/v1/portfolio/positions",
            "data_quality": "/api/v1/data-quality",
        },
        methodology="open_tax_lots.imported",
        included_account_ids=(
            None
            if account_id is None
            else selected & frozenset(accounts.meta.account_coverage.included_account_ids)
        ),
        today=today,
        generated_at=generated_at,
    )
    return OpenTaxLotsV1Result(
        meta=meta,
        coverage=OpenTaxLotCoverageV1(
            positions_held=len(held_keys),
            positions_held_with_lots=len(held_keys & grouped.keys()),
            positions_matched=statuses.count("matched"),
            positions_quantity_mismatch=statuses.count("quantity_mismatch"),
            positions_not_held=statuses.count("not_held"),
        ),
        positions=positions,
        lots=[
            OpenTaxLotV1(
                lot_id=lot.lot_id,
                account_id=lot.account_id,
                security_id=lot.security_id,
                ticker=security.ticker,
                quantity=lot.quantity,
                acquisition_date=lot.acquisition_date,
                cost_basis=lot.cost_basis,
                adjusted_cost_basis=lot.adjusted_cost_basis,
                covered=lot.covered,
                wash_sale_disallowed=lot.wash_sale_disallowed,
                term=lot.term,
                source=lot.source,
                broker_format=lot.broker_format,
                as_of_date=lot.as_of_date,
                import_batch_id=lot.import_batch_id,
                notes=lot.notes,
            )
            for lot, security in lots
        ],
    )

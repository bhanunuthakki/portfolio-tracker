"""Fetch corporate stock-split events via yfinance into `stock_splits`.

The `prices` series is split-adjusted (back-adjusted), so the walk-back must
normalize as-traded transaction/snapshot quantities to today's split-adjusted
units (see `services/splits.py`). This job records each held security's split
history so that normalization has data to work with.

Run manually:
    python -m portfolio_tracker.jobs.splits
"""

from __future__ import annotations

from datetime import date
from decimal import Decimal, InvalidOperation
from typing import Any, cast

import typer
import yfinance as yf
from sqlalchemy import select
from sqlalchemy.orm import Session

from portfolio_tracker.db import SessionLocal
from portfolio_tracker.models import (
    Account,
    HoldingSnapshot,
    InvestmentTransaction,
    Item,
    Security,
    StockSplit,
    TickerOverride,
)
from portfolio_tracker.services.option_contracts import option_from_occ


def _inactive_only_security_ids(session: Session) -> set[int]:
    """Security IDs observed ONLY on inactive (`is_data_active=False`) accounts."""
    inactive_account_ids = set(
        session.scalars(
            select(Account.account_id)
            .join(Item, Account.item_id == Item.item_id)
            .where(Item.is_data_active.is_(False))
        )
    )
    if not inactive_account_ids:
        return set()
    active_sids = set(
        session.scalars(
            select(HoldingSnapshot.security_id)
            .where(HoldingSnapshot.account_id.not_in(inactive_account_ids))
            .distinct()
        )
    ) | set(
        session.scalars(
            select(InvestmentTransaction.security_id)
            .where(InvestmentTransaction.security_id.is_not(None))
            .where(InvestmentTransaction.account_id.not_in(inactive_account_ids))
            .distinct()
        )
    )
    inactive_sids = set(
        session.scalars(
            select(HoldingSnapshot.security_id)
            .where(HoldingSnapshot.account_id.in_(inactive_account_ids))
            .distinct()
        )
    ) | set(
        session.scalars(
            select(InvestmentTransaction.security_id)
            .where(InvestmentTransaction.security_id.is_not(None))
            .where(InvestmentTransaction.account_id.in_(inactive_account_ids))
            .distinct()
        )
    )
    return {sid for sid in inactive_sids if sid is not None and sid not in active_sids}


def run() -> int:
    rows_written = 0
    with SessionLocal() as session:
        override_map = {
            ov.security_id: ov.ticker
            for ov in session.execute(select(TickerOverride)).scalars().all()
        }
        inactive_only_sids = _inactive_only_security_ids(session)
        securities = (
            session.execute(
                select(Security).where(Security.is_cash_equivalent == False)  # noqa: E712
            )
            .scalars()
            .all()
        )
        for security in securities:
            if security.security_id in inactive_only_sids:
                continue
            ticker = override_map.get(security.security_id) or security.ticker
            if ticker is None or option_from_occ(ticker.strip().upper()) is not None:
                continue
            rows_written += _fetch_one(session, security.security_id, ticker)
        session.commit()
    return rows_written


def _fetch_one(session: Session, security_id: int, ticker: str) -> int:
    try:
        splits = yf.Ticker(ticker).splits
        if splits.empty:
            return 0
        items = list(cast(Any, splits.items()))
    except Exception:  # yfinance raises a variety of exceptions / odd shapes
        return 0
    existing_by_date = {
        row.split_date: row
        for row in session.scalars(select(StockSplit).where(StockSplit.security_id == security_id))
    }
    new_rows: list[StockSplit] = []
    for ts, ratio in items:
        split_date = ts.date() if hasattr(ts, "date") else ts
        try:
            ratio_dec = Decimal(str(ratio))
        except (InvalidOperation, ValueError):
            continue
        if ratio_dec <= 0:
            continue
        existing = existing_by_date.get(split_date)
        if existing is not None:
            existing.ratio = ratio_dec
            continue
        new_rows.append(StockSplit(security_id=security_id, split_date=split_date, ratio=ratio_dec))
    if new_rows:
        session.add_all(new_rows)
    return len(new_rows)


def main() -> None:
    written = run()
    # Plain ASCII so the message survives the Windows cp1252 console.
    print(f"splits complete: {written} new split rows written (as of {date.today()})")


if __name__ == "__main__":
    typer.run(main)

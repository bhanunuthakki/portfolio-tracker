"""Single source of truth for "which accounts count toward our numbers".

Aggregations across the codebase (V series, transactions, holdings,
trade analysis, data quality) must respect `Item.is_data_active`.
Rather than repeat the JOIN in every query and risk forgetting one,
each call site resolves through `active_account_ids()` and applies a
plain `account_id IN (...)` filter.

Why a frozenset of ints rather than a SQL CTE / subquery? We sit on a
small SQLite — 10s of accounts, never 10,000. The dataset is trivially
small enough that a single `SELECT account_id FROM accounts JOIN items
WHERE is_data_active` returns in <1ms, and a Python-side `IN` filter
is unambiguous to read at every call site. If the aggregations ever
grow to a meaningful scale we'll switch to a JOIN; until then, clarity
wins.
"""

from __future__ import annotations

from datetime import UTC, date, datetime, time

from sqlalchemy import select
from sqlalchemy.orm import Session

from portfolio_tracker.models import Account, HoldingSnapshot, Item


def active_account_ids(session: Session) -> frozenset[int]:
    """Return account_ids belonging to items where `is_data_active` is True."""
    rows = (
        session.execute(
            select(Account.account_id)
            .join(Item, Item.item_id == Account.item_id)
            .where(Item.is_data_active.is_(True))
        )
        .scalars()
        .all()
    )
    return frozenset(rows)


def valued_account_ids(session: Session) -> frozenset[int]:
    """Active accounts that have contributed evidence to portfolio value.

    A return denominator cannot include flows from an account that never
    contributes to the value series: that would record saving as a loss. The
    omission remains visible in account/data-quality inventory; this narrower
    universe exists only for computations that pair value and cash flow.
    """
    active = active_account_ids(session)
    if not active:
        return frozenset()
    rows = (
        session.execute(
            select(HoldingSnapshot.account_id)
            .where(HoldingSnapshot.account_id.in_(active))
            .distinct()
        )
        .scalars()
        .all()
    )
    return frozenset(rows)


def unrefreshed_account_ids(
    session: Session, snapshot_date: date, *, reported: frozenset[int] | None = None
) -> frozenset[int]:
    """Valued accounts absent on `snapshot_date` because their Item did not refresh.

    Totals over that date's rows omit these accounts. An account that was
    emptied also has no rows, but its Item did refresh, so it is not returned.
    `reported` replaces the accounts with rows labelled `snapshot_date`.
    """
    day_start = datetime.combine(snapshot_date, time.min).astimezone(UTC)
    unrefreshed = session.scalars(
        select(Account.account_id)
        .join(Item, Item.item_id == Account.item_id)
        .where(Item.last_refreshed_at < day_start)
    ).all()
    if reported is None:
        reported = frozenset(
            session.scalars(
                select(HoldingSnapshot.account_id)
                .where(HoldingSnapshot.snapshot_date == snapshot_date)
                .distinct()
            ).all()
        )
    return (valued_account_ids(session) & frozenset(unrefreshed)) - frozenset(reported)


def unrefreshed_accounts_note(session: Session, snapshot_date: date) -> list[str]:
    """The note a total over `snapshot_date` must carry, or no note."""
    missing = unrefreshed_account_ids(session, snapshot_date)
    if not missing:
        return []
    return [
        f"INCOMPLETE: {len(missing)} account(s) are missing on {snapshot_date.isoformat()} "
        f"because their connection did not refresh (account ids "
        f"{', '.join(str(account_id) for account_id in sorted(missing))}). Totals and "
        f"weights omit them and understate the book."
    ]

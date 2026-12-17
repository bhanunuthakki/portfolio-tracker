"""Read the retained value history at daily and weekly frequency via account_ledger."""

from __future__ import annotations

from datetime import date, timedelta
from decimal import Decimal
from typing import Literal

from pydantic import BaseModel, Field
from sqlalchemy import select
from sqlalchemy.orm import Session

from portfolio_tracker.models import Account, Item, PortfolioValueDaily
from portfolio_tracker.services.account_ledger import (
    _load_market_day_valuations,  # pyright: ignore[reportPrivateUsage]
    build_account_ledger,
    ledger_account_ids,
)

ValueBasis = Literal[
    "whole_account", "marked_positions", "legacy_cached_snapshot", "legacy_cached_model"
]


class WeeklyValuePoint(BaseModel):
    week_start: date
    as_of: date
    basis: ValueBasis
    value: Decimal
    covered_account_ids: list[int] | None
    source_providers: list[str]
    valuation_observation_keys: list[str] = Field(default_factory=list[str])


class WeeklyValueHistory(BaseModel):
    currency: Literal["USD"] = "USD"
    expected_account_ids: list[int]
    points: list[WeeklyValuePoint]


class DailyValuePoint(BaseModel):
    """One retained value on its market day and basis."""

    as_of: date
    basis: ValueBasis
    value: Decimal
    covered_account_ids: list[int] | None
    source_providers: list[str]
    valuation_observation_keys: list[str] = Field(default_factory=list[str])


def build_daily_value_points(
    session: Session, start_date: date, end_date: date
) -> tuple[frozenset[int], list[DailyValuePoint]]:
    """Every retained value point by date and basis, backed by ``account_ledger``."""
    account_ids = ledger_account_ids(session, start_date, end_date)
    points: list[DailyValuePoint] = []
    if account_ids:
        providers_by_account = {
            aid: source
            for aid, source in session.execute(
                select(Account.account_id, Item.source)
                .join(Item, Item.item_id == Account.item_id)
                .where(Account.account_id.in_(account_ids))
            ).all()
        }
        ledger = build_account_ledger(session, start_date, end_date, account_ids=account_ids)
        valuations = _load_market_day_valuations(session, start_date, end_date, account_ids)

        # Complete whole-account broker observations per market day.
        for day, selected in valuations.selected.items():
            if valuations.invalid.get(day, frozenset()) & account_ids:
                continue
            required = ledger.date_rules.required_on(account_ids, day)
            if not required:
                continue
            if required <= set(selected) and all(selected[aid].is_complete for aid in required):
                totals = [selected[aid] for aid in sorted(required)]
                points.append(
                    DailyValuePoint(
                        as_of=day,
                        basis="whole_account",
                        value=sum((Decimal(row.total_value) for row in totals), Decimal(0)),
                        covered_account_ids=sorted(account_ids),
                        source_providers=sorted({row.source_provider for row in totals}),
                        valuation_observation_keys=sorted(row.observation_key for row in totals),
                    )
                )

        # Observed snapshot-based marked positions from the single account ledger.
        observed_days: set[date] = set()
        for aid_days in ledger.days.values():
            for day, acct_day in aid_days.items():
                if (
                    acct_day.method == "snapshot"
                    and acct_day.observation_key == "holdings_snapshot"
                    and not acct_day.unbounded
                ):
                    observed_days.add(day)
        for day in sorted(observed_days):
            covered: list[int] = []
            day_total = Decimal(0)
            for aid in sorted(account_ids):
                acct_day = ledger.day(aid, day)
                if (
                    acct_day is not None
                    and acct_day.method == "snapshot"
                    and acct_day.observation_key == "holdings_snapshot"
                    and not acct_day.unbounded
                ):
                    covered.append(aid)
                    day_total += acct_day.value
            if covered:
                points.append(
                    DailyValuePoint(
                        as_of=day,
                        basis="marked_positions",
                        value=day_total,
                        covered_account_ids=covered,
                        source_providers=sorted(
                            {
                                providers_by_account[aid]
                                for aid in covered
                                if aid in providers_by_account
                            }
                        ),
                    )
                )

    for row in session.scalars(
        select(PortfolioValueDaily).where(
            PortfolioValueDaily.date.between(start_date, end_date),
            PortfolioValueDaily.source.in_(("snapshot", "backfill")),
        )
    ):
        points.append(
            DailyValuePoint(
                as_of=row.date,
                basis="legacy_cached_snapshot"
                if row.source == "snapshot"
                else "legacy_cached_model",
                value=row.total_value,
                covered_account_ids=None,
                source_providers=[],
            )
        )
    return account_ids, points


def build_weekly_value_history(
    session: Session, start_date: date, end_date: date
) -> WeeklyValueHistory:
    """Keep the latest actual point per ISO week and basis, without forward filling."""
    account_ids, points = build_daily_value_points(session, start_date, end_date)
    weekly: dict[tuple[date, ValueBasis], WeeklyValuePoint] = {}
    for point in points:
        week_start = point.as_of - timedelta(days=point.as_of.weekday())
        key = (week_start, point.basis)
        if key not in weekly or weekly[key].as_of < point.as_of:
            weekly[key] = WeeklyValuePoint(week_start=week_start, **point.model_dump())
    return WeeklyValueHistory(
        expected_account_ids=sorted(account_ids),
        points=[weekly[key] for key in sorted(weekly)],
    )

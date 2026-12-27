"""Data-quality findings surfaced to the user.

The point of this module is honesty: when our derived numbers (TWR,
unrealized P&L, weighted-avg cost) depend on data we don't have or had
to model, we say so explicitly. Each finding includes a recommended
action where one exists.

The report is read-only. Findings are computed on demand — no caching.
"""

from __future__ import annotations

import hashlib
import json
from bisect import bisect_left
from collections import defaultdict
from dataclasses import dataclass
from datetime import UTC, date, datetime, time, timedelta
from decimal import Decimal
from itertools import pairwise
from pathlib import Path
from typing import cast

from sqlalchemy import func, inspect, select, text
from sqlalchemy.orm import Session

from portfolio_tracker.models import (
    Account,
    Benchmark,
    CostBasisOverride,
    HoldingSnapshot,
    InvestmentTransaction,
    Item,
    PolicyWeight,
    Price,
    Security,
    TickerOverride,
)
from portfolio_tracker.schemas import DataQualityFindingOut, DataQualityReportOut
from portfolio_tracker.services import cost_basis
from portfolio_tracker.services.account_ledger import (
    assess_portfolio_window,
    is_cash_equivalent_security,
    is_option_security,
    transaction_quantity_delta,
)
from portfolio_tracker.services.account_tax import (
    account_tax_treatments,
    contradicted_tax_choices,
)
from portfolio_tracker.services.active_items import (
    active_account_ids,
    unrefreshed_account_ids,
    valued_account_ids,
)
from portfolio_tracker.services.external_flow_ledger import superseded_share_transfer_ids
from portfolio_tracker.services.market_day import snapshot_market_days
from portfolio_tracker.services.option_contracts import option_from_occ
from portfolio_tracker.services.option_direction import Verdict, examine_option_rows
from portfolio_tracker.services.owner_rulings import (
    inception_ruling_contradictions,
    zero_value_ruling_contradictions,
)
from portfolio_tracker.services.performance import (
    _ABNORMAL_DAILY_RETURN,  # pyright: ignore[reportPrivateUsage]
    _daily_external_cashflows,  # pyright: ignore[reportPrivateUsage]
)
from portfolio_tracker.services.provider_withdrawals import latest_withdrawn_record_ids
from portfolio_tracker.services.splits import load_split_factors
from portfolio_tracker.services.tax_treatment import TaxTreatmentDetail, is_sheltered

# --- severity values --------------------------------------------------------

INFO = "info"
WARNING = "warning"
ERROR = "error"

# --- finding categories -----------------------------------------------------

MISSING_COST_BASIS = "missing_cost_basis"
IMPLAUSIBLE_COST_BASIS = "implausible_cost_basis"
SHORT_OPTION_MISSING_COST_BASIS = "short_option_missing_cost_basis"
STALE_COST_BASIS_OVERRIDE = "stale_cost_basis_override"
STALE_OPEN_TAX_LOTS = "stale_open_tax_lots"
ACCOUNT_TAX_UNKNOWN = "account_tax_unknown"
ACCOUNT_TAX_LOW_CONFIDENCE = "account_tax_low_confidence"
UNTICKERED_SECURITY = "untickered_security"
NO_HISTORICAL_PRICES = "no_historical_prices"
ANOMALOUS_BACKFILL_DAY = "anomalous_backfill_day"
STALE_ITEM = "stale_item"
SPARSE_FORWARD_SNAPSHOTS = "sparse_forward_snapshots"
OVERLAPPING_BROKER_CONNECTIONS = "overlapping_broker_connections"
MISSING_POLICY_BENCHMARK = "missing_policy_benchmark"
OVERRIDE_DISAGREES_WITH_BROKER = "override_disagrees_with_broker"
OPTION_DIRECTION = "option_direction"
OWNER_RULING_CONTRADICTED = "owner_ruling_contradicted"
TAX_CHOICE_CONTRADICTED = "tax_choice_contradicted"
PROVIDER_WITHDRAWN_TRANSACTIONS = "provider_withdrawn_transactions"
UNEXPLAINED_SHARE_CHANGE = "unexplained_share_change"

# Why a stored basis is stale (`reason` in the finding context).
_QUANTITY_CHANGED = "quantity_changed"
_POSITION_CLOSED = "position_closed"

_IMPORT_LOTS_HINT = (
    "import the broker's open-lot file with `python -m "
    "portfolio_tracker.jobs.import_open_tax_lots preview`"
)

# A share change worth less than this is rounding or a small reinvestment.
UNEXPLAINED_SHARE_CHANGE_MIN_VALUE: Decimal = Decimal(100)
# Snapshots and transactions can lag each other by days, so changes this close
# together are judged by their net, and only once the last one is this old.
_SHARE_CHANGE_CLUSTER_DAYS = 7
# One side can count an option in contracts and the other in underlying shares.
_OPTION_QUANTITY_SCALES: tuple[Decimal, ...] = (Decimal(1), Decimal(100), Decimal("0.01"))

# Tolerance for "broker disagrees with override" comparisons. Brokers
# round and may differ by rounding noise from the user's stated total —
# below this fraction we treat the broker's value as effectively the
# same. 2% is wide enough to ignore typical rounding + small dividend
# reinvestment drift, narrow enough to catch real divergence ($1k on a
# $50k position).
_OVERRIDE_DRIFT_TOLERANCE: Decimal = Decimal("0.02")


def build_report(session: Session, today: date | None = None) -> DataQualityReportOut:
    """Compute every data-quality finding for the active book.

    `today` pins the two wall-clock-dependent finders — the staleness threshold
    and the backfill-anomaly window — so callers that need a REPRODUCIBLE report
    can get one. The v1 fixture generator is the reason this exists: it seeds
    fixed dates and stamps a fixed `generated_at`, but the finders were still
    reading the real clock, so the committed fixtures drifted on their own as
    the calendar advanced past a threshold.

    Defaults to the real clock, and deliberately derives each default the way
    the corresponding finder used to derive it (local `date.today()` for the
    backfill window, aware `datetime.now(UTC)` for staleness), so live API
    behavior is byte-for-byte unchanged.
    """
    backfill_end = date.today() if today is None else today
    stale_before = (
        datetime.now(UTC) if today is None else datetime.combine(today, time.min, tzinfo=UTC)
    ) - timedelta(days=7)

    findings: list[DataQualityFindingOut] = []
    findings.extend(_find_cost_basis_issues(session))
    findings.extend(_find_untickered_securities(session))
    findings.extend(_find_securities_without_prices(session))
    findings.extend(_find_anomalous_backfill_days(session, backfill_end))
    findings.extend(_find_stale_items(session, stale_before))
    findings.extend(_find_sparse_forward_snapshots(session))
    findings.extend(_find_overlapping_broker_connections(session))
    findings.extend(_find_missing_policy_benchmarks(session))
    findings.extend(_find_overrides_disagreeing_with_broker(session))
    findings.extend(_find_unconfirmed_option_direction(session))
    findings.extend(_find_contradicted_owner_rulings(session, today or date.today()))
    findings.extend(_find_contradicted_tax_choices(session))
    findings.extend(_find_unconfirmed_account_tax(session))
    findings.extend(_find_withdrawn_provider_rows(session))
    findings.extend(_find_unexplained_share_changes(session, backfill_end))

    counts: dict[str, int] = defaultdict(int)
    for f in findings:
        counts[f.severity] += 1

    return DataQualityReportOut(
        generated_at=datetime.now(UTC),
        findings=findings,
        summary_counts=dict(counts),
    )


# --- finders ---------------------------------------------------------------


@dataclass(frozen=True)
class _CostBasisBook:
    """What the cost-basis finders compare: the latest holdings and stored bases."""

    snapshot_date: date
    holdings: dict[cost_basis.PositionKey, tuple[HoldingSnapshot, Account, Security]]
    overrides: dict[cost_basis.PositionKey, cost_basis.OverrideBasis]
    lots: dict[cost_basis.PositionKey, cost_basis.LotsBasis]
    tax: dict[int, TaxTreatmentDetail]
    unrefreshed: frozenset[int]

    def severity(self, account_id: int, market_value: Decimal | None) -> str:
        """A wrong basis changes a tax bill only where gains are taxed. An
        unknown treatment counts as taxable until the owner says otherwise."""
        taxed = self.tax[account_id].treatment in ("taxable", "unknown")
        material = abs(market_value or Decimal(0)) >= cost_basis.MATERIAL_VALUE
        return WARNING if taxed and material else INFO


def _load_cost_basis_book(session: Session) -> _CostBasisBook | None:
    accts = active_account_ids(session)
    if not accts:
        return None
    latest_date = session.execute(
        select(func.max(HoldingSnapshot.snapshot_date)).where(HoldingSnapshot.account_id.in_(accts))
    ).scalar_one_or_none()
    if latest_date is None:
        return None
    rows = session.execute(
        select(HoldingSnapshot, Account, Security)
        .join(Account, Account.account_id == HoldingSnapshot.account_id)
        .join(Security, Security.security_id == HoldingSnapshot.security_id)
        .where(HoldingSnapshot.snapshot_date == latest_date)
        .where(HoldingSnapshot.account_id.in_(accts))
        .order_by(Account.account_id, Security.security_id)
    ).all()
    return _CostBasisBook(
        snapshot_date=latest_date,
        holdings={(h.account_id, h.security_id): (h, a, s) for h, a, s in rows},
        overrides={
            k: v for k, v in cost_basis.load_override_bases(session).items() if k[0] in accts
        },
        lots={k: v for k, v in cost_basis.load_lots_bases(session).items() if k[0] in accts},
        tax=account_tax_treatments(session),
        unrefreshed=unrefreshed_account_ids(session, latest_date),
    )


def _find_cost_basis_issues(session: Session) -> list[DataQualityFindingOut]:
    book = _load_cost_basis_book(session)
    if book is None:
        return []
    return [
        *_find_missing_cost_basis(book),
        *_find_wrong_broker_cost_basis(book),
        *_find_stale_cost_basis_overrides(session, book),
        *_find_stale_open_tax_lots(session, book),
    ]


def _position_context(h: HoldingSnapshot, a: Account, s: Security) -> dict[str, str]:
    return {
        "ticker": s.ticker or "unknown",
        "account_id": str(a.account_id),
        "account_name": a.name,
        "security_id": str(s.security_id),
        "security_name": s.name or "",
        "quantity": str(h.quantity),
        "institution_value": str(h.institution_value or ""),
        "institution_price": str(h.institution_price or ""),
        "override_endpoint": "/api/overrides/cost-basis",
    }


def _find_missing_cost_basis(book: _CostBasisBook) -> list[DataQualityFindingOut]:
    """Per-account holdings where the broker didn't provide cost basis AND
    neither an override nor imported lots supply it.
    """
    findings: list[DataQualityFindingOut] = []
    for key, (h, a, s) in book.holdings.items():
        if h.cost_basis is not None or h.quantity <= 0:
            continue
        if key in book.overrides or key in book.lots:
            continue
        ticker = s.ticker or "unknown"
        current_price = float(h.institution_price) if h.institution_price is not None else None
        price_hint = (
            f" Current price ≈ ${current_price:,.0f}/share." if current_price is not None else ""
        )
        findings.append(
            DataQualityFindingOut(
                category=MISSING_COST_BASIS,
                # Cash has no gain to tax.
                severity=INFO
                if is_cash_equivalent_security(s)
                else book.severity(a.account_id, h.institution_value),
                title=f"{ticker} in {a.name}: no cost basis from broker",
                detail=(
                    f"{float(h.quantity):,.2f} shares of {ticker} ({s.name or 'unnamed'}) "
                    f"in {a.name}, current value "
                    f"${float(h.institution_value or 0):,.0f}.{price_hint} "
                    f"The broker didn't supply cost basis through Plaid, so "
                    f"unrealized P&L can't be computed for this position."
                ),
                recommended_action=(
                    "Look up the total amount you paid (price × shares + fees) "
                    "from your brokerage statements or the Transactions page. "
                    "Enter it as TOTAL DOLLARS PAID. Once set, weighted-avg "
                    "cost and unrealized P&L will populate."
                ),
                context=_position_context(h, a, s),
            )
        )
    return findings


def _find_wrong_broker_cost_basis(book: _CostBasisBook) -> list[DataQualityFindingOut]:
    """Broker figures that are present but can't be right, and short options
    without their opening proceeds.
    """
    findings: list[DataQualityFindingOut] = []
    for key, (h, a, s) in book.holdings.items():
        if key in book.overrides or key in book.lots or is_cash_equivalent_security(s):
            continue
        reason = cost_basis.broker_basis_issue(
            h.cost_basis, h.institution_value, h.quantity, is_option=is_option_security(s)
        )
        if reason is None or (reason == cost_basis.MISSING and h.quantity > 0):
            continue  # a long without any basis is `_find_missing_cost_basis`
        ticker = s.ticker or "unknown"
        value = float(h.institution_value or 0)
        if reason == cost_basis.MISSING:
            category = SHORT_OPTION_MISSING_COST_BASIS
            title = f"{ticker} in {a.name}: short option without cost basis"
            detail = (
                f"You are short this option (current value ${value:,.0f}), but the broker "
                f"didn't report the premium you received, so its unrealized P&L can't be "
                f"computed."
            )
            action = f"To supply the premium, {_IMPORT_LOTS_HINT}."
        else:
            category = IMPLAUSIBLE_COST_BASIS
            title = f"{ticker} in {a.name}: broker cost basis looks wrong"
            detail = (
                f"The broker reports a total cost basis of ${float(h.cost_basis or 0):,.2f} for a "
                f"position worth ${value:,.0f}. Brokers send zero or a tiny figure when they "
                f"don't know the cost, usually after an account transfer. Unrealized P&L is "
                f"overstated until this is corrected."
            )
            action = f"Enter the total dollars paid as an override, or {_IMPORT_LOTS_HINT}."
        findings.append(
            DataQualityFindingOut(
                category=category,
                severity=book.severity(a.account_id, h.institution_value),
                title=title,
                detail=detail,
                recommended_action=action,
                context={**_position_context(h, a, s), "reason": reason},
            )
        )
    return findings


def _find_stale_cost_basis_overrides(
    session: Session, book: _CostBasisBook
) -> list[DataQualityFindingOut]:
    """Overrides whose shares were since bought, sold, or closed out.

    Compares quantities, so it works when the broker sends no cost basis at all.
    """
    findings: list[DataQualityFindingOut] = []
    for key, override in sorted(book.overrides.items()):
        row = book.holdings.get(key)
        if row is None or row[0].quantity == 0:
            finding = _closed_position_finding(
                session, book, key, STALE_COST_BASIS_OVERRIDE, "cost-basis override"
            )
            if finding is not None:
                findings.append(finding)
            continue
        covered = override.basis_quantity
        if key in book.lots or covered is None:
            continue  # lots win over the override, or there is nothing to compare
        h, a, s = row
        if not cost_basis.quantity_diverged(h.quantity, covered):
            continue
        ticker = s.ticker or "unknown"
        findings.append(
            DataQualityFindingOut(
                category=STALE_COST_BASIS_OVERRIDE,
                severity=book.severity(a.account_id, h.institution_value),
                title=f"{ticker} in {a.name}: cost-basis override is out of date",
                detail=(
                    f"The override was set for {float(covered):,.4f} shares"
                    f"{f' on {override.as_of_date}' if override.as_of_date else ''}, but the "
                    f"account now holds {float(h.quantity):,.4f}. Its total no longer matches "
                    f"the position, so cost basis and unrealized P&L are wrong."
                ),
                recommended_action=(
                    "On the Holdings page, update the total for the current shares (after a "
                    "split, only the share count changes). Or " + _IMPORT_LOTS_HINT + "."
                ),
                context={
                    **_position_context(h, a, s),
                    "basis_quantity": str(covered),
                    "override_source": override.source,
                    "reason": _QUANTITY_CHANGED,
                },
            )
        )
    return findings


def _find_stale_open_tax_lots(
    session: Session, book: _CostBasisBook
) -> list[DataQualityFindingOut]:
    """Imported lots that no longer add up to the held quantity."""
    findings: list[DataQualityFindingOut] = []
    for key, lots in sorted(book.lots.items()):
        row = book.holdings.get(key)
        if row is None or row[0].quantity == 0:
            finding = _closed_position_finding(
                session, book, key, STALE_OPEN_TAX_LOTS, "imported open tax lots"
            )
            if finding is not None:
                findings.append(finding)
            continue
        h, a, s = row
        if not cost_basis.quantity_diverged(h.quantity, lots.quantity):
            continue
        ticker = s.ticker or "unknown"
        findings.append(
            DataQualityFindingOut(
                category=STALE_OPEN_TAX_LOTS,
                severity=book.severity(a.account_id, h.institution_value),
                title=f"{ticker} in {a.name}: open tax lots don't match the position",
                detail=(
                    f"The {lots.lot_count} lot(s) imported as of {lots.as_of_date} add up to "
                    f"{float(lots.quantity):,.4f}, but the account now holds "
                    f"{float(h.quantity):,.4f}. Cost basis and unrealized P&L are wrong until "
                    f"the lots are imported again."
                ),
                recommended_action=(
                    "Download a new unrealized gain/loss file from the broker and "
                    + _IMPORT_LOTS_HINT
                    + "."
                ),
                context={
                    **_position_context(h, a, s),
                    "lots_quantity": str(lots.quantity),
                    "reason": _QUANTITY_CHANGED,
                },
            )
        )
    return findings


def _closed_position_finding(
    session: Session,
    book: _CostBasisBook,
    key: cost_basis.PositionKey,
    category: str,
    what: str,
) -> DataQualityFindingOut | None:
    """A stored basis for a position no longer held. Harmless today, but it
    would silently apply to the same security if it were bought again."""
    account_id, security_id = key
    if account_id in book.unrefreshed:
        return None  # absent because the connection didn't refresh, not because it closed
    account = session.get(Account, account_id)
    security = session.get(Security, security_id)
    if account is None or security is None:
        return None
    ticker = security.ticker or "unknown"
    action = (
        "Delete the override."
        if category == STALE_COST_BASIS_OVERRIDE
        else "Import the account's current lots with --replace-account to clear closed positions."
    )
    return DataQualityFindingOut(
        category=category,
        severity=INFO,
        title=f"{ticker} in {account.name}: {what} left on a closed position",
        detail=(
            f"{account.name} held no {ticker} on {book.snapshot_date}, but the app "
            f"still stores its {what}. If you buy {ticker} there again, the old cost would be used."
        ),
        recommended_action=action,
        context={
            "ticker": ticker,
            "account_id": str(account_id),
            "account_name": account.name,
            "security_id": str(security_id),
            "security_name": security.name or "",
            "reason": _POSITION_CLOSED,
        },
    )


def _find_untickered_securities(session: Session) -> list[DataQualityFindingOut]:
    """Securities Plaid returned without a recognizable ticker AND no user
    override has been set.

    Common causes: OCC option contracts (no ticker by design), mutual
    funds with internal codes, foreign listings yfinance doesn't carry.
    Doesn't affect today's valuation (Plaid provides current price) but
    blocks historical backfill for that position.
    """
    accts = active_account_ids(session)
    if not accts:
        return []
    latest_date = session.execute(
        select(func.max(HoldingSnapshot.snapshot_date)).where(HoldingSnapshot.account_id.in_(accts))
    ).scalar_one_or_none()
    if latest_date is None:
        return []

    overridden_security_ids = {
        ov.security_id for ov in session.execute(select(TickerOverride)).scalars().all()
    }

    rows = session.execute(
        select(Security, func.sum(HoldingSnapshot.institution_value))
        .join(HoldingSnapshot, HoldingSnapshot.security_id == Security.security_id)
        .where(HoldingSnapshot.snapshot_date == latest_date)
        .where(HoldingSnapshot.account_id.in_(accts))
        .where(Security.ticker.is_(None))
        .where(HoldingSnapshot.quantity > 0)
        .group_by(Security.security_id)
    ).all()

    findings: list[DataQualityFindingOut] = []
    for s, total_value in rows:
        if s.security_id in overridden_security_ids:
            continue
        findings.append(
            DataQualityFindingOut(
                category=UNTICKERED_SECURITY,
                severity=INFO,
                title=f"Security '{s.name or s.plaid_security_id}' has no ticker",
                detail=(
                    f"Plaid identified this security as "
                    f"{s.name or s.plaid_security_id!r} with no ticker symbol. "
                    f"Currently held value: ${float(total_value or 0):,.0f}. "
                    f"Common cause: OCC options contracts, mutual funds with "
                    f"non-public codes, or thinly traded foreign listings."
                ),
                recommended_action=(
                    "If this is a public security with a yfinance-compatible "
                    "ticker (e.g., 'AAPL', '7203.T' for Tokyo-listed Toyota), "
                    "enter it below and re-run the prices job. Leave blank for "
                    "true non-tickered instruments like options."
                ),
                context={
                    "security_id": str(s.security_id),
                    "plaid_security_id": s.plaid_security_id,
                    "security_name": s.name or "",
                    "override_endpoint": "/api/overrides/ticker",
                },
            )
        )
    return findings


def _find_securities_without_prices(session: Session) -> list[DataQualityFindingOut]:
    """Securities WITH a ticker but yfinance returned no price history.

    Distinct from untickered: these have a ticker we tried to fetch but
    couldn't resolve. Common cause: delisted issues, foreign-listed
    versions yfinance doesn't carry.
    """
    accts = active_account_ids(session)
    if not accts:
        return []
    latest_date = session.execute(
        select(func.max(HoldingSnapshot.snapshot_date)).where(HoldingSnapshot.account_id.in_(accts))
    ).scalar_one_or_none()
    if latest_date is None:
        return []

    held_securities = (
        session.execute(
            select(Security)
            .join(HoldingSnapshot, HoldingSnapshot.security_id == Security.security_id)
            .where(HoldingSnapshot.snapshot_date == latest_date)
            .where(HoldingSnapshot.account_id.in_(accts))
            .where(Security.ticker.is_not(None))
            .where(Security.is_cash_equivalent.is_(False))
            .where(HoldingSnapshot.quantity > 0)
            .group_by(Security.security_id)
        )
        .scalars()
        .all()
    )

    held_sids = [s.security_id for s in held_securities]
    priced_sids: set[int] = set()
    if held_sids:
        priced_sids = set(
            session.scalars(
                select(Price.security_id)
                .where(Price.security_id.in_(held_sids))
                .group_by(Price.security_id)
            ).all()
        )

    findings: list[DataQualityFindingOut] = []
    for s in held_securities:
        if s.security_id in priced_sids:
            continue
        findings.append(
            DataQualityFindingOut(
                category=NO_HISTORICAL_PRICES,
                severity=WARNING,
                title=f"{s.ticker}: no historical price data on file",
                detail=(
                    f"Ticker {s.ticker} ({s.name or 'unnamed'}) was fetched "
                    f"but yfinance returned no daily close prices. Without "
                    f"prices, transaction-walk backfill can't value this "
                    f"position on past dates — its weight in your historical "
                    f"portfolio curve is implicitly 0."
                ),
                recommended_action=(
                    "Re-run `python -m portfolio_tracker.jobs.prices "
                    "--start 2024-01-01`. If still empty, the symbol may be "
                    "a foreign listing yfinance doesn't carry."
                ),
                context={"ticker": s.ticker or "", "name": s.name or ""},
            )
        )
    return findings


def _find_anomalous_backfill_days(session: Session, end_date: date) -> list[DataQualityFindingOut]:
    """Days in the reconstructed series with implausibly large daily returns.

    These are flagged inside `_chain_twr` already (TWR is held flat for
    them) but we still want the user to see the dates and the size of the
    discontinuity so they can investigate the underlying transactions.

    `end_date` closes the 730-day lookback; `build_report` supplies it so the
    window can be pinned for reproducible reports.
    """
    start_date = end_date - timedelta(days=730)
    daily_value = assess_portfolio_window(session, start_date, end_date).daily_values
    if len(daily_value) < 2:
        return []
    daily_cf = _daily_external_cashflows(session, start_date, end_date)
    sorted_dates = sorted(daily_value.keys())

    findings: list[DataQualityFindingOut] = []
    for i in range(1, len(sorted_dates)):
        d_prev, d_curr = sorted_dates[i - 1], sorted_dates[i]
        v_prev = daily_value[d_prev]
        v_curr = daily_value[d_curr]
        if v_prev <= 0:
            continue
        cf = daily_cf.get(d_curr, Decimal(0))
        raw_return = (v_curr - v_prev - cf) / v_prev
        if abs(raw_return) <= _ABNORMAL_DAILY_RETURN:
            continue
        findings.append(
            DataQualityFindingOut(
                category=ANOMALOUS_BACKFILL_DAY,
                severity=WARNING,
                title=(
                    f"{d_curr.isoformat()}: reconstructed value jumped "
                    f"{float(raw_return) * 100:+.0f}% with no recorded cashflow"
                ),
                detail=(
                    f"On {d_curr.isoformat()}, the transaction-walk "
                    f"reconstruction shows the portfolio going from "
                    f"${float(v_prev):,.0f} to ${float(v_curr):,.0f} "
                    f"(net cashflow on this date: ${float(cf):,.0f}). "
                    f"That's {float(raw_return) * 100:+.0f}% in a day — "
                    f"almost certainly an unrecorded position transfer or "
                    f"a transaction Plaid didn't capture. The TWR is held "
                    f"flat for this day to avoid compounding noise."
                ),
                recommended_action=(
                    "Check the Transactions page for this date. If there "
                    "was an ACATS transfer, gifted stock, or intra-account "
                    "move that isn't reflected, you can ignore this; the "
                    "TWR accounts for it. If it's a true data error, "
                    "report to Plaid."
                ),
                context={
                    "date": d_curr.isoformat(),
                    "prev_value": str(v_prev),
                    "curr_value": str(v_curr),
                    "raw_return": str(raw_return),
                },
            )
        )
    # Cap the list so a noisy backfill doesn't drown the report.
    return findings[:25]


def _find_stale_items(session: Session, threshold: datetime) -> list[DataQualityFindingOut]:
    """Items not refreshed since `threshold` (a week ago, per `build_report`).

    Skips items the user has flagged as data-inactive — those are kept
    around for connection-slot reasons but explicitly aren't expected to
    influence the numbers, so a stale snapshot doesn't matter.
    """
    rows = (
        session.execute(
            select(Item)
            .where(Item.is_data_active.is_(True))
            .where((Item.last_refreshed_at.is_(None)) | (Item.last_refreshed_at < threshold))
        )
        .scalars()
        .all()
    )

    findings: list[DataQualityFindingOut] = []
    for item in rows:
        last = item.last_refreshed_at.isoformat() if item.last_refreshed_at is not None else "never"
        findings.append(
            DataQualityFindingOut(
                category=STALE_ITEM,
                severity=INFO,
                title=f"{item.institution_name or 'Unknown institution'}: stale item",
                detail=(
                    f"Last refreshed: {last}. Items go stale if the "
                    f"snapshot job hasn't run, or if the broker connection "
                    f"requires re-authentication."
                ),
                recommended_action=(
                    "Run `python -m portfolio_tracker.jobs.snapshot`. "
                    "If the run reports auth errors, re-link the Item via "
                    "the Accounts page."
                ),
                context={
                    "item_id": str(item.item_id),
                    "source": item.source,
                    "institution": item.institution_name or "",
                },
            )
        )
    return findings


def _find_sparse_forward_snapshots(session: Session) -> list[DataQualityFindingOut]:
    """Flag the early-stage state where the portfolio chart relies on backfill."""
    accts = active_account_ids(session)
    if not accts:
        return []
    distinct_dates = session.execute(
        select(func.count(func.distinct(HoldingSnapshot.snapshot_date))).where(
            HoldingSnapshot.account_id.in_(accts)
        )
    ).scalar_one()
    if distinct_dates >= 7:
        return []
    return [
        DataQualityFindingOut(
            category=SPARSE_FORWARD_SNAPSHOTS,
            severity=INFO,
            title=(f"Only {distinct_dates} day(s) of forward snapshots exist"),
            detail=(
                "The performance chart currently falls back to a 365-day "
                "transaction-walk reconstruction because we don't have "
                "enough observed snapshots to plot. Backfilled values are "
                "modeled from Plaid's transaction history and will drift "
                "on incomplete records."
            ),
            recommended_action=(
                "Schedule the snapshot job daily. After ~1 week of forward "
                "snapshots, the chart switches to observed data automatically."
            ),
            context={"distinct_snapshot_dates": str(distinct_dates)},
        )
    ]


def _latest_position_fingerprints(
    session: Session, account_ids: list[int]
) -> dict[int, frozenset[tuple[str, str]]]:
    """Batch-load latest non-zero position fingerprints across accounts in 1 query."""
    if not account_ids:
        return {}
    latest_subq = (
        select(
            HoldingSnapshot.account_id.label("account_id"),
            func.max(HoldingSnapshot.snapshot_date).label("latest_date"),
        )
        .where(HoldingSnapshot.account_id.in_(account_ids))
        .group_by(HoldingSnapshot.account_id)
        .subquery()
    )
    rows = session.execute(
        select(
            HoldingSnapshot.account_id,
            Security.ticker,
            Security.security_id,
            HoldingSnapshot.quantity,
        )
        .join(
            latest_subq,
            (HoldingSnapshot.account_id == latest_subq.c.account_id)
            & (HoldingSnapshot.snapshot_date == latest_subq.c.latest_date),
        )
        .join(Security, Security.security_id == HoldingSnapshot.security_id)
    ).all()
    grouped: dict[int, set[tuple[str, str]]] = {aid: set() for aid in account_ids}
    for acct_id, ticker, security_id, quantity in rows:
        if quantity and not (ticker or "").upper().startswith("CUR:"):
            grouped[acct_id].add(
                ((ticker or f"security:{security_id}").strip().upper(), f"{Decimal(quantity):.6f}")
            )
    return {aid: frozenset(items) for aid, items in grouped.items()}


def _find_overlapping_broker_connections(
    session: Session,
) -> list[DataQualityFindingOut]:
    """Flag one physical brokerage account reachable through two active items.

    When the same account is connected through two aggregators, it is
    snapshotted twice and every aggregation double-counts it. Two active items
    at the same institution are not evidence of that by themselves: a household
    can hold distinct accounts at one broker. The finding requires a concrete
    match between accounts of different items: the same account mask, or the
    same non-empty set of latest positions and quantities.
    """
    rows = (
        session.execute(select(Item).order_by(Item.institution_name, Item.source)).scalars().all()
    )

    by_institution: dict[str, list[Item]] = defaultdict(list)
    for item in rows:
        key = (item.institution_name or "").strip().lower()
        if not key or not item.is_data_active:
            continue
        by_institution[key].append(item)

    findings: list[DataQualityFindingOut] = []
    for group in by_institution.values():
        if len(group) <= 1:
            continue
        accounts = (
            session.execute(
                select(Account).where(Account.item_id.in_([item.item_id for item in group]))
            )
            .scalars()
            .all()
        )
        fingerprints = _latest_position_fingerprints(
            session, [account.account_id for account in accounts]
        )
        matches: list[tuple[Account, Account, str]] = []
        for index, left in enumerate(accounts):
            for right in accounts[index + 1 :]:
                if left.item_id == right.item_id:
                    continue
                if left.mask and right.mask and left.mask.strip() == right.mask.strip():
                    matches.append((left, right, "account_mask"))
                elif fingerprints[left.account_id] and (
                    fingerprints[left.account_id] == fingerprints[right.account_id]
                ):
                    matches.append((left, right, "identical_positions"))
        if not matches:
            continue
        sources = ", ".join(sorted({item.source for item in group}))
        pairs = ", ".join(
            f"#{left.account_id}/#{right.account_id} ({basis})" for left, right, basis in matches
        )
        findings.append(
            DataQualityFindingOut(
                category=OVERLAPPING_BROKER_CONNECTIONS,
                severity=WARNING,
                title=(
                    f"{group[0].institution_name}: the same account is connected via "
                    f"{sources} — data is being double-counted"
                ),
                detail=(
                    f"Matching accounts across active items: {pairs}. The same physical "
                    f"account is snapshotted by both connections, so holdings, "
                    f"transactions, V series, and trade analysis double-count it. Mark one "
                    f"of the duplicate items as data-inactive (PATCH "
                    f"/api/plaid/items/{{id}}/data-active) to keep the connection alive "
                    f"while excluding its data from aggregations."
                ),
                recommended_action=(
                    "Decide which aggregator should be the source of truth "
                    "(SnapTrade typically has more transaction history; "
                    "Plaid is more reliable for current-day holdings). Mark "
                    "the other one is_data_active=False on the Items page."
                ),
                context={
                    "institution": group[0].institution_name or "",
                    "active_item_ids": ",".join(str(item.item_id) for item in group),
                    "matched_account_pairs": pairs,
                    "sources": sources,
                },
            )
        )
    return findings


def _find_contradicted_owner_rulings(session: Session, today: date) -> list[DataQualityFindingOut]:
    """Report an owner ruling that stored evidence now contradicts."""
    findings: list[DataQualityFindingOut] = []
    contradictions = zero_value_ruling_contradictions(session, date.min, today)
    for account_id, reason in sorted(contradictions.items()):
        if reason == "account_missing":
            continue
        findings.append(
            DataQualityFindingOut(
                category=OWNER_RULING_CONTRADICTED,
                severity=ERROR,
                title=f"Account #{account_id}: zero-value ruling contradicted ({reason})",
                detail=(
                    f"Account #{account_id} is ruled a zero-value flow-through account, but "
                    f"the stored evidence shows {reason.replace('_', ' ')}. Returns for any "
                    f"window with that evidence fail closed until the ruling is reviewed."
                ),
                recommended_action=(
                    "Confirm whether the account now holds value, then update or remove "
                    "its entry in services/owner_rulings.py."
                ),
                context={"account_id": str(account_id), "reason": reason},
            )
        )
    inception_contradictions = inception_ruling_contradictions(session)
    for account_id, reason in sorted(inception_contradictions.items()):
        if reason == "account_missing":
            continue
        findings.append(
            DataQualityFindingOut(
                category=OWNER_RULING_CONTRADICTED,
                severity=ERROR,
                title=f"Account #{account_id}: inception ruling contradicted ({reason})",
                detail=(
                    f"Account #{account_id} has an owner-ruled open date, but stored evidence "
                    f"shows {reason.replace('_', ' ')}. Pre-inception zero-value exemptions "
                    f"fail closed until the ruling is reviewed."
                ),
                recommended_action=(
                    "Verify the account's actual open date, then update or remove "
                    "its entry in services/owner_rulings.py."
                ),
                context={"account_id": str(account_id), "reason": reason},
            )
        )
    return findings


def _find_contradicted_tax_choices(session: Session) -> list[DataQualityFindingOut]:
    """Report an owner tax choice that differs from the provider's explicit subtype."""
    findings: list[DataQualityFindingOut] = []
    for conflict in contradicted_tax_choices(session):
        used = conflict.choice if conflict.applied else conflict.provider_treatment
        findings.append(
            DataQualityFindingOut(
                category=TAX_CHOICE_CONTRADICTED,
                severity=WARNING,
                title=f"Account #{conflict.account_id}: tax type differs from the provider",
                detail=(
                    f"Your choice is {conflict.choice}, but the provider's account subtype "
                    f"means {conflict.provider_treatment}. The API reports {used}."
                    + (
                        ""
                        if conflict.applied
                        else " The choice was made on an earlier link of this account, so it "
                        "does not overrule the provider."
                    )
                ),
                recommended_action="Confirm the tax type on the Accounts page, or clear it there.",
                context={
                    "account_id": str(conflict.account_id),
                    "choice": conflict.choice,
                    "provider_treatment": conflict.provider_treatment,
                    "applied": str(conflict.applied).lower(),
                },
            )
        )
    return findings


def _find_unconfirmed_account_tax(session: Session) -> list[DataQualityFindingOut]:
    """Accounts whose tax type is unknown, or guessed from an ownership label."""
    details = account_tax_treatments(session)
    names = {
        account_id: name
        for account_id, name in session.execute(select(Account.account_id, Account.name)).all()
    }
    findings: list[DataQualityFindingOut] = []
    for account_id in sorted(valued_account_ids(session)):
        detail = details[account_id]
        if detail.confidence != "low" and detail.treatment != "unknown":
            continue
        name = names[account_id]
        unknown = detail.treatment == "unknown"
        # A 529 or an ISA is identified, but none of the choices describes it.
        named_plan = unknown and is_sheltered(detail) is True
        findings.append(
            DataQualityFindingOut(
                category=ACCOUNT_TAX_UNKNOWN if unknown else ACCOUNT_TAX_LOW_CONFIDENCE,
                severity=WARNING if unknown and not named_plan else INFO,
                title=f"{name}: tax type {'unknown' if unknown else 'not confirmed'}",
                detail=(
                    "The provider names a tax-advantaged plan that taxable, pre-tax, Roth and "
                    "HSA don't describe, so its value is reported as unknown."
                    if named_plan
                    else "The provider doesn't say how this account is taxed, so its value is "
                    "left out of every tax bucket and reported as unknown."
                    if unknown
                    else f"The account is treated as {detail.treatment} only because its name "
                    f"shows an owner and no tax shelter."
                ),
                recommended_action=(
                    "No action is needed unless one of the tax types on the Accounts page fits."
                    if named_plan
                    else "Confirm the tax type on the Accounts page."
                ),
                context={
                    "account_id": str(account_id),
                    "account_name": name,
                    "tax_treatment": detail.treatment,
                    "confidence": detail.confidence,
                },
            )
        )
    return findings


def _excluded_transaction_ids(session: Session) -> set[str]:
    """Rows the owner removed on purpose, where that table exists."""
    if not inspect(session.connection()).has_table("transaction_exclusions"):
        return set()
    return set(
        session.scalars(text("SELECT plaid_investment_transaction_id FROM transaction_exclusions"))
    )


def _find_withdrawn_provider_rows(session: Session) -> list[DataQualityFindingOut]:
    """Stored rows that Plaid's latest complete delivery no longer contains."""
    accts = active_account_ids(session)
    withdrawn = {
        account_id: (item_id, ids)
        for item_id, by_account in latest_withdrawn_record_ids(session).items()
        for account_id, ids in by_account.items()
        if account_id in accts
    }
    if not withdrawn:
        return []
    live = set(
        session.scalars(
            select(InvestmentTransaction.plaid_investment_transaction_id).where(
                InvestmentTransaction.plaid_investment_transaction_id.in_(
                    [record_id for _, ids in withdrawn.values() for record_id in ids]
                )
            )
        )
    ) - _excluded_transaction_ids(session)
    findings: list[DataQualityFindingOut] = []
    for account_id, (item_id, ids) in sorted(withdrawn.items()):
        remaining = [record_id for record_id in ids if record_id in live]
        if not remaining:
            continue
        findings.append(
            DataQualityFindingOut(
                category=PROVIDER_WITHDRAWN_TRANSACTIONS,
                severity=WARNING,
                title=(
                    f"Account #{account_id}: {len(remaining)} stored transaction(s) "
                    "no longer delivered by Plaid"
                ),
                detail=(
                    "Plaid's latest complete delivery of this account's retention range "
                    "does not contain these stored rows. Plaid can withdraw a row it "
                    "delivered earlier, for example when it replaces it under a new ID. "
                    "The stored rows still count in history and returns."
                ),
                recommended_action=(
                    "Compare each row with the broker's activity. Keep a real trade; "
                    "remove a duplicate or cancelled row through the correction workflow."
                ),
                context={
                    "account_id": str(account_id),
                    "item_id": str(item_id),
                    "record_ids": ",".join(remaining),
                },
            )
        )
    return findings


def _find_unexplained_share_changes(session: Session, today: date) -> list[DataQualityFindingOut]:
    """Snapshot share changes that the recorded transactions do not explain.

    A trade dated D shows on the first snapshot that carries market day D or
    later (see `services/market_day.py`). An account's first snapshot is the
    baseline, and a day without rows for an account is missing data. Quantities are split-normalized and summed per
    ticker, so two security records of one ticker are one position.
    """
    accts = active_account_ids(session)
    if not accts:
        return []
    snapshot_rows = session.execute(
        select(
            HoldingSnapshot.account_id,
            HoldingSnapshot.snapshot_date,
            HoldingSnapshot.security_id,
            HoldingSnapshot.quantity,
            HoldingSnapshot.institution_value,
        ).where(HoldingSnapshot.account_id.in_(accts))
    ).all()
    transactions = list(
        session.scalars(
            select(InvestmentTransaction).where(
                InvestmentTransaction.account_id.in_(accts),
                InvestmentTransaction.security_id.is_not(None),
            )
        )
    )
    security_ids = {row.security_id for row in snapshot_rows} | {
        tx.security_id for tx in transactions if tx.security_id is not None
    }
    positions: dict[int, tuple[str, bool] | None] = {}
    for sid, ticker, is_cash, security_type, contract_json in session.execute(
        select(
            Security.security_id,
            Security.ticker,
            Security.is_cash_equivalent,
            Security.type,
            Security.option_contract_json,
        ).where(Security.security_id.in_(security_ids))
    ):
        label = (ticker or "").strip().upper()
        positions[sid] = (
            None
            if is_cash or label.startswith("CUR:")
            else (
                label or f"security:{sid}",
                security_type in ("option", "derivative")
                or contract_json is not None
                or option_from_occ(label) is not None,
            )
        )
    splits = load_split_factors(session, security_ids)

    dates_by_account: dict[int, set[date]] = defaultdict(set)
    quantity: dict[tuple[int, str], dict[date, Decimal]] = defaultdict(lambda: defaultdict(Decimal))
    value: dict[tuple[int, str], dict[date, Decimal]] = defaultdict(lambda: defaultdict(Decimal))
    is_option: dict[str, bool] = {}
    for account_id, snapshot_date, sid, qty, institution_value in snapshot_rows:
        dates_by_account[account_id].add(snapshot_date)
        position = positions.get(sid)
        if position is None:
            continue
        key = (account_id, position[0])
        is_option[position[0]] = position[1]
        quantity[key][snapshot_date] += Decimal(qty) * splits.factor_after(sid, snapshot_date)
        if institution_value is not None:
            value[key][snapshot_date] += Decimal(institution_value)
    account_dates = {account_id: sorted(dates) for account_id, dates in dates_by_account.items()}
    # A snapshot holds the end of the market day it carries, so a trade dated D
    # shows in the first snapshot carrying D or later.
    carried = snapshot_market_days(session, accts, date.min, date.max)
    account_days = {
        account_id: [
            carried.get((account_id, label), label - timedelta(days=1)) for label in labels
        ]
        for account_id, labels in account_dates.items()
    }

    traded: dict[tuple[int, str], dict[date, Decimal]] = defaultdict(lambda: defaultdict(Decimal))
    superseded = superseded_share_transfer_ids(transactions)
    for tx in transactions:
        position = positions.get(tx.security_id) if tx.security_id is not None else None
        delta = transaction_quantity_delta(tx)
        dates = account_dates.get(tx.account_id)
        days = account_days.get(tx.account_id)
        if (
            position is None
            or delta is None
            or not dates
            or not days
            or tx.plaid_investment_transaction_id in superseded
            or tx.date <= days[0]
        ):
            continue
        index = bisect_left(days, tx.date)
        if index == len(days):
            continue
        is_option[position[0]] = position[1]
        traded[(tx.account_id, position[0])][dates[index]] += delta * splits.factor_after(
            tx.security_id, tx.date
        )

    settled_before = today - timedelta(days=_SHARE_CHANGE_CLUSTER_DAYS)
    findings: list[DataQualityFindingOut] = []
    for key in sorted(set(quantity) | set(traded)):
        account_id, ticker = key
        dates = account_dates[account_id]
        held = quantity[key]
        changes = [
            (
                current,
                # A feed without option direction stores a short as long until
                # the direction job flips it; that flip is no trade.
                Decimal(0)
                if is_option[ticker] and held.get(previous) and held.get(current) == -held[previous]
                else held.get(current, Decimal(0)) - held.get(previous, Decimal(0)),
            )
            for previous, current in pairwise(dates)
        ]
        moves = [
            (current, shares, traded[key].get(current, Decimal(0)))
            for current, shares in changes
            if shares or traded[key].get(current)
        ]
        clusters: list[list[tuple[date, Decimal, Decimal]]] = []
        for move in moves:
            if clusters and (move[0] - clusters[-1][-1][0]).days <= _SHARE_CHANGE_CLUSTER_DAYS:
                clusters[-1].append(move)
            else:
                clusters.append([move])
        for cluster in clusters:
            if cluster[-1][0] > settled_before:
                continue
            shares = sum((move[1] for move in cluster), Decimal(0))
            trades = sum((move[2] for move in cluster), Decimal(0))
            # The same feed shows a short sale of X as +X, so either sign matches.
            scales = (
                (*_OPTION_QUANTITY_SCALES, *(-scale for scale in _OPTION_QUANTITY_SCALES))
                if is_option[ticker]
                else (Decimal(1),)
            )
            residual = min((shares - scale * trades for scale in scales), key=abs)
            if residual == 0:
                continue
            first_index = dates.index(cluster[0][0])
            unit_price = next(
                (
                    value[key][day] / quantity[key][day]
                    for day in reversed(dates[first_index - 1 : dates.index(cluster[-1][0]) + 1])
                    if quantity[key].get(day) and day in value[key]
                ),
                None,
            )
            if unit_price is not None and abs(residual * unit_price) < (
                UNEXPLAINED_SHARE_CHANGE_MIN_VALUE
            ):
                continue
            changed_on = cluster[0][0]
            findings.append(
                DataQualityFindingOut(
                    category=UNEXPLAINED_SHARE_CHANGE,
                    severity=WARNING,
                    title=(
                        f"{ticker} in account #{account_id}: shares changed on "
                        f"{changed_on.isoformat()} without a matching trade"
                    ),
                    detail=(
                        f"Snapshots from {changed_on.isoformat()} to "
                        f"{cluster[-1][0].isoformat()} change the position by "
                        f"{residual.normalize():+f} shares more than the recorded transactions do. "
                        "A trade the provider never delivered makes position performance "
                        "read a sale as a total loss or a purchase as a gain."
                    ),
                    recommended_action=(
                        "Compare the broker's activity for these dates with the Transactions "
                        "page, and record the missing trade or transfer."
                    ),
                    context={
                        "account_id": str(account_id),
                        "ticker": ticker,
                        "date": changed_on.isoformat(),
                        "shares": f"{residual.normalize():f}",
                    },
                )
            )
    return findings


def _find_missing_policy_benchmarks(
    session: Session,
) -> list[DataQualityFindingOut]:
    """Flag policy tickers with no rows in the `benchmarks` table.

    The synthetic policy line is the user's intended allocation valued
    at historical benchmark closes. If a policy ticker has no benchmark
    data (because the user added it after the last benchmarks-job run),
    the policy series silently renormalizes around the missing weight
    — which produces an approximated (not zero, but not exact) line.
    Run `python -m portfolio_tracker.jobs.benchmarks --start <date>` to
    fix.
    """
    policy_tickers = (
        session.execute(select(PolicyWeight.ticker).where(PolicyWeight.weight_bps > 0))
        .scalars()
        .all()
    )
    if not policy_tickers:
        return []

    found_symbols = set(
        session.execute(select(Benchmark.symbol).where(Benchmark.symbol.in_(policy_tickers)))
        .scalars()
        .all()
    )
    missing = [t for t in policy_tickers if t not in found_symbols]
    if not missing:
        return []

    return [
        DataQualityFindingOut(
            category=MISSING_POLICY_BENCHMARK,
            severity=WARNING,
            title=(f"Policy benchmark missing for: {', '.join(missing)}"),
            detail=(
                f"Your policy weights reference {len(missing)} ticker(s) "
                f"({', '.join(missing)}) that have no rows in the "
                f"`benchmarks` table. The synthetic-policy line on the "
                f"performance chart renormalizes around the missing "
                f"weights so the line still represents 100% deployed "
                f"capital, but it's an approximation of your true policy "
                f"mix until those benchmarks are pulled."
            ),
            recommended_action=(
                "Run `python -m portfolio_tracker.jobs.benchmarks "
                "--start 2024-01-01`. The benchmarks job pulls every "
                "ticker referenced in policy_weights automatically."
            ),
            context={"missing_tickers": ",".join(missing)},
        )
    ]


def _find_overrides_disagreeing_with_broker(
    session: Session,
) -> list[DataQualityFindingOut]:
    """Fires when a CostBasisOverride exists AND the broker now reports a
    plausible cost basis on the same (account, security) that disagrees
    with the user's override.

    Common trigger: SoFi via Plaid used to omit cost basis entirely, so
    the user entered an override. Months later Plaid backfills cost basis
    on SoFi's side; the override silently keeps winning even though the
    broker now has its own value. This finding surfaces the disagreement
    so the user can pick: trust the broker (delete the override), or
    keep the override (acknowledge and ignore).

    We compare against the most recent `holdings_snapshots.cost_basis`
    for the (account, security). Broker values of zero or NULL are
    treated as "broker doesn't have it" and skipped — the override is
    still the only source of truth in that case. The drift tolerance
    accounts for broker rounding + small in-period reinvestment that the
    user's static override wouldn't reflect.

    Severity is `info` rather than `warning`: a disagreement isn't a
    bug, just a decision point. The user may well prefer their override
    (e.g., they enriched ACATS-in cost with carryover from another
    broker). The finding's recommended_action is to reconcile, not to
    delete.
    """
    accts = active_account_ids(session)
    if not accts:
        return []

    overrides = session.execute(select(CostBasisOverride)).scalars().all()
    if not overrides:
        return []

    latest_date = session.execute(
        select(func.max(HoldingSnapshot.snapshot_date)).where(HoldingSnapshot.account_id.in_(accts))
    ).scalar_one_or_none()
    if latest_date is None:
        return []

    # Build a fast lookup: (account_id, security_id) -> (broker_cb, qty, value, ticker, account_name, security_name)
    snap_rows = session.execute(
        select(
            HoldingSnapshot.account_id,
            HoldingSnapshot.security_id,
            HoldingSnapshot.cost_basis,
            HoldingSnapshot.quantity,
            HoldingSnapshot.institution_value,
            Security.ticker,
            Security.name,
            Account.name,
        )
        .join(Security, Security.security_id == HoldingSnapshot.security_id)
        .join(Account, Account.account_id == HoldingSnapshot.account_id)
        .where(HoldingSnapshot.snapshot_date == latest_date)
        .where(HoldingSnapshot.account_id.in_(accts))
    ).all()
    by_key = {(row[0], row[1]): row[2:] for row in snap_rows}
    lots = cost_basis.load_lots_bases(session)

    findings: list[DataQualityFindingOut] = []
    for ov in overrides:
        row = by_key.get((ov.account_id, ov.security_id))
        if row is None:
            continue  # no longer held: `_find_stale_cost_basis_overrides` reports it
        if (ov.account_id, ov.security_id) in lots:
            continue  # imported lots win over both sides
        broker_cb, qty, value, ticker, security_name, account_name = row
        if broker_cb is None:
            continue  # broker still doesn't have it; override is the only source
        broker_cb_dec = Decimal(broker_cb)
        if broker_cb_dec <= 0:
            continue  # $0 or negative is broker's "I don't have this" signal
        override_dec = Decimal(ov.total_cost_basis)
        if override_dec <= 0:
            continue  # safety; should never happen
        # Fractional drift against the larger value — symmetric.
        denom = max(override_dec, broker_cb_dec)
        drift = abs(broker_cb_dec - override_dec) / denom
        if drift <= _OVERRIDE_DRIFT_TOLERANCE:
            continue
        ticker_label = ticker or "unknown"
        findings.append(
            DataQualityFindingOut(
                category=OVERRIDE_DISAGREES_WITH_BROKER,
                severity=INFO,
                title=(f"{ticker_label} in {account_name}: override and broker disagree"),
                detail=(
                    f"Your override says ${float(override_dec):,.0f} total "
                    f"cost basis, but the broker now reports "
                    f"${float(broker_cb_dec):,.0f} "
                    f"(drift {float(drift) * 100:.1f}%). "
                    f"Source: {ov.source}. "
                    f"Position currently {float(qty or 0):,.4f} sh worth "
                    f"${float(value or 0):,.0f}. "
                    f"The override is still being used everywhere; "
                    f"this is just a heads-up."
                ),
                recommended_action=(
                    "Reconcile: if the broker is now correct (e.g., SoFi "
                    "finally backfilled Plaid cost basis), delete the "
                    "override at /api/overrides/cost-basis/{account_id}/"
                    "{security_id}. If your override is the right number "
                    "(ACATS carryover, manual reconciliation), no action "
                    "needed — note the broker disagrees so future re-syncs "
                    "don't surprise you."
                ),
                context={
                    "ticker": ticker_label,
                    "account_id": str(ov.account_id),
                    "account_name": account_name,
                    "security_id": str(ov.security_id),
                    "security_name": security_name or "",
                    "override_value": str(override_dec),
                    "broker_value": str(broker_cb_dec),
                    "drift_pct": f"{float(drift) * 100:.2f}",
                    "override_source": ov.source,
                    "override_endpoint": "/api/overrides/cost-basis",
                },
            )
        )
    return findings


def _find_unconfirmed_option_direction(session: Session) -> list[DataQualityFindingOut]:
    """Option rows from a feed that omits long/short, graded by trade evidence.

    A positive quantity is only trusted as long when broker fills reconcile to a
    long of the same size. Anything unproven is reported, never guessed.
    """
    accts = active_account_ids(session)
    latest = (
        session.execute(
            select(func.max(HoldingSnapshot.snapshot_date)).where(
                HoldingSnapshot.account_id.in_(accts)
            )
        ).scalar_one_or_none()
        if accts
        else None
    )
    if latest is None:
        return []
    masks = {
        account_id: mask
        for account_id, mask in session.execute(
            select(Account.account_id, Account.mask).where(Account.account_id.in_(accts))
        )
    }
    findings: list[DataQualityFindingOut] = []
    for item in examine_option_rows(session, latest, accts):
        short_held = item.row.quantity < 0
        verdict = item.result.verdict
        ctx = {
            "account_mask": str(masks.get(item.account_id) or ""),
            "contract": item.symbol,
            "verdict": verdict.value,
            "evidence": item.result.detail,
        }
        if short_held and verdict is Verdict.SHORT_CONFIRMED:
            findings.append(
                DataQualityFindingOut(
                    category=OPTION_DIRECTION,
                    severity=INFO,
                    title=f"Short {item.symbol} inferred from broker fills",
                    detail="The feed reported this option without a side. Account fills "
                    "net to the held size as a short, so the sign was corrected.",
                    context=ctx,
                )
            )
        elif short_held and verdict is Verdict.LONG_CONFIRMED:
            findings.append(
                DataQualityFindingOut(
                    category=OPTION_DIRECTION,
                    severity=ERROR,
                    title=f"{item.symbol} is stored short but fills show a long",
                    detail="A stored short sign contradicts the broker fills.",
                    recommended_action="Remove the short-call override or verify with the broker.",
                    context=ctx,
                )
            )
        elif not short_held and verdict is Verdict.SHORT_CONFIRMED:
            findings.append(
                DataQualityFindingOut(
                    category=OPTION_DIRECTION,
                    severity=ERROR,
                    title=f"{item.symbol} is stored long but fills show a short",
                    detail="Re-run the option direction job to apply the proven sign.",
                    recommended_action="python -m portfolio_tracker.jobs.reconcile_option_direction",
                    context=ctx,
                )
            )
        elif not short_held and verdict is not Verdict.LONG_CONFIRMED:
            findings.append(
                DataQualityFindingOut(
                    category=OPTION_DIRECTION,
                    severity=WARNING,
                    title=f"Direction of {item.symbol} is unconfirmed",
                    detail="The feed gives no long/short side and broker fills cannot "
                    f"establish it ({item.result.detail}). The position is shown as long.",
                    recommended_action="Verify the side with the broker. If it is short, "
                    "register it with jobs.register_plaid_short_calls.",
                    context=ctx,
                )
            )
    return findings


# --- post-refresh state-transition diff (value-free, no snooze ledger) ------

_ACTIONABLE_SEVERITIES: frozenset[str] = frozenset({WARNING, ERROR})

# Only non-holding, non-monetary structural identifiers are emitted verbatim.
# Identity fields that could name a holding or institution are hashed so logs
# and the local state file never expose positions, balances, or broker names.
_SAFE_CONTEXT_KEYS: tuple[str, ...] = (
    "account_id",
    "item_id",
    "security_id",
    "source",
    "date",
    "reason",
    "active_item_ids",
)
# `contract` and `account_mask` identify option-direction findings, which carry
# no `account_id`/`security_id`; without them distinct contracts share one key.
_HASHED_CONTEXT_KEYS: tuple[str, ...] = (
    "ticker",
    "symbol",
    "missing_tickers",
    "contract",
    "account_mask",
    "plaid_security_id",
    "institution",
    "name",
    "record_ids",
)


@dataclass(frozen=True)
class DataQualityTransition:
    """State-transition diff of actionable (`warning`/`error`) findings."""

    active_keys: tuple[str, ...]
    new_keys: tuple[str, ...]
    resolved_keys: tuple[str, ...]
    new_by_category: dict[str, int]
    active_by_category: dict[str, int]
    baseline_initialized: bool


def finding_key(finding: DataQualityFindingOut) -> str:
    """Return a deterministic, value-free, holding-free key for one finding."""
    parts = [finding.category, finding.severity]
    for key in _SAFE_CONTEXT_KEYS:
        val = finding.context.get(key)
        if val:
            parts.append(f"{key}={val}")
    hashed_inputs = [
        f"{key}={finding.context[key]}" for key in _HASHED_CONTEXT_KEYS if finding.context.get(key)
    ]
    if hashed_inputs:
        digest = hashlib.sha256("|".join(hashed_inputs).encode("utf-8")).hexdigest()[:12]
        parts.append(f"ref={digest}")
    return "|".join(parts)


def _load_previous_keys(state_path: Path) -> frozenset[str] | None:
    """Return the stored active keys, or None when no usable baseline exists.

    A missing, unreadable, non-JSON, or malformed state file is treated as "no
    baseline" so one bad write cannot fail every later refresh.
    """
    try:
        raw: object = json.loads(state_path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, ValueError):
        return None
    if not isinstance(raw, dict):
        return None
    stored = cast("dict[str, object]", raw).get("active_keys")
    if not isinstance(stored, list):
        return None
    items = cast("list[object]", stored)
    keys = [item for item in items if isinstance(item, str)]
    if len(keys) != len(items):
        return None
    return frozenset(keys)


def diff_and_persist_findings(
    report: DataQualityReportOut,
    state_path: Path,
    *,
    as_of: date,
) -> DataQualityTransition:
    """Compare actionable findings against the prior run and atomically save state.

    Stores only active finding keys (no `dismissed_until` or snooze ledger).
    Intentional exceptions belong exclusively in `services/owner_rulings.py`.
    """
    actionable = [f for f in report.findings if f.severity in _ACTIONABLE_SEVERITIES]
    current_map: dict[str, str] = {}
    for finding in actionable:
        current_map[finding_key(finding)] = finding.category
    current_keys = frozenset(current_map)

    loaded = _load_previous_keys(state_path)
    baseline_initialized = loaded is None
    previous_keys: frozenset[str] = loaded if loaded is not None else frozenset()

    new_keys = tuple(sorted(current_keys - previous_keys)) if not baseline_initialized else ()
    resolved_keys = tuple(sorted(previous_keys - current_keys)) if not baseline_initialized else ()

    new_by_category: dict[str, int] = defaultdict(int)
    for key in new_keys:
        new_by_category[current_map[key]] += 1

    active_by_category: dict[str, int] = defaultdict(int)
    for key in current_keys:
        active_by_category[current_map[key]] += 1

    payload = {
        "schema_version": 1,
        "as_of": as_of.isoformat(),
        "active_keys": sorted(current_keys),
    }
    state_path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = state_path.with_suffix(state_path.suffix + ".tmp")
    tmp_path.write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8")
    tmp_path.replace(state_path)

    return DataQualityTransition(
        active_keys=tuple(sorted(current_keys)),
        new_keys=new_keys,
        resolved_keys=resolved_keys,
        new_by_category=dict(sorted(new_by_category.items())),
        active_by_category=dict(sorted(active_by_category.items())),
        baseline_initialized=baseline_initialized,
    )

"""Single daily account ledger and dollar error budget for all return services.

Every return, risk, attribution, weekly-value, benchmark-estimate, and daily
cache calculation reads this module. For each active account and market day,
``build_account_ledger`` produces one ``AccountDay`` carrying split-normalized
positions and values, USD cash, total value, valuation method (``snapshot``,
``carried``, ``rebuilt``, or ``statement``), ``error_usd``, and ``LedgerFault``
items. ``assess_portfolio_window`` enforces one dollar conservation identity
per account (``delta_value = price_gain + income + external_flows + residual``)
and one error budget (``error_usd < 0.001 * assets_usd``).

Raw Provider Data Normalizations (Immutable Source, Query-Time Only)
--------------------------------------------------------------------
Stored database rows (``holdings_snapshots``, ``investment_transactions``,
``account_valuation_observations``, ``prices``, ``securities``) are never
mutated. Every query-time interpretation of provider accounting quirks is
centralized here (plus ``external_flow_ledger.superseded_share_transfer_ids``),
recorded on ``AccountLedger.adjustments`` as a typed ``LedgerAdjustment``, and
policed by the per-account dollar conservation bridge:

1. ``superseded_acats_duplicate``: skip bare ``transfer`` / transfer-shaped
   ``fee`` duplicates within 5 days of an explicit ACATS row.
2. ``duplicate_option_fill_collapsed``: skip re-ingested copies of an option
   fill differing only by ``1x`` vs ``100x`` unit scale.
3. ``paired_drip_rei``: debit cash for non-cash ``cash/rei`` rows paired within
   3 days with a ``cash/dividend`` credit (exact or foreign-tax-netted ADR).
4. ``acats_margin_journal_ignored``: treat security-less ``transfer`` rows
   containing ``"margin balance"`` as ``$0`` cash delta (sub-ledger journal).
5. ``option_sign_inferred``: infer short option sign from confirmed broker
   fills on known direction-omitting institutions.
6. ``inferred_drip_shares``: infer missing DRIP share additions when matched
   ``cash/dividend`` + ``cash/withdrawal`` rows correspond to a snapshot share
   jump.
7. ``settled_market_session_carry_anchor``: anchor a carried snapshot gap on
   the prior settled US market session when a weekend/holiday snapshot holds
   pending deposit cash that settles on the next market day.
"""

from __future__ import annotations

import re
from bisect import bisect_left
from collections import defaultdict
from collections.abc import Iterable, Sequence
from dataclasses import dataclass, field, replace
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from typing import Literal, NamedTuple, cast

from sqlalchemy import select
from sqlalchemy.orm import Session

from portfolio_tracker.models import (
    INVESTMENT_ACCOUNT_TYPES,
    Account,
    AccountValuationObservation,
    AccountValuationSourceKind,
    HoldingSnapshot,
    InvestmentTransaction,
    InvestmentTransactionType,
    Item,
    Price,
    Security,
    TickerOverride,
    is_non_investment_subtype,
)
from portfolio_tracker.schemas import PerformanceRebuiltAccount
from portfolio_tracker.services import external_flow_ledger, owner_rulings
from portfolio_tracker.services._price_series import SortedPriceSeries
from portfolio_tracker.services._session_cache import get_session_cache
from portfolio_tracker.services.account_valuations import (
    stored_account_valuation_observation_payload,
)
from portfolio_tracker.services.active_items import active_account_ids
from portfolio_tracker.services.market_day import (
    benchmark_source_date,
    is_us_market_session,
    observation_market_day,
    observation_preference,
    observations_carrying_clause,
    snapshot_captures,
    snapshot_market_days,
)
from portfolio_tracker.services.option_contracts import occ_has_adjusted_root, option_from_occ
from portfolio_tracker.services.option_direction import (
    OptionTrade,
    Verdict,
    is_direction_omitting,
    normalize_symbol,
    reconcile_direction,
)
from portfolio_tracker.services.owner_rulings import (
    ZeroValueDateRules,
    build_zero_value_date_rules,
)
from portfolio_tracker.services.revision import get_portfolio_revision
from portfolio_tracker.services.revision_cache import domain_cache
from portfolio_tracker.services.splits import SplitFactors, load_split_factors

FAULT_TOLERANCE_SHARE = Decimal("0.001")
LEDGER_ERROR_BUDGET_EXCEEDED = "error_budget_exceeded"
BROAD_INDEX_ETF_TICKERS: frozenset[str] = frozenset({"VTI", "VOO", "SPY", "IVV", "RSP"})

LedgerMethod = Literal["snapshot", "carried", "rebuilt", "statement"]
BoundaryProvenance = Literal[
    "observed_complete_snapshot", "observed_account_valuation", "modeled_transaction_walkback"
]
AdjustmentKind = Literal[
    "superseded_acats_duplicate",
    "duplicate_option_fill_collapsed",
    "paired_drip_rei",
    "acats_margin_journal_ignored",
    "option_sign_inferred",
    "inferred_drip_shares",
    "settled_market_session_carry_anchor",
]

_ZERO = Decimal(0)
_CASH_ONLY_TOLERANCE, _CASH_ONLY_SHARE = Decimal(1), Decimal("0.001")
_MIN_MARK_TO_BROKER, _MAX_MARK_TO_BROKER = Decimal("2") / Decimal("3"), Decimal("1.5")
_MAX_FRESH_PRICE_DAYS, _MAX_CARRY_PRICE_DAYS = 5, 14
_OPTION_MULTIPLIER = Decimal(100)
_CASH_TICKERS = frozenset({"CUR:USD", "USD", "USD CASH"})
_STATEMENT_SOURCE_KINDS = frozenset(
    {
        AccountValuationSourceKind.BROKERAGE_STATEMENT.value,
        AccountValuationSourceKind.PROVIDER_EXPORT.value,
    }
)
_SHARE_MOVING_CASH_SUBTYPES = frozenset(
    {
        "external_asset_transfer_in",
        "external_asset_transfer_out",
        "optionassignment",
        "optionexpiration",
        "rei",
    }
)
_OPTION_LIFECYCLE_SUBTYPES = frozenset({"optionassignment", "optionexpiration"})
_INFLOW_INTERNAL_CASH_SUBTYPES = frozenset({"deposit", "contribution", "rollover", "wire", "ach"})
_OUTFLOW_INTERNAL_CASH_SUBTYPES = frozenset({"withdrawal", "distribution"})
_DRIP_SHARE_COUNT_RE = re.compile(
    r"dividend reinvestment purchase of\s+(\d+(?:\.\d+)?)\s+share", re.IGNORECASE
)


@dataclass(frozen=True)
class LedgerFault:
    account_id: int
    kind: str
    start_date: date
    end_date: date
    amount_usd: Decimal
    detail: str


@dataclass(frozen=True)
class LedgerAdjustment:
    """Traceable query-time normalization applied to immutable raw provider records."""

    account_id: int
    kind: AdjustmentKind
    date: date
    detail: str
    source_record_id: str | None = None


@dataclass(frozen=True)
class AccountDay:
    account_id: int
    day: date
    positions: dict[str, Decimal]
    position_values: dict[str, Decimal]
    cash: Decimal
    value: Decimal
    method: LedgerMethod
    error_usd: Decimal
    faults: tuple[LedgerFault, ...] = ()
    observation_key: str | None = None
    unbounded: bool = False


@dataclass(frozen=True)
class InferredDripEvent:
    account_id: int
    date: date
    holding_key: str
    quantity_delta: Decimal
    capital_flow: Decimal


@dataclass(frozen=True)
class AccountPeriodBridge:
    account_id: int
    opening_value: Decimal = _ZERO
    ending_value: Decimal = _ZERO
    delta_value: Decimal = _ZERO
    price_gain: Decimal = _ZERO
    income: Decimal = _ZERO
    external_flows: Decimal = _ZERO
    residual: Decimal = _ZERO
    opening_error_usd: Decimal = _ZERO
    ending_error_usd: Decimal = _ZERO
    flow_residual_usd: Decimal = _ZERO
    total_error_usd: Decimal = _ZERO
    unbounded: bool = False
    faults: tuple[LedgerFault, ...] = ()


@dataclass(frozen=True)
class PortfolioWindowAssessment:
    start_date: date
    end_date: date
    valuation_account_ids: tuple[int, ...]
    daily_values: dict[date, Decimal] = field(
        default_factory=lambda: cast("dict[date, Decimal]", {})
    )
    daily_provenance: dict[date, BoundaryProvenance] = field(
        default_factory=lambda: cast("dict[date, BoundaryProvenance]", {})
    )
    opening_observation_keys: tuple[str, ...] = ()
    ending_observation_keys: tuple[str, ...] = ()
    earliest_observed_date: date | None = None
    assets_usd: Decimal = _ZERO
    error_usd: Decimal = _ZERO
    error_share: Decimal | None = None
    within_budget: bool = False
    unbounded: bool = False
    bridges: dict[int, AccountPeriodBridge] = field(
        default_factory=lambda: cast("dict[int, AccountPeriodBridge]", {})
    )
    rebuilt_accounts: tuple[PerformanceRebuiltAccount, ...] = ()
    notes: tuple[str, ...] = ()
    opened_on: dict[int, date] = field(default_factory=lambda: cast("dict[int, date]", {}))
    provider_capture_date_only: bool = False


@dataclass(frozen=True)
class AccountLedger:
    start_date: date
    end_date: date
    account_ids: frozenset[int]
    days: dict[int, dict[date, AccountDay]]
    opened_on: dict[int, date]
    is_option_key: dict[str, bool]
    key_name: dict[str, str | None]
    key_security_ids: dict[str, frozenset[int]]
    inferred_drips: tuple[InferredDripEvent, ...]
    date_rules: ZeroValueDateRules
    first_own_snapshot: dict[int, date | None]
    last_own_snapshot: dict[int, date | None]
    tx_index: _AccountTxIndex | None = None
    securities: dict[int, Security] | None = None
    prices: _PriceResolver | None = None
    provider_capture_date_only: bool = False
    adjustments: tuple[LedgerAdjustment, ...] = ()

    def day(self, account_id: int, target_date: date) -> AccountDay | None:
        return self.days.get(account_id, {}).get(target_date)

    def portfolio_value(self, target_date: date) -> Decimal | None:
        if not self.account_ids:
            return None
        days = [self.day(aid, target_date) for aid in self.account_ids]
        if any(d is None or d.unbounded for d in days):
            return None
        return sum((d.value for d in days if d is not None), _ZERO)

    def daily_positions(self, target_date: date) -> tuple[dict[str, Decimal], dict[str, Decimal]]:
        qty: dict[str, Decimal] = defaultdict(lambda: _ZERO)
        val: dict[str, Decimal] = defaultdict(lambda: _ZERO)
        for aid in self.account_ids:
            d = self.day(aid, target_date)
            if d is None:
                continue
            for k, q in d.positions.items():
                if q != 0:
                    qty[k] += q
            for k, v in d.position_values.items():
                if v != 0:
                    val[k] += v
        return ({k: v for k, v in qty.items() if v != 0}, {k: v for k, v in val.items() if v != 0})


def _as_utc(value: datetime) -> datetime:
    return value.replace(tzinfo=UTC) if value.tzinfo is None else value


def _fmt_usd(amount: Decimal) -> str:
    return f"${abs(amount):,.2f}"


def _empty_day(
    aid: int,
    day: date,
    method: LedgerMethod,
    *,
    value: Decimal = _ZERO,
    error_usd: Decimal = _ZERO,
    faults: tuple[LedgerFault, ...] = (),
    observation_key: str | None = None,
    unbounded: bool = False,
) -> AccountDay:
    return AccountDay(
        aid, day, {}, {}, value, value, method, error_usd, faults, observation_key, unbounded
    )


def is_option_security(security: Security) -> bool:
    ticker = security.ticker or ""
    return (
        security.type in ("option", "derivative")
        or security.option_contract_json is not None
        or option_from_occ(ticker) is not None
        or occ_has_adjusted_root(ticker)
    )


def is_cash_equivalent_security(security: Security) -> bool:
    return (
        security.is_cash_equivalent
        or (security.type or "").lower().strip() == "cash"
        or (security.ticker or "").strip().upper() in _CASH_TICKERS
    )


def transaction_quantity_delta(
    tx: InvestmentTransaction,
    security: Security | None = None,
    *,
    cash_ids: frozenset[int] = frozenset(),
) -> Decimal | None:
    """Return the forward non-cash share/contract delta caused by ``tx``."""
    if (tx.security_id is not None and tx.security_id in cash_ids) or (
        security is not None and is_cash_equivalent_security(security)
    ):
        return None
    tx_type = (tx.type or "").lower().strip()
    if tx_type == InvestmentTransactionType.FEE.value:
        return None
    qty = Decimal(tx.quantity or 0)
    mag = abs(qty)
    if mag == 0:
        return None
    if tx_type == InvestmentTransactionType.BUY.value:
        return mag
    if tx_type == InvestmentTransactionType.SELL.value:
        return -mag
    if tx_type == InvestmentTransactionType.TRANSFER.value:
        m = _DRIP_SHARE_COUNT_RE.search(tx.name or "")
        return Decimal(m.group(1)) if m else qty
    if tx_type == InvestmentTransactionType.CASH.value:
        sub = (tx.subtype or "").lower().strip()
        if sub in _OPTION_LIFECYCLE_SUBTYPES:
            return None if (security is not None and not is_option_security(security)) else qty
        return qty if sub in _SHARE_MOVING_CASH_SUBTYPES else None
    if (
        tx_type == "other"
        and (tx.subtype or "").lower().strip() == "other"
        and qty > 0
        and Decimal(tx.amount or 0) == 0
    ):
        return qty
    return None


def paired_rei_ids(
    transactions: Sequence[InvestmentTransaction], cash_ids: frozenset[int] = frozenset()
) -> frozenset[str]:
    """Identify non-cash ``cash/rei`` rows paired with a separate ``cash/dividend`` credit."""
    divs_by_acct: dict[int, list[tuple[date, Decimal, int | None]]] = defaultdict(list)
    reis_by_acct: dict[int, list[tuple[date, Decimal, int | None, str]]] = defaultdict(list)
    for tx in transactions:
        if (tx.type or "").lower().strip() != InvestmentTransactionType.CASH.value:
            continue
        if tx.security_id is not None and tx.security_id in cash_ids:
            continue
        sub, amt = (tx.subtype or "").lower().strip(), abs(Decimal(tx.amount or 0))
        if amt <= 0:
            continue
        if sub == "dividend":
            divs_by_acct[tx.account_id].append((tx.date, amt, tx.security_id))
        elif sub == "rei":
            reis_by_acct[tx.account_id].append(
                (tx.date, amt, tx.security_id, tx.plaid_investment_transaction_id)
            )
    paired: set[str] = set()
    for account_id, reis in reis_by_acct.items():
        divs = sorted(divs_by_acct.get(account_id, ()), key=lambda x: (x[0], x[1]))
        if not divs:
            continue
        used: set[int] = set()
        for r_date, r_amt, r_sid, r_id in sorted(reis, key=lambda x: (x[0], x[1], x[3])):
            best: tuple[int, int, Decimal, int] | None = None
            for idx, (d_date, d_amt, d_sid) in enumerate(divs):
                gap = abs((r_date - d_date).days)
                if idx in used or gap > 3:
                    continue
                diff = abs(r_amt - d_amt)
                exact = diff <= Decimal("0.05")
                netted = (
                    r_sid is not None
                    and r_sid == d_sid
                    and _ZERO < r_amt <= d_amt + Decimal("0.05")
                )
                if exact or netted:
                    cand = (0 if exact else 1, gap, diff, idx)
                    if best is None or cand < best:
                        best = cand
            if best is not None:
                used.add(best[3])
                paired.add(r_id)
    return frozenset(paired)


def transaction_cash_delta(
    tx: InvestmentTransaction,
    cash_ids: frozenset[int],
    *,
    override: str | None = None,
    security: Security | None = None,
    paired_rei: frozenset[str] = frozenset(),
) -> Decimal:
    """Return the forward USD cash delta on ``tx.account_id`` caused by ``tx``."""
    amount = Decimal(tx.amount or 0)
    mag = abs(amount)
    tx_type, sub = (tx.type or "").lower().strip(), (tx.subtype or "").lower().strip()
    is_cash_sec = (tx.security_id is not None and tx.security_id in cash_ids) or (
        security is not None and is_cash_equivalent_security(security)
    )
    if tx_type == InvestmentTransactionType.FEE.value:
        return (
            _ZERO if is_cash_sec or external_flow_ledger.is_transfer_shaped_fee(tx.name) else -mag
        )
    if is_cash_sec and tx_type in (
        InvestmentTransactionType.BUY.value,
        InvestmentTransactionType.SELL.value,
    ):
        return _ZERO
    if tx_type == InvestmentTransactionType.CASH.value and sub == "rei":
        return (
            _ZERO if is_cash_sec or tx.plaid_investment_transaction_id not in paired_rei else -mag
        )
    if tx_type == InvestmentTransactionType.CASH.value and sub in _SHARE_MOVING_CASH_SUBTYPES:
        return _ZERO
    if (
        tx_type == InvestmentTransactionType.TRANSFER.value
        and tx.security_id is None
        and "margin balance" in (tx.name or "").lower()
    ):
        return _ZERO

    qty_delta = transaction_quantity_delta(tx, security, cash_ids=cash_ids)
    dec = external_flow_ledger.classify_transaction_cashflow(
        tx.type, tx.subtype, amount, override=override, name=tx.name
    )
    if dec is not None:
        if qty_delta is not None:
            return _ZERO
        if dec.classification != "internal":
            return dec.signed_external_amount
        if tx_type == InvestmentTransactionType.CASH.value:
            if sub in _OUTFLOW_INTERNAL_CASH_SUBTYPES:
                return -mag
            if sub in _INFLOW_INTERNAL_CASH_SUBTYPES:
                return mag
            if sub == "transfer":
                raw = external_flow_ledger.classify_transaction_cashflow(
                    tx.type, tx.subtype, amount, override=None, name=tx.name
                )
                return raw.signed_external_amount if raw is not None else -amount
            return mag
        if tx_type == InvestmentTransactionType.TRANSFER.value and (
            tx.security_id is None or is_cash_sec
        ):
            raw = external_flow_ledger.classify_transaction_cashflow(
                tx.type, tx.subtype, amount, override=None, name=tx.name
            )
            return raw.signed_external_amount if raw is not None else -amount
        return _ZERO

    if tx_type == InvestmentTransactionType.BUY.value:
        return -mag
    if tx_type == InvestmentTransactionType.SELL.value:
        return mag
    if tx_type == InvestmentTransactionType.CASH.value:
        return -mag if sub in _OUTFLOW_INTERNAL_CASH_SUBTYPES else mag
    return _ZERO


def ledger_account_ids(session: Session, start_date: date, end_date: date) -> frozenset[int]:
    """Every active investment account plus active in-window transaction accounts."""
    active = active_account_ids(session)
    if not active:
        return frozenset()
    inv = frozenset(
        aid
        for aid, sub in session.execute(
            select(Account.account_id, Account.subtype).where(
                Account.account_id.in_(active), Account.type.in_(INVESTMENT_ACCOUNT_TYPES)
            )
        ).all()
        if not is_non_investment_subtype(sub)
    )
    tx_accts = frozenset(
        session.scalars(
            select(InvestmentTransaction.account_id)
            .where(
                InvestmentTransaction.account_id.in_(active),
                InvestmentTransaction.date.between(start_date, end_date),
            )
            .distinct()
        )
    )
    return inv | tx_accts


def _window_days(start_date: date, end_date: date) -> list[date]:
    if end_date < start_date:
        return []
    return [start_date + timedelta(days=i) for i in range((end_date - start_date).days + 1)]


class _SnapshotRow(NamedTuple):
    account_id: int
    security_id: int
    quantity: Decimal
    institution_value: Decimal | None
    institution_price: Decimal | None
    cost_basis: Decimal | None
    currency: str
    origin: str = "broker"


@dataclass(frozen=True)
class _MarketDayValuations:
    selected: dict[date, dict[int, AccountValuationObservation]]
    statements: dict[int, list[AccountValuationObservation]]
    invalid: dict[date, frozenset[int]]
    by_capture: dict[tuple[int, datetime], AccountValuationObservation]


def _load_market_day_valuations(
    session: Session, start_date: date, end_date: date, account_ids: frozenset[int]
) -> _MarketDayValuations:
    cache = get_session_cache(session)
    ckey = ("account_ledger", "valuations", start_date, end_date, account_ids)
    if ckey in cache:
        return cast("_MarketDayValuations", cache[ckey])
    verified: set[tuple[object, ...]] = cache.setdefault(
        ("account_valuations", "verified_observations"), set()
    )
    selected: dict[date, dict[int, AccountValuationObservation]] = defaultdict(dict)
    statements: dict[int, list[AccountValuationObservation]] = defaultdict(list)
    invalid: dict[date, set[int]] = defaultdict(set)
    by_capture: dict[tuple[int, datetime], AccountValuationObservation] = {}
    if account_ids:
        stmt = select(AccountValuationObservation).where(
            AccountValuationObservation.account_id.in_(account_ids)
        )
        if start_date > date.min or end_date < date.max:
            stmt = stmt.where(observations_carrying_clause(start_date, end_date))
        for obs in session.scalars(stmt):
            day = observation_market_day(obs)
            if not start_date <= day <= end_date:
                continue
            aid = obs.account_id
            sig = (
                obs.valuation_observation_id,
                obs.observation_key,
                obs.total_value,
                obs.cash_value,
                obs.is_complete,
                obs.is_empty,
                obs.source_payload_sha256,
            )
            if sig not in verified:
                try:
                    stored_account_valuation_observation_payload(obs)
                except (TypeError, ValueError):
                    invalid[day].add(aid)
                    continue
                verified.add(sig)
            if (obs.currency or "USD").strip().upper() != "USD":
                invalid[day].add(aid)
                continue
            by_capture[(aid, _as_utc(obs.fetched_at))] = obs
            cur = selected[day].get(aid)
            if cur is None or observation_preference(obs) > observation_preference(cur):
                selected[day][aid] = obs
            if obs.source_kind in _STATEMENT_SOURCE_KINDS and obs.is_complete:
                statements[aid].append(obs)
    for day, accounts in invalid.items():
        for aid in accounts:
            selected[day].pop(aid, None)
    for obs_list in statements.values():
        obs_list.sort(key=lambda o: (observation_market_day(o), o.valuation_observation_id))
    res = _MarketDayValuations(
        dict(selected), dict(statements), {d: frozenset(a) for d, a in invalid.items()}, by_capture
    )
    cache[ckey] = res
    return res


def _load_snaptrade_cash(
    session: Session,
    account_ids: frozenset[int],
    valuations: _MarketDayValuations,
    carried_snaps: dict[tuple[int, date], date],
) -> tuple[frozenset[int], dict[int, dict[date, Decimal]]]:
    snaptrade: frozenset[int] = (
        frozenset(
            session.scalars(
                select(Account.account_id)
                .join(Item, Item.item_id == Account.item_id)
                .where(Account.account_id.in_(account_ids), Item.source == "snaptrade")
            )
        )
        if account_ids
        else frozenset()
    )
    if not snaptrade:
        return snaptrade, {}

    def _usable(obs: AccountValuationObservation | None) -> Decimal | None:
        if (
            obs is None
            or obs.source_kind != AccountValuationSourceKind.PROVIDER_API.value
            or obs.source_provider != "snaptrade"
            or (obs.currency or "USD").strip().upper() != "USD"
            or not obs.is_complete
            or obs.cash_value is None
        ):
            return None
        return Decimal(obs.cash_value)

    cash_by_acct: dict[int, dict[date, Decimal]] = defaultdict(dict)
    labelled: set[tuple[int, date]] = set()
    for (aid, label), captured in snapshot_captures(session, snaptrade).items():
        day = carried_snaps.get((aid, label))
        if day is None:
            continue
        labelled.add((aid, day))
        if captured is not None and aid not in valuations.invalid.get(day, frozenset()):
            val = _usable(valuations.by_capture.get((aid, captured)))
            if val is not None:
                cash_by_acct[aid][day] = val
    for day, sel in valuations.selected.items():
        for aid, obs in sel.items():
            if aid not in snaptrade or (aid, day) in labelled:
                continue
            val = _usable(obs)
            total = Decimal(obs.total_value)
            if val is not None and abs(total - val) <= max(
                _CASH_ONLY_TOLERANCE, abs(total) * _CASH_ONLY_SHARE
            ):
                cash_by_acct[aid][day] = val
    return snaptrade, dict(cash_by_acct)


class _PriceResolver:
    """Unified price lookup across eligible closes, sibling tickers, and fallbacks."""

    def __init__(
        self,
        session: Session,
        securities: dict[int, Security],
        key_to_sids: dict[str, set[int]],
        low_date: date,
        high_date: date,
    ) -> None:
        self._key_to_sids = key_to_sids
        self._eligible: dict[int, SortedPriceSeries] = {}
        self._fallback: dict[int, SortedPriceSeries] = {}
        self._any_price: dict[int, Decimal] = {}
        if not securities:
            return
        tickers = {k for k in key_to_sids if not k.startswith(("SEC:", "OPT:"))} | {
            (s.ticker or "").strip().upper()
            for s in securities.values()
            if s.ticker and s.ticker.strip()
        }
        sids = set(securities)
        if tickers:
            for sid, raw_t in session.execute(
                select(Security.security_id, Security.ticker).where(Security.ticker.is_not(None))
            ).all():
                norm = (raw_t or "").strip().upper()
                if norm in tickers:
                    sids.add(sid)
                    key_to_sids.setdefault(norm, set()).add(sid)
        q_low = (
            date.min if low_date <= date.min + timedelta(days=30) else low_date - timedelta(days=30)
        )
        elig_raw: dict[int, dict[date, Decimal]] = defaultdict(dict)
        for sid, pdate, close in session.execute(
            select(Price.security_id, Price.date, Price.close).where(
                Price.security_id.in_(sids),
                Price.position_price_trade_eligibility_clause(),
                Price.close > 0,
                Price.date.between(q_low, high_date),
            )
        ):
            elig_raw[sid][pdate] = Decimal(close)
        self._eligible = {sid: SortedPriceSeries.from_mapping(s) for sid, s in elig_raw.items()}

        fb_raw: dict[int, dict[date, Decimal]] = defaultdict(dict)
        for sid, pdate, close in session.execute(
            select(Price.security_id, Price.date, Price.close).where(
                Price.security_id.in_(sids), Price.close > 0, Price.date.between(q_low, high_date)
            )
        ):
            fb_raw[sid][pdate] = Decimal(close)
            self._any_price[sid] = Decimal(close)
        self._fallback = {sid: SortedPriceSeries.from_mapping(s) for sid, s in fb_raw.items()}

        missing = sids - set(self._any_price)
        if missing:
            for sid, close in session.execute(
                select(Price.security_id, Price.close)
                .where(Price.security_id.in_(missing), Price.close > 0)
                .order_by(Price.date.desc())
            ):
                self._any_price.setdefault(sid, Decimal(close))

    def close_for_key(
        self,
        key: str,
        target_date: date,
        *,
        preferred_sid: int | None = None,
        max_age_days: int = _MAX_CARRY_PRICE_DAYS,
        eligible_only: bool = False,
    ) -> tuple[Decimal | None, int, bool]:
        src = benchmark_source_date(target_date)
        sids = self._key_to_sids.get(key, set())
        pools: list[tuple[Iterable[int], dict[int, SortedPriceSeries], bool]] = []
        if preferred_sid is not None:
            pools.append(((preferred_sid,), self._eligible, True))
        pools.append((sids, self._eligible, True))
        if not eligible_only:
            if preferred_sid is not None:
                pools.append(((preferred_sid,), self._fallback, False))
            pools.append((sids, self._fallback, False))
        for pool, smap, is_elig in pools:
            best: tuple[date, Decimal] | None = None
            for sid in pool:
                s = smap.get(sid)
                entry = s.last_known_entry_on_or_before(src) if s is not None else None
                if (
                    entry is not None
                    and (src - entry[0]).days <= max_age_days
                    and (best is None or entry[0] > best[0])
                ):
                    best = entry
            if best is not None:
                return best[1], (src - best[0]).days, is_elig
        return None, 0, False

    def any_price_for_key(self, key: str, preferred_sid: int | None = None) -> Decimal | None:
        if preferred_sid is not None and preferred_sid in self._any_price:
            return self._any_price[preferred_sid]
        for sid in self._key_to_sids.get(key, ()):
            if sid in self._any_price:
                return self._any_price[sid]
        return None


def _build_holding_keys(
    session: Session, securities: dict[int, Security]
) -> tuple[dict[int, str], dict[str, set[int]], dict[str, bool], dict[str, str | None]]:
    overrides = {
        sid: t.strip().upper()
        for sid, t in session.execute(
            select(TickerOverride.security_id, TickerOverride.ticker)
        ).all()
        if t and t.strip()
    }
    key_for_sid: dict[int, str] = {}
    key_to_sids: dict[str, set[int]] = defaultdict(set)
    is_opt: dict[str, bool] = {}
    key_name: dict[str, str | None] = {}
    for sid, sec in securities.items():
        opt = is_option_security(sec)
        raw = overrides.get(sid) or (sec.ticker.strip().upper() if sec.ticker else "")
        key = (normalize_symbol(raw) or f"OPT:{sid}").upper() if opt else (raw or f"SEC:{sid}")
        key_for_sid[sid] = key
        key_to_sids[key].add(sid)
        is_opt[key] = is_opt.get(key, False) or opt
        if key not in key_name or (key_name[key] is None and sec.name):
            key_name[key] = sec.name
    return key_for_sid, dict(key_to_sids), is_opt, key_name


def _direction_contradiction_map(
    session: Session,
    account_ids: frozenset[int],
    securities: dict[int, Security],
    all_txs: Sequence[InvestmentTransaction],
) -> tuple[frozenset[int], dict[tuple[int, str], list[OptionTrade]]]:
    if not account_ids:
        return frozenset(), {}
    omitting = frozenset(
        aid
        for aid, inst in session.execute(
            select(Account.account_id, Item.institution_name)
            .join(Item, Item.item_id == Account.item_id)
            .where(Account.account_id.in_(account_ids))
        )
        if is_direction_omitting(inst)
    )
    trades: dict[tuple[int, str], list[OptionTrade]] = defaultdict(list)
    for tx in all_txs:
        if tx.account_id not in account_ids or tx.security_id is None:
            continue
        sec = securities.get(tx.security_id)
        if sec is None or not is_option_security(sec):
            continue
        sym = normalize_symbol(sec.ticker)
        if sym:
            px = Decimal(tx.price) if tx.price is not None else None
            trades[(tx.account_id, sym.upper())].append(
                OptionTrade(
                    tx.date,
                    tx.type,
                    tx.subtype,
                    Decimal(tx.quantity or 0),
                    Decimal(tx.amount or 0),
                    px,
                )
            )
    return omitting, dict(trades)


def option_tx_underlying_units(tx: InvestmentTransaction, raw_qty: Decimal) -> Decimal:
    """Normalize an option transaction quantity to underlying share units."""
    abs_q = abs(raw_qty)
    if abs_q == 0:
        return _ZERO
    sign = Decimal(1) if raw_qty > 0 else Decimal(-1)
    amt = abs(Decimal(tx.amount or 0))
    px = Decimal(tx.price) if tx.price is not None and Decimal(tx.price) > 0 else None
    if px is not None and amt > 0:
        e1, e100 = abs(abs_q * px - amt), abs(abs_q * _OPTION_MULTIPLIER * px - amt)
        return (
            sign * abs_q * _OPTION_MULTIPLIER
            if e100 < e1 and e100 <= amt * Decimal("0.10")
            else sign * abs_q
        )
    return sign * abs_q * _OPTION_MULTIPLIER if abs_q < 50 else raw_qty


def collapse_option_unit_duplicates(
    transactions: Sequence[InvestmentTransaction], securities: dict[int, Security]
) -> frozenset[str]:
    """Drop re-ingested copies of one option fill that differ only by unit scale (1x vs 100x)."""
    seen: dict[tuple[object, ...], set[Decimal]] = {}
    dropped: set[str] = set()
    for tx in sorted(transactions, key=lambda t: (t.date, t.plaid_investment_transaction_id)):
        sec = securities.get(tx.security_id) if tx.security_id is not None else None
        if sec is None or not is_option_security(sec):
            continue
        raw_qty = transaction_quantity_delta(tx, sec)
        if raw_qty is None or raw_qty == 0:
            continue
        norm_units = abs(option_tx_underlying_units(tx, raw_qty))
        if norm_units == 0:
            continue
        px = Decimal(tx.price) if tx.price is not None else None
        key = (
            tx.account_id,
            tx.security_id,
            tx.date,
            (tx.type or "").lower().strip(),
            Decimal(tx.amount or 0),
            px,
            norm_units,
        )
        raws = seen.setdefault(key, set())
        raw = abs(Decimal(tx.quantity or 0))
        if raws and raw not in raws:
            dropped.add(tx.plaid_investment_transaction_id)
        else:
            raws.add(raw)
    return frozenset(dropped)


def option_snapshot_underlying_units(row: _SnapshotRow, per_share_hint: Decimal | None) -> Decimal:
    """Normalize an option snapshot quantity to underlying share units.

    Invariant: ``per_share_hint`` (from ``prices.close``, always quoted per
    underlying share) MUST be checked before ``row.institution_price``. Some
    providers (e.g., SnapTrade) quote ``institution_price`` per 100-share
    contract while also reporting ``quantity`` in contracts, making
    ``abs_q * institution_price == abs(institution_value)`` a tautology that
    would otherwise leave quantities 100x too small.
    """
    abs_q = abs(row.quantity)
    if abs_q == 0:
        return _ZERO
    sign = Decimal(1) if row.quantity > 0 else Decimal(-1)
    bval = _row_broker_value(row)
    if bval is not None and bval != 0 and per_share_hint is not None and per_share_hint > 0:
        err_1 = abs(abs_q * per_share_hint - abs(bval))
        err_100 = abs(abs_q * _OPTION_MULTIPLIER * per_share_hint - abs(bval))
        return sign * abs_q * _OPTION_MULTIPLIER if err_100 < err_1 else sign * abs_q
    if (
        row.institution_price is not None
        and row.institution_price > 0
        and bval is not None
        and bval != 0
    ):
        ip = Decimal(row.institution_price)
        if (
            abs_q < 50 and ip >= 50 and abs(abs_q * ip - abs(bval)) <= abs(bval) * Decimal("0.10")
        ) or abs(abs_q * _OPTION_MULTIPLIER * ip - abs(bval)) <= abs(bval) * Decimal("0.10"):
            return sign * abs_q * _OPTION_MULTIPLIER
    return sign * abs_q * _OPTION_MULTIPLIER if abs_q < 50 else row.quantity


def _row_broker_value(row: _SnapshotRow) -> Decimal | None:
    if row.institution_value is not None:
        return Decimal(row.institution_value)
    return (
        Decimal(row.quantity) * Decimal(row.institution_price)
        if row.institution_price is not None
        else None
    )


@dataclass
class _AccountTxIndex:
    by_account: dict[
        int, list[tuple[date, InvestmentTransaction, Decimal, Decimal | None, str | None]]
    ]
    cash_ids: frozenset[int]
    overrides: dict[str, str]
    first_tx_date: dict[int, date]
    tx_unit_price: dict[str, Decimal]
    adjustments: list[LedgerAdjustment] = field(
        default_factory=lambda: cast("list[LedgerAdjustment]", [])
    )

    def cash_between(self, account_id: int, after: date, through: date) -> Decimal:
        return sum(
            (c for d, _t, c, _q, _k in self.by_account.get(account_id, ()) if after < d <= through),
            _ZERO,
        )

    def total_value_flow_between(self, account_id: int, after: date, through: date) -> Decimal:
        total = _ZERO
        for d, tx, cash_d, _q, _k in self.by_account.get(account_id, ()):
            if not (after < d <= through):
                continue
            if cash_d != 0:
                total += cash_d
                continue
            amt = Decimal(tx.amount or 0)
            if amt == 0:
                continue
            tx_type = (tx.type or "").lower().strip()
            if tx_type == InvestmentTransactionType.FEE.value:
                total -= abs(amt)
                continue
            ov = self.overrides.get(tx.plaid_investment_transaction_id)
            dec = external_flow_ledger.classify_transaction_cashflow(
                tx.type, tx.subtype, amt, override=ov, name=tx.name
            )
            if dec is not None and dec.classification != "internal":
                total += dec.signed_external_amount
            elif tx_type == InvestmentTransactionType.TRANSFER.value and amt > 0:
                total += amt
        return total


def _build_tx_index(
    session: Session,
    account_ids: frozenset[int],
    securities: dict[int, Security],
    key_for_sid: dict[int, str],
    cash_ids: frozenset[int],
    split_factors: SplitFactors,
    all_txs: Sequence[InvestmentTransaction],
) -> _AccountTxIndex:
    acats_sup = external_flow_ledger.superseded_share_transfer_ids(all_txs)
    opt_dup = collapse_option_unit_duplicates(all_txs, securities)
    sup = acats_sup | opt_dup
    paired = paired_rei_ids(all_txs, cash_ids)
    overrides = external_flow_ledger.load_transaction_overrides(session)
    by_acct: dict[
        int, list[tuple[date, InvestmentTransaction, Decimal, Decimal | None, str | None]]
    ] = defaultdict(list)
    first_tx: dict[int, date] = {}
    unit_px: dict[str, Decimal] = {}
    adjustments: list[LedgerAdjustment] = []
    for tx in sorted(all_txs, key=lambda t: (t.date, t.plaid_investment_transaction_id)):
        if tx.account_id not in account_ids:
            continue
        tid = tx.plaid_investment_transaction_id
        if tid in sup:
            if tid in acats_sup:
                adjustments.append(
                    LedgerAdjustment(
                        tx.account_id,
                        "superseded_acats_duplicate",
                        tx.date,
                        f"Account #{tx.account_id} on {tx.date}: skipped {tx.type} duplicate of ACATS row.",
                        tid,
                    )
                )
            elif tid in opt_dup:
                adjustments.append(
                    LedgerAdjustment(
                        tx.account_id,
                        "duplicate_option_fill_collapsed",
                        tx.date,
                        f"Account #{tx.account_id} on {tx.date}: skipped 1x/100x duplicate option fill.",
                        tid,
                    )
                )
            continue
        prev = first_tx.get(tx.account_id)
        if prev is None or tx.date < prev:
            first_tx[tx.account_id] = tx.date
        sec = securities.get(tx.security_id) if tx.security_id is not None else None
        key = key_for_sid.get(tx.security_id) if tx.security_id is not None else None
        ov = overrides.get(tid)
        tx_type = (tx.type or "").lower().strip()
        sub = (tx.subtype or "").lower().strip()
        if tx_type == InvestmentTransactionType.CASH.value and sub == "rei" and tid in paired:
            adjustments.append(
                LedgerAdjustment(
                    tx.account_id,
                    "paired_drip_rei",
                    tx.date,
                    f"Account #{tx.account_id} on {tx.date}: paired cash/rei ({_fmt_usd(Decimal(tx.amount or 0))}) with dividend credit.",
                    tid,
                )
            )
        elif (
            tx_type == InvestmentTransactionType.TRANSFER.value
            and tx.security_id is None
            and "margin balance" in (tx.name or "").lower()
            and Decimal(tx.amount or 0) != 0
        ):
            adjustments.append(
                LedgerAdjustment(
                    tx.account_id,
                    "acats_margin_journal_ignored",
                    tx.date,
                    f"Account #{tx.account_id} on {tx.date}: ignored margin balance journal transfer ({_fmt_usd(Decimal(tx.amount or 0))}).",
                    tid,
                )
            )
        cash = transaction_cash_delta(tx, cash_ids, override=ov, security=sec, paired_rei=paired)
        raw_qty = transaction_quantity_delta(tx, sec, cash_ids=cash_ids)
        norm_qty: Decimal | None = None
        if raw_qty is not None and tx.security_id is not None:
            if sec is not None and is_option_security(sec):
                norm_qty = option_tx_underlying_units(tx, raw_qty)
                factor = Decimal(1)
            else:
                factor = split_factors.factor_after(tx.security_id, tx.date)
                norm_qty = raw_qty * factor
            if key is not None and abs(norm_qty) > 0:
                if tx.price is not None and Decimal(tx.price) > 0:
                    unit_px[key] = Decimal(tx.price) / (factor if factor > 0 else Decimal(1))
                elif Decimal(tx.amount or 0) != 0:
                    unit_px[key] = abs(Decimal(tx.amount)) / abs(norm_qty)
        by_acct[tx.account_id].append((tx.date, tx, cash, norm_qty, key))
    for rows in by_acct.values():
        rows.sort(key=lambda item: (item[0], item[1].plaid_investment_transaction_id))
    return _AccountTxIndex(dict(by_acct), cash_ids, overrides, first_tx, unit_px, adjustments)


@dataclass
class _LedgerBuildCtx:
    accts: frozenset[int]
    rows_by_acct_day: dict[tuple[int, date], list[_SnapshotRow]]
    securities: dict[int, Security]
    cash_ids: frozenset[int]
    key_for_sid: dict[int, str]
    is_option_key: dict[str, bool]
    split_factors: SplitFactors
    tx_index: _AccountTxIndex
    omitting_accounts: frozenset[int]
    option_trades: dict[tuple[int, str], list[OptionTrade]]
    prices: _PriceResolver
    snap_unit_price: dict[str, Decimal]
    snaptrade_ids: frozenset[int]
    snaptrade_cash: dict[int, dict[date, Decimal]]
    snaptrade_anchor_pool: dict[int, list[date]]
    exclude_index_etfs: bool
    evaluated_snaps: dict[tuple[int, date], AccountDay] = field(
        default_factory=lambda: cast("dict[tuple[int, date], AccountDay]", {})
    )
    gap_cache: dict[tuple[int, date, date], tuple[date, AccountDay, Decimal]] = field(
        default_factory=lambda: cast(
            "dict[tuple[int, date, date], tuple[date, AccountDay, Decimal]]", {}
        )
    )
    adjustments: list[LedgerAdjustment] = field(
        default_factory=lambda: cast("list[LedgerAdjustment]", [])
    )
    provider_capture_date_only: bool = False

    def get_snap(self, aid: int, day: date) -> AccountDay:
        if (aid, day) not in self.evaluated_snaps:
            self.evaluated_snaps[(aid, day)] = _evaluate_snapshot_day(self, aid, day)
        return self.evaluated_snaps[(aid, day)]


def _snaptrade_cash_on(ctx: _LedgerBuildCtx, aid: int, target: date) -> tuple[Decimal | None, bool]:
    known = ctx.snaptrade_cash.get(aid, {}).get(target)
    if known is not None:
        return known, False
    pool = ctx.snaptrade_anchor_pool.get(aid)
    if not pool:
        return None, False
    anchor = min(pool, key=lambda d: (abs((d - target).days), d < target))
    base = ctx.snaptrade_cash[aid][anchor]
    delta = (
        ctx.tx_index.cash_between(aid, target, anchor)
        if anchor > target
        else ctx.tx_index.cash_between(aid, anchor, target)
    )
    return (base - delta if anchor > target else base + delta), True


def _walk_state(
    tx_index: _AccountTxIndex,
    aid: int,
    anchor_day: date,
    anchor_pos: dict[str, Decimal],
    anchor_cash: Decimal,
    target_day: date,
) -> tuple[dict[str, Decimal], Decimal]:
    pos = defaultdict(lambda: _ZERO, anchor_pos)
    cash = anchor_cash
    sign = Decimal(1) if target_day >= anchor_day else Decimal(-1)
    lo, hi = (anchor_day, target_day) if target_day >= anchor_day else (target_day, anchor_day)
    for tx_date, _tx, cash_d, qty_d, key in tx_index.by_account.get(aid, ()):
        if lo < tx_date <= hi:
            cash += sign * cash_d
            if qty_d is not None and key is not None:
                pos[key] += sign * qty_d
    return {k: v for k, v in pos.items() if v != 0}, cash


def _evaluate_snapshot_day(ctx: _LedgerBuildCtx, aid: int, day: date) -> AccountDay:
    rows = ctx.rows_by_acct_day.get((aid, day), [])
    positions: dict[str, Decimal] = defaultdict(lambda: _ZERO)
    position_values: dict[str, Decimal] = defaultdict(lambda: _ZERO)
    faults: list[LedgerFault] = []
    error_usd, unbounded, cash = _ZERO, False, _ZERO
    is_st = aid in ctx.snaptrade_ids

    for row in rows:
        curr = (row.currency or "USD").strip().upper()
        if curr != "USD" and row.quantity != 0:
            raw_amt = abs(_row_broker_value(row) or row.quantity)
            unbounded = True
            msg = f"Account #{aid} on {day}: non-USD ({curr}) holding of {raw_amt:,.2f} {curr}."
            faults.append(LedgerFault(aid, "non_usd_holding", day, day, raw_amt, msg))
            continue
        if row.security_id in ctx.cash_ids:
            if not is_st:
                bval = _row_broker_value(row)
                cash += bval if bval is not None else row.quantity
            continue

        sec = ctx.securities.get(row.security_id)
        opt = sec is not None and is_option_security(sec)
        key = ctx.key_for_sid.get(row.security_id, f"SEC:{row.security_id}")
        bval = _row_broker_value(row)
        if opt:
            opt_px = ctx.prices.close_for_key(
                key, day, preferred_sid=row.security_id, max_age_days=_MAX_CARRY_PRICE_DAYS
            )[0] or ctx.prices.any_price_for_key(key, row.security_id)
            norm_qty = option_snapshot_underlying_units(row, opt_px)
        else:
            norm_qty = row.quantity * ctx.split_factors.factor_after(row.security_id, day)

        if opt and norm_qty != 0:
            sym = normalize_symbol(sec.ticker if sec is not None else None)
            trades = [
                t
                for t in ctx.option_trades.get((aid, (sym or "").upper()), ())
                if t.trade_date <= day
            ]
            if sym and trades:
                res = reconcile_direction(abs(norm_qty), trades)
                if (
                    norm_qty > 0
                    and res.verdict is Verdict.SHORT_CONFIRMED
                    and aid in ctx.omitting_accounts
                ):
                    norm_qty = -abs(norm_qty)
                    bval = -abs(bval) if bval is not None else None
                    ctx.adjustments.append(
                        LedgerAdjustment(
                            aid,
                            "option_sign_inferred",
                            day,
                            f"Account #{aid} on {day}: inferred short option sign from broker fills.",
                        )
                    )
                elif (norm_qty > 0 and res.verdict is Verdict.SHORT_CONFIRMED) or (
                    norm_qty < 0 and res.verdict is Verdict.LONG_CONFIRMED
                ):
                    sign_err = abs(bval or _ZERO) * Decimal(2)
                    error_usd += sign_err
                    msg = f"Account #{aid} on {day}: option sign contradicts broker fills ({_fmt_usd(sign_err)})."
                    faults.append(LedgerFault(aid, "option_sign_mismatch", day, day, sign_err, msg))

        val: Decimal | None = None
        if not opt:
            close_px, _, _ = ctx.prices.close_for_key(
                key, day, preferred_sid=row.security_id, max_age_days=_MAX_FRESH_PRICE_DAYS
            )
            if close_px is not None:
                marked = norm_qty * close_px
                out_of_band = (
                    bval is not None
                    and bval != 0
                    and not (_MIN_MARK_TO_BROKER <= marked / bval <= _MAX_MARK_TO_BROKER)
                )
                val = bval if out_of_band else marked
            else:
                val = bval
        elif bval is not None:
            val = bval
        else:
            close_px, _, _ = ctx.prices.close_for_key(
                key, day, preferred_sid=row.security_id, max_age_days=_MAX_CARRY_PRICE_DAYS
            )
            if close_px is not None:
                val = norm_qty * close_px

        if val is None and norm_qty != 0:
            est_px = (
                ctx.prices.any_price_for_key(key, row.security_id)
                or ctx.snap_unit_price.get(key)
                or ctx.tx_index.tx_unit_price.get(key)
            )
            if est_px is not None:
                val = norm_qty * est_px
                error_usd += abs(val)
                msg = f"Account #{aid} on {day}: unpriced holding (~{_fmt_usd(val)})."
                faults.append(LedgerFault(aid, "unpriced_holding", day, day, abs(val), msg))
            elif row.cost_basis is not None and row.cost_basis != 0:
                val = row.cost_basis
                error_usd += abs(val)
                msg = f"Account #{aid} on {day}: unpriced holding (cost basis ~{_fmt_usd(val)})."
                faults.append(LedgerFault(aid, "unpriced_holding", day, day, abs(val), msg))
            else:
                unbounded, val = True, _ZERO
                msg = f"Account #{aid} on {day}: unpriced holding with no price or cost basis."
                faults.append(LedgerFault(aid, "unpriced_holding", day, day, _ZERO, msg))

        if ctx.exclude_index_etfs and not opt and key in BROAD_INDEX_ETF_TICKERS:
            continue
        positions[key] += norm_qty
        position_values[key] += val or _ZERO

    method: LedgerMethod = "snapshot"
    has_manual_rows = any(row.origin != "broker" for row in rows)
    obs_key: str | None = "manual_holdings_snapshot" if has_manual_rows else "holdings_snapshot"
    if is_st and (rows or (aid in ctx.snaptrade_cash and day in ctx.snaptrade_cash[aid])):
        st_cash, carried_flag = _snaptrade_cash_on(ctx, aid, day)
        if st_cash is None:
            unbounded = True
            msg = f"Account #{aid} on {day}: SnapTrade cash unavailable."
            faults.append(LedgerFault(aid, "missing_snaptrade_cash", day, day, _ZERO, msg))
        else:
            cash = st_cash
            if carried_flag:
                method, obs_key = "carried", None

    pos_clean = {k: v for k, v in positions.items() if v != 0}
    val_clean = {k: v for k, v in position_values.items() if v != 0}
    total = cash + sum(val_clean.values(), _ZERO)
    return AccountDay(
        aid,
        day,
        pos_clean,
        val_clean,
        cash,
        total,
        method,
        error_usd,
        tuple(faults),
        obs_key,
        unbounded,
    )


def _day_unit_marks(snap: AccountDay, dist_days: int) -> dict[str, tuple[Decimal, int]]:
    return {
        k: (abs(snap.position_values[k] / q), dist_days)
        for k, q in snap.positions.items()
        if q != 0 and k in snap.position_values and snap.position_values[k] != 0
    }


def _value_positions_on_day(
    ctx: _LedgerBuildCtx,
    aid: int,
    day: date,
    positions: dict[str, Decimal],
    cash: Decimal,
    *,
    method: LedgerMethod,
    base_error: Decimal = _ZERO,
    base_faults: Sequence[LedgerFault] = (),
    base_unbounded: bool = False,
    anchor_marks: dict[str, tuple[Decimal, int]] | None = None,
) -> AccountDay:
    pos_clean: dict[str, Decimal] = {}
    val_clean: dict[str, Decimal] = {}
    error_usd, faults, unbounded = base_error, list(base_faults), base_unbounded
    for key, qty in positions.items():
        if qty == 0:
            continue
        opt = ctx.is_option_key.get(key, False)
        if ctx.exclude_index_etfs and not opt and key in BROAD_INDEX_ETF_TICKERS:
            continue
        pos_clean[key] = qty
        close_px, age_days, _ = ctx.prices.close_for_key(
            key, day, max_age_days=_MAX_CARRY_PRICE_DAYS
        )
        anc = anchor_marks.get(key) if anchor_marks else None
        if anc is not None and (close_px is None or (opt and (anc[1] == 0 or age_days > anc[1]))):
            use_px: Decimal | None = anc[0]
            use_age = anc[1]
        else:
            use_px, use_age = close_px, age_days
        if use_px is not None:
            val = qty * use_px
            val_clean[key] = val
            if use_age > _MAX_FRESH_PRICE_DAYS:
                mark_err = abs(val) * Decimal("0.01") * Decimal(use_age - _MAX_FRESH_PRICE_DAYS)
                error_usd += mark_err
                msg = (
                    f"Account #{aid} on {day}: stale price ({use_age}d) adds {_fmt_usd(mark_err)}."
                )
                faults.append(LedgerFault(aid, "stale_price_mark", day, day, mark_err, msg))
        else:
            est_px = (
                ctx.prices.any_price_for_key(key)
                or ctx.snap_unit_price.get(key)
                or ctx.tx_index.tx_unit_price.get(key)
            )
            if est_px is not None:
                val = qty * est_px
                val_clean[key] = val
                error_usd += abs(val)
                msg = f"Account #{aid} on {day}: no close price for holding (~{_fmt_usd(val)})."
                faults.append(LedgerFault(aid, "unpriced_holding", day, day, abs(val), msg))
            else:
                unbounded = True
                msg = f"Account #{aid} on {day}: holding has no price evidence."
                faults.append(LedgerFault(aid, "unpriced_holding", day, day, _ZERO, msg))
    total = cash + sum(val_clean.values(), _ZERO)
    return AccountDay(
        aid,
        day,
        pos_clean,
        val_clean,
        cash,
        total,
        method,
        error_usd,
        tuple(faults),
        None,
        unbounded,
    )


def _build_snapshot_account_day(
    ctx: _LedgerBuildCtx,
    aid: int,
    day: date,
    sorted_own: list[date],
    own_set: set[date],
    acct_obs: dict[date, AccountValuationObservation],
    first_activity: date | None,
    pre_open_err: Decimal,
    stmt_diffs: list[tuple[date, Decimal, Decimal, Decimal]],
) -> AccountDay:
    s0, sk = sorted_own[0], sorted_own[-1]
    if day in own_set:
        return ctx.get_snap(aid, day)
    if day < s0:
        if first_activity is None or (day < first_activity and pre_open_err <= Decimal("10")):
            return _empty_day(aid, day, "rebuilt")
        s0_day = ctx.get_snap(aid, s0)
        wpos, wcash = _walk_state(ctx.tx_index, aid, s0, s0_day.positions, s0_day.cash, day)
        extra_err = _ZERO
        extra_faults: list[LedgerFault] = []
        if day < first_activity and pre_open_err > Decimal("10"):
            extra_err = pre_open_err
            msg = f"Account #{aid} before {first_activity}: walk-back leaves {_fmt_usd(pre_open_err)}."
            extra_faults.append(
                LedgerFault(aid, "pre_history_balance", day, first_activity, pre_open_err, msg)
            )
        rel = [item for item in stmt_diffs if day <= item[0] < s0]
        if rel:
            wsday, wdiff, rv, sv = max(rel, key=lambda item: item[1])
            if wdiff > 0:
                extra_err = max(extra_err, wdiff)
                msg = f"Account #{aid} on {wsday}: rebuilt {_fmt_usd(rv)} vs statement {_fmt_usd(sv)} (diff {_fmt_usd(wdiff)})."
                extra_faults.append(
                    LedgerFault(aid, "statement_mismatch", wsday, wsday, wdiff, msg)
                )
        return _value_positions_on_day(
            ctx,
            aid,
            day,
            wpos,
            wcash,
            method="rebuilt",
            base_error=extra_err,
            base_faults=extra_faults,
            base_unbounded=s0_day.unbounded,
            anchor_marks=_day_unit_marks(s0_day, (s0 - day).days),
        )
    if s0 < day < sk:
        idx = bisect_left(sorted_own, day)
        raw_prev_d, next_d = sorted_own[idx - 1], sorted_own[idx]
        next_s = ctx.get_snap(aid, next_d)
        gap_key = (aid, raw_prev_d, next_d)
        cached_gap = ctx.gap_cache.get(gap_key)
        if cached_gap is not None:
            prev_d, prev_s, disc = cached_gap
        else:
            prev_d = raw_prev_d
            prev_s = ctx.get_snap(aid, prev_d)
            ppos, pcash = _walk_state(
                ctx.tx_index, aid, prev_d, prev_s.positions, prev_s.cash, next_d
            )
            pend = _value_positions_on_day(
                ctx,
                aid,
                next_d,
                ppos,
                pcash,
                method="carried",
                anchor_marks=_day_unit_marks(next_s, 0),
            )
            disc = max(abs(next_s.value - pend.value), abs(next_s.cash - pcash))
            if disc > Decimal("1") and not is_us_market_session(prev_d):
                mkt_prev = [
                    d
                    for d in sorted_own
                    if prev_d - timedelta(days=4) <= d < prev_d and is_us_market_session(d)
                ]
                if mkt_prev:
                    alt_d = mkt_prev[-1]
                    alt_s = ctx.get_snap(aid, alt_d)
                    apos, acash = _walk_state(
                        ctx.tx_index, aid, alt_d, alt_s.positions, alt_s.cash, next_d
                    )
                    apend = _value_positions_on_day(
                        ctx,
                        aid,
                        next_d,
                        apos,
                        acash,
                        method="carried",
                        anchor_marks=_day_unit_marks(next_s, 0),
                    )
                    adisc = max(abs(next_s.value - apend.value), abs(next_s.cash - acash))
                    if adisc < disc:
                        ctx.adjustments.append(
                            LedgerAdjustment(
                                aid,
                                "settled_market_session_carry_anchor",
                                prev_d,
                                f"Account #{aid} {prev_d}..{next_d}: anchored carried gap on settled session {alt_d} (residual {_fmt_usd(disc)} -> {_fmt_usd(adisc)}).",
                            )
                        )
                        prev_d, prev_s, disc = alt_d, alt_s, adisc
            ctx.gap_cache[gap_key] = (prev_d, prev_s, disc)
        wpos, wcash = _walk_state(ctx.tx_index, aid, prev_d, prev_s.positions, prev_s.cash, day)
        msg = f"Account #{aid} {prev_d}..{next_d}: carried gap residual {_fmt_usd(disc)}."
        g_faults = (
            [LedgerFault(aid, "carried_gap_residual", prev_d, next_d, disc, msg)]
            if disc > Decimal("1")
            else []
        )
        prev_m = _day_unit_marks(prev_s, (day - prev_d).days)
        next_m = _day_unit_marks(next_s, (next_d - day).days)
        frac = Decimal((day - prev_d).days) / Decimal(max(1, (next_d - prev_d).days))
        gap_marks: dict[str, tuple[Decimal, int]] = {}
        for k in set(prev_m) | set(next_m):
            if k in prev_m and k in next_m:
                u0, d0 = prev_m[k]
                u1, d1 = next_m[k]
                gap_marks[k] = (u0 + frac * (u1 - u0), min(d0, d1))
            else:
                gap_marks[k] = prev_m[k] if k in prev_m else next_m[k]
        return _value_positions_on_day(
            ctx,
            aid,
            day,
            wpos,
            wcash,
            method="carried",
            base_error=disc if disc > Decimal("1") else _ZERO,
            base_faults=g_faults,
            base_unbounded=prev_s.unbounded or next_s.unbounded,
            anchor_marks=gap_marks,
        )
    sk_day = ctx.get_snap(aid, sk)
    wpos, wcash = _walk_state(ctx.tx_index, aid, sk, sk_day.positions, sk_day.cash, day)
    carried = _value_positions_on_day(
        ctx,
        aid,
        day,
        wpos,
        wcash,
        method="carried",
        base_unbounded=sk_day.unbounded,
        anchor_marks=_day_unit_marks(sk_day, (day - sk).days),
    )
    obs = acct_obs.get(day)
    if obs is not None:
        diff = abs(carried.value - Decimal(obs.total_value))
        t_faults = list(carried.faults)
        if diff > 0:
            msg = f"Account #{aid} on {day}: carried {_fmt_usd(carried.value)} vs total {_fmt_usd(Decimal(obs.total_value))} (diff {_fmt_usd(diff)})."
            t_faults.append(LedgerFault(aid, "carried_total_mismatch", sk, day, diff, msg))
        return replace(
            carried,
            error_usd=max(carried.error_usd, diff),
            faults=tuple(t_faults),
            observation_key=obs.observation_key,
        )
    unref_err = abs(carried.value)
    t_faults = list(carried.faults)
    if unref_err > 0:
        msg = f"Account #{aid} {sk}..{day}: unrefreshed account carrying {_fmt_usd(unref_err)}."
        t_faults.append(LedgerFault(aid, "unrefreshed_account", sk, day, unref_err, msg))
    return replace(carried, error_usd=max(carried.error_usd, unref_err), faults=tuple(t_faults))


def _total_only_anchors(
    ctx: _LedgerBuildCtx,
    aid: int,
    acct_obs: dict[date, AccountValuationObservation],
    flow_through_from: date | None,
) -> list[tuple[date, Decimal]]:
    anchors = [(d, Decimal(obs.total_value)) for d, obs in sorted(acct_obs.items())]
    if flow_through_from is not None:
        sweep: tuple[date, Decimal] | None = None
        if flow_through_from > date.min:
            win_lo = flow_through_from - timedelta(days=3)
            for other_aid in sorted(ctx.accts):
                if other_aid == aid:
                    continue
                for td, tx, _c, _q, _k in ctx.tx_index.by_account.get(other_aid, ()):
                    if not (win_lo <= td <= flow_through_from):
                        continue
                    if ctx.tx_index.overrides.get(tx.plaid_investment_transaction_id) != "internal":
                        continue
                    raw_amt = abs(Decimal(tx.amount or 0))
                    sub = (tx.subtype or "").lower().strip()
                    if (
                        raw_amt > 0
                        and sub in _INFLOW_INTERNAL_CASH_SUBTYPES
                        and (sweep is None or raw_amt > sweep[1])
                    ):
                        sweep = (td, raw_amt)
        anchors.append(sweep if sweep is not None else (flow_through_from, _ZERO))
        anchors.sort(key=lambda item: item[0])
    return anchors


def _build_total_only_day(
    ctx: _LedgerBuildCtx,
    aid: int,
    day: date,
    acct_obs: dict[date, AccountValuationObservation],
    anchors: list[tuple[date, Decimal]],
    flow_through_from: date | None,
    first_activity: date | None,
) -> AccountDay:
    if day in acct_obs:
        obs = acct_obs[day]
        is_api = obs.source_kind == AccountValuationSourceKind.PROVIDER_API.value
        if is_api and obs.as_of_at is None:
            ctx.provider_capture_date_only = True
        val = Decimal(obs.total_value)
        unb = ctx.exclude_index_etfs and val != 0
        msg = f"Account #{aid} on {day}: total-only valuation ({_fmt_usd(val)}) cannot exclude index ETFs."
        flts = (
            (
                LedgerFault(
                    aid, "account_valuation_index_exclusion_unsupported", day, day, abs(val), msg
                ),
            )
            if unb
            else ()
        )
        return _empty_day(
            aid,
            day,
            "snapshot" if is_api else "statement",
            value=val,
            faults=flts,
            observation_key=obs.observation_key,
            unbounded=unb,
        )
    prior = [a for a in anchors if a[0] < day]
    nxt = [a for a in anchors if a[0] > day]
    if prior and nxt:
        a1_day, a1_val = prior[-1]
        a2_day, a2_val = nxt[0]
        walk_end = (
            min(a2_day, flow_through_from - timedelta(days=1))
            if flow_through_from is not None
            and flow_through_from > date.min
            and a2_day == flow_through_from
            else a2_day
        )
        net_to_day = ctx.tx_index.total_value_flow_between(aid, a1_day, day)
        net_full = ctx.tx_index.total_value_flow_between(aid, a1_day, walk_end)
        return_drift = a2_val - (a1_val + net_full)
        frac = Decimal((day - a1_day).days) / Decimal(max(1, (a2_day - a1_day).days))
        val = a1_val + net_to_day + frac * return_drift
        drift = min(frac, Decimal(1) - frac) * abs(return_drift)
        msg = f"Account #{aid} {a1_day}..{a2_day}: total-only bridge drift {_fmt_usd(drift)}."
        flts = (
            (LedgerFault(aid, "statement_gap_drift", a1_day, a2_day, drift, msg),)
            if drift > 0
            else ()
        )
        return _empty_day(aid, day, "carried", value=val, error_usd=drift, faults=flts)
    if first_activity is not None and day < first_activity:
        a0_day, a0_val = anchors[0]
        pre_err = abs(
            a0_val - ctx.tx_index.cash_between(aid, first_activity - timedelta(days=1), a0_day)
        )
        msg = f"Account #{aid} before {first_activity}: pre-history balance {_fmt_usd(pre_err)}."
        flts = (
            (LedgerFault(aid, "pre_history_balance", day, a0_day, pre_err, msg),)
            if pre_err > 0
            else ()
        )
        return _empty_day(aid, day, "rebuilt", error_usd=pre_err, faults=flts)
    if prior:
        last_day, last_val = prior[-1]
        val = last_val + ctx.tx_index.cash_between(aid, last_day, day)
        err = abs(val)
        msg = f"Account #{aid} {last_day}..{day}: unrefreshed total-only account carrying {_fmt_usd(err)}."
        flts = (
            (LedgerFault(aid, "unrefreshed_account", last_day, day, err, msg),) if err > 0 else ()
        )
        return _empty_day(aid, day, "carried", value=val, error_usd=err, faults=flts)
    a0_day, a0_val = anchors[0]
    val = a0_val - ctx.tx_index.cash_between(aid, day, a0_day)
    drift = abs(val) * Decimal("0.001") * Decimal(max(1, (a0_day - day).days))
    msg = f"Account #{aid} {day}..{a0_day}: rebuilt from total-only anchor ({_fmt_usd(drift)})."
    flts = (LedgerFault(aid, "statement_gap_drift", day, a0_day, drift, msg),) if drift > 0 else ()
    return _empty_day(aid, day, "rebuilt", value=val, error_usd=drift, faults=flts)


def _detach_security(sec: Security) -> Security:
    """Return a session-independent transient copy safe to cache across requests."""
    return Security(
        security_id=sec.security_id,
        plaid_security_id=sec.plaid_security_id,
        ticker=sec.ticker,
        cusip=sec.cusip,
        isin=sec.isin,
        name=sec.name,
        type=sec.type,
        currency=sec.currency,
        is_cash_equivalent=sec.is_cash_equivalent,
        option_contract_json=sec.option_contract_json,
    )


def _detach_transaction(tx: InvestmentTransaction) -> InvestmentTransaction:
    """Return a session-independent transient copy safe to cache across requests."""
    return InvestmentTransaction(
        plaid_investment_transaction_id=tx.plaid_investment_transaction_id,
        account_id=tx.account_id,
        security_id=tx.security_id,
        date=tx.date,
        name=tx.name,
        quantity=tx.quantity,
        amount=tx.amount,
        price=tx.price,
        fees=tx.fees,
        type=tx.type,
        subtype=tx.subtype,
        currency=tx.currency,
        origin=tx.origin,
    )


def build_account_ledger(
    session: Session,
    start_date: date,
    end_date: date,
    *,
    account_ids: frozenset[int] | None = None,
    exclude_index_etfs: bool = False,
    ignore_statements_on_rebuilt: bool = False,
    use_published: bool = True,
) -> AccountLedger:
    """Build the single per-account daily ledger over ``[start_date, end_date]``."""
    accts = (
        account_ids
        if account_ids is not None
        else ledger_account_ids(session, start_date, end_date)
    )
    cache = get_session_cache(session)
    ckey = (
        "account_ledger",
        "build",
        start_date,
        end_date,
        accts,
        exclude_index_etfs,
        ignore_statements_on_rebuilt,
        use_published,
    )
    if ckey in cache:
        return cast("AccountLedger", cache[ckey])

    rev = get_portfolio_revision(session)
    rev_key = (
        "account_ledger",
        "rev_build",
        rev.engine_id,
        rev.input_fingerprint_sha256,
        owner_rulings.ZERO_VALUE_FLOW_THROUGH,
        owner_rulings.ACCOUNT_INCEPTION_RULINGS,
        start_date,
        end_date,
        accts,
        exclude_index_etfs,
        ignore_statements_on_rebuilt,
        use_published,
    )

    def _compute() -> AccountLedger:
        if use_published and not exclude_index_etfs and not ignore_statements_on_rebuilt:
            from portfolio_tracker.services.ledger_publication import load_published_ledger

            published = load_published_ledger(
                session,
                start_date=start_date,
                end_date=end_date,
                account_ids=accts,
                expected_input_fingerprint=rev.input_fingerprint_sha256,
            )
            if published is not None:
                return published
        return _build_account_ledger_live(
            session,
            start_date,
            end_date,
            accts=accts,
            exclude_index_etfs=exclude_index_etfs,
            ignore_statements_on_rebuilt=ignore_statements_on_rebuilt,
        )

    ledger = domain_cache.compute_once(rev_key, _compute)
    cache[ckey] = ledger
    return ledger


def _build_account_ledger_live(
    session: Session,
    start_date: date,
    end_date: date,
    *,
    accts: frozenset[int],
    exclude_index_etfs: bool = False,
    ignore_statements_on_rebuilt: bool = False,
) -> AccountLedger:
    date_rules = build_zero_value_date_rules(session, end_date)
    if not accts or end_date < start_date:
        return AccountLedger(
            start_date, end_date, accts, {}, {}, {}, {}, {}, (), date_rules, {}, {}
        )

    all_carried = snapshot_market_days(session, accts)
    all_valuations = _load_market_day_valuations(session, date.min, date.max, accts)
    snaptrade_ids, snaptrade_cash = _load_snaptrade_cash(
        session, accts, all_valuations, all_carried
    )

    own_snap_days: dict[int, set[date]] = defaultdict(set)
    labels_by_acct_day: dict[tuple[int, date], date] = {}
    for (aid, label), mday in all_carried.items():
        own_snap_days[aid].add(mday)
        labels_by_acct_day[(aid, mday)] = label
    for aid, cmap in snaptrade_cash.items():
        own_snap_days[aid].update(cmap)
    for mday, sel in all_valuations.selected.items():
        for aid, obs in sel.items():
            if obs.is_complete and Decimal(obs.total_value) == 0 and aid in own_snap_days:
                own_snap_days[aid].add(mday)

    needed_pairs: set[tuple[int, date]] = set()
    first_own_snap: dict[int, date | None] = {}
    last_own_snap: dict[int, date | None] = {}
    for aid in accts:
        sown = sorted(own_snap_days.get(aid, ()))
        first_own_snap[aid] = sown[0] if sown else None
        last_own_snap[aid] = sown[-1] if sown else None
        if not sown:
            continue
        needed_pairs.update({(aid, sown[0]), (aid, sown[-1])})
        needed_pairs.update((aid, d) for d in sown if start_date <= d <= end_date)
        before, after = [d for d in sown if d < start_date], [d for d in sown if d > end_date]
        if before:
            needed_pairs.add((aid, before[-1]))
            if not is_us_market_session(before[-1]):
                mkt_before = [d for d in before if is_us_market_session(d)]
                if mkt_before:
                    needed_pairs.add((aid, mkt_before[-1]))
        if after:
            needed_pairs.add((aid, after[0]))
        for stmt_obs in all_valuations.statements.get(aid, ()):
            sday = observation_market_day(stmt_obs)
            if sday in own_snap_days.get(aid, ()):
                needed_pairs.add((aid, sday))

    wanted_labels = {
        (aid, labels_by_acct_day[(aid, mday)]): mday
        for aid, mday in needed_pairs
        if (aid, mday) in labels_by_acct_day
    }
    rows_by_acct_day: dict[tuple[int, date], list[_SnapshotRow]] = defaultdict(list)
    if wanted_labels:
        for aid, label, sid, qty, iv, ip, cb, curr, origin in session.execute(
            select(
                HoldingSnapshot.account_id,
                HoldingSnapshot.snapshot_date,
                HoldingSnapshot.security_id,
                HoldingSnapshot.quantity,
                HoldingSnapshot.institution_value,
                HoldingSnapshot.institution_price,
                HoldingSnapshot.cost_basis,
                HoldingSnapshot.currency,
                HoldingSnapshot.origin,
            ).where(
                HoldingSnapshot.account_id.in_({a for a, _ in wanted_labels}),
                HoldingSnapshot.snapshot_date.in_({lb for _, lb in wanted_labels}),
            )
        ):
            mday = wanted_labels.get((aid, label))
            if mday is not None:
                rows_by_acct_day[(aid, mday)].append(
                    _SnapshotRow(
                        aid,
                        sid,
                        Decimal(qty),
                        Decimal(iv) if iv is not None else None,
                        Decimal(ip) if ip is not None else None,
                        Decimal(cb) if cb is not None else None,
                        curr or "USD",
                        origin or "broker",
                    )
                )

    all_txs = [
        _detach_transaction(tx)
        for tx in session.scalars(
            select(InvestmentTransaction).where(InvestmentTransaction.account_id.in_(accts))
        )
    ]
    sec_ids = {r.security_id for rows in rows_by_acct_day.values() for r in rows} | {
        tx.security_id for tx in all_txs if tx.security_id is not None
    }
    securities = (
        {
            s.security_id: _detach_security(s)
            for s in session.scalars(select(Security).where(Security.security_id.in_(sec_ids)))
        }
        if sec_ids
        else {}
    )
    cash_ids = frozenset(sid for sid, sec in securities.items() if is_cash_equivalent_security(sec))
    key_for_sid, key_to_sids, is_opt_key, key_name = _build_holding_keys(session, securities)
    split_factors = load_split_factors(session, set(securities) - cash_ids)
    tx_index = _build_tx_index(
        session, accts, securities, key_for_sid, cash_ids, split_factors, all_txs
    )
    omitting_accounts, option_trades = _direction_contradiction_map(
        session, accts, securities, all_txs
    )

    all_dates = [
        *(d for d in (start_date,) if d > date.min),
        end_date,
        *(d for d in first_own_snap.values() if d is not None),
        *(d for d in last_own_snap.values() if d is not None),
        *tx_index.first_tx_date.values(),
        *(observation_market_day(o) for ol in all_valuations.statements.values() for o in ol),
    ]
    effective_start = start_date if start_date > date.min else min(all_dates)
    days_list = _window_days(effective_start, end_date)
    prices = _PriceResolver(session, securities, key_to_sids, min(all_dates), max(all_dates))

    # Window-independent last-resort unit price from all broker snapshots of
    # active accounts so AccountDay(aid, day) never varies with [start_date, end_date].
    snap_unit_price: dict[str, Decimal] = {}
    all_broker_snaps = session.execute(
        select(
            HoldingSnapshot.account_id,
            HoldingSnapshot.snapshot_date,
            HoldingSnapshot.security_id,
            HoldingSnapshot.quantity,
            HoldingSnapshot.institution_value,
            HoldingSnapshot.institution_price,
            HoldingSnapshot.cost_basis,
            HoldingSnapshot.currency,
            HoldingSnapshot.origin,
        )
        .where(
            HoldingSnapshot.account_id.in_(accts),
            HoldingSnapshot.quantity != 0,
            HoldingSnapshot.origin == "broker",
        )
        .order_by(
            HoldingSnapshot.snapshot_date,
            HoldingSnapshot.account_id,
            HoldingSnapshot.security_id,
        )
    ).all()
    for aid, label, sid, qty, iv, ip, cb, curr, origin in all_broker_snaps:
        if sid in cash_ids:
            continue
        row = _SnapshotRow(
            aid,
            sid,
            Decimal(qty),
            Decimal(iv) if iv is not None else None,
            Decimal(ip) if ip is not None else None,
            Decimal(cb) if cb is not None else None,
            curr or "USD",
            origin or "broker",
        )
        key = key_for_sid.get(sid)
        bval = _row_broker_value(row)
        if key is not None and bval is not None and bval != 0:
            carried_day = all_carried.get((aid, label))
            mday = carried_day if carried_day is not None else label
            sec = securities.get(sid)
            if sec and is_option_security(sec):
                hint = prices.close_for_key(
                    key, mday, preferred_sid=sid, max_age_days=_MAX_CARRY_PRICE_DAYS
                )[0] or prices.any_price_for_key(key, sid)
                denom = abs(option_snapshot_underlying_units(row, hint))
            else:
                denom = abs(row.quantity)
            if denom != 0:
                snap_unit_price[key] = abs(bval) / denom

    snaptrade_anchor_pool: dict[int, list[date]] = {}
    for aid, cmap in snaptrade_cash.items():
        anchors = sorted(cmap)
        if not anchors:
            continue
        tx_days = {td for td, _t, cd, _q, _k in tx_index.by_account.get(aid, ()) if cd != 0}
        settled = [
            a for a in anchors if not any(a - timedelta(days=o) in tx_days for o in (0, 1, 2))
        ]
        snaptrade_anchor_pool[aid] = settled or anchors

    ctx = _LedgerBuildCtx(
        accts,
        rows_by_acct_day,
        securities,
        cash_ids,
        key_for_sid,
        is_opt_key,
        split_factors,
        tx_index,
        omitting_accounts,
        option_trades,
        prices,
        snap_unit_price,
        snaptrade_ids,
        snaptrade_cash,
        snaptrade_anchor_pool,
        exclude_index_etfs,
    )

    result_days: dict[int, dict[date, AccountDay]] = defaultdict(dict)
    opened_on: dict[int, date] = {}
    for aid in sorted(accts):
        ft_from = date_rules.flow_through_from.get(aid)
        ruling_opened = date_rules.opened_on.get(aid)
        sown = sorted(d for d in own_snap_days.get(aid, ()) if ft_from is None or d < ft_from)
        first_own_snap[aid] = sown[0] if sown else None
        last_own_snap[aid] = sown[-1] if sown else None
        acct_obs = {
            mday: sel[aid]
            for mday, sel in all_valuations.selected.items()
            if aid in sel and sel[aid].is_complete and (ft_from is None or mday < ft_from)
        }
        act_dates = [
            *(d for d in (tx_index.first_tx_date.get(aid),) if d is not None),
            *sown[:1],
            *([min(acct_obs)] if acct_obs else []),
        ]
        first_act = min(act_dates) if act_dates else None

        pre_err = _ZERO
        if sown and first_act is not None:
            s0_day = ctx.get_snap(aid, sown[0])
            pre_pos, pre_cash = _walk_state(
                tx_index, aid, sown[0], s0_day.positions, s0_day.cash, first_act - timedelta(days=1)
            )
            pre_err = abs(pre_cash)
            for key, qty in pre_pos.items():
                if abs(qty) <= Decimal("0.0001"):
                    continue
                px = (
                    prices.close_for_key(key, first_act, max_age_days=30)[0]
                    or prices.any_price_for_key(key)
                    or snap_unit_price.get(key)
                    or _ZERO
                )
                pre_err += abs(qty * px)
            if pre_err <= Decimal("10"):
                opened_on[aid] = first_act

        stmt_diffs: list[tuple[date, Decimal, Decimal, Decimal]] = []
        if sown and not ignore_statements_on_rebuilt:
            s0, s0_day = sown[0], ctx.get_snap(aid, sown[0])
            for stmt_obs in all_valuations.statements.get(aid, ()):
                sday = observation_market_day(stmt_obs)
                if sday < s0:
                    wpos, wcash = _walk_state(
                        tx_index, aid, s0, s0_day.positions, s0_day.cash, sday
                    )
                    rday = _value_positions_on_day(
                        ctx,
                        aid,
                        sday,
                        wpos,
                        wcash,
                        method="rebuilt",
                        anchor_marks=_day_unit_marks(s0_day, (s0 - sday).days),
                    )
                    sv = Decimal(stmt_obs.total_value)
                    stmt_diffs.append((sday, abs(rday.value - sv), rday.value, sv))

        total_anchors = (
            _total_only_anchors(ctx, aid, acct_obs, ft_from) if not sown and acct_obs else []
        )
        own_set = own_snap_days.get(aid, set())

        for day in days_list:
            if aid in all_valuations.invalid.get(day, frozenset()) and day not in own_set:
                msg = f"Account #{aid} on {day}: stored account valuation failed validation."
                flts = (LedgerFault(aid, "invalid_account_valuation", day, day, _ZERO, msg),)
                result_days[aid][day] = _empty_day(
                    aid, day, "statement", faults=flts, unbounded=True
                )
            elif ft_from is not None and day >= ft_from:
                result_days[aid][day] = _empty_day(aid, day, "carried")
            elif ruling_opened is not None and day < ruling_opened:
                result_days[aid][day] = _empty_day(aid, day, "rebuilt")
            elif sown:
                result_days[aid][day] = _build_snapshot_account_day(
                    ctx, aid, day, sown, own_set, acct_obs, first_act, pre_err, stmt_diffs
                )
            elif total_anchors:
                result_days[aid][day] = _build_total_only_day(
                    ctx, aid, day, acct_obs, total_anchors, ft_from, first_act
                )
            else:
                pos, cash = _walk_state(tx_index, aid, date.min, {}, _ZERO, day)
                if not pos and cash == 0 and aid in tx_index.first_tx_date:
                    result_days[aid][day] = _empty_day(aid, day, "rebuilt")
                elif not pos and cash == 0:
                    msg = f"Account #{aid} on {day}: active account has no valuation evidence."
                    flts = (LedgerFault(aid, "missing_account_history", day, day, _ZERO, msg),)
                    result_days[aid][day] = _empty_day(
                        aid, day, "rebuilt", faults=flts, unbounded=True
                    )
                else:
                    est = _value_positions_on_day(ctx, aid, day, pos, cash, method="rebuilt")
                    err = abs(est.value)
                    msg = f"Account #{aid} on {day}: no snapshots or statements to anchor {_fmt_usd(err)}."
                    flt = LedgerFault(aid, "missing_account_history", day, day, err, msg)
                    result_days[aid][day] = replace(
                        est,
                        error_usd=max(est.error_usd, err),
                        faults=(*est.faults, flt),
                        unbounded=est.unbounded or (err > 0 and not est.positions and cash == 0),
                    )

    drips = _detect_inferred_drips(
        accts, own_snap_days, ctx, tx_index, prices, start_date, end_date
    )
    drip_adjs = [
        LedgerAdjustment(
            ev.account_id,
            "inferred_drip_shares",
            ev.date,
            f"Account #{ev.account_id} on {ev.date}: inferred DRIP reinvestment ({_fmt_usd(ev.capital_flow)}).",
        )
        for ev in drips
    ]
    all_adjs = tuple(
        sorted(
            set(tx_index.adjustments) | set(ctx.adjustments) | set(drip_adjs),
            key=lambda a: (a.date, a.account_id, a.kind, a.source_record_id or ""),
        )
    )
    return AccountLedger(
        start_date,
        end_date,
        accts,
        {aid: dict(dmap) for aid, dmap in result_days.items()},
        opened_on,
        is_opt_key,
        key_name,
        {k: frozenset(v) for k, v in key_to_sids.items()},
        drips,
        date_rules,
        first_own_snap,
        last_own_snap,
        tx_index,
        securities,
        prices,
        ctx.provider_capture_date_only,
        all_adjs,
    )


def _detect_inferred_drips(
    account_ids: frozenset[int],
    own_snap_days: dict[int, set[date]],
    ctx: _LedgerBuildCtx,
    tx_index: _AccountTxIndex,
    prices: _PriceResolver,
    start_date: date,
    end_date: date,
) -> tuple[InferredDripEvent, ...]:
    events: list[InferredDripEvent] = []
    floor = (
        date.min if start_date <= date.min + timedelta(days=5) else start_date - timedelta(days=5)
    )
    for aid in sorted(account_ids):
        snaps = sorted(d for d in own_snap_days.get(aid, ()) if floor <= d <= end_date)
        if len(snaps) < 2:
            continue
        txs = tx_index.by_account.get(aid, ())
        divs_sum: dict[date, Decimal] = defaultdict(lambda: _ZERO)
        debits: dict[date, list[Decimal]] = defaultdict(list)
        for td, tx, _c, _q, _k in txs:
            if not (start_date < td <= end_date) or (tx.type or "").lower().strip() != "cash":
                continue
            sub, amt = (tx.subtype or "").lower().strip(), abs(Decimal(tx.amount or 0))
            if amt <= 0:
                continue
            if sub == "dividend":
                divs_sum[td] += amt
            elif sub == "withdrawal" and (
                tx.security_id in tx_index.cash_ids
                or tx_index.overrides.get(tx.plaid_investment_transaction_id) == "internal"
                or "dividend" in (tx.name or "").lower()
            ):
                debits[td].append(amt)
        for drip_date in sorted(debits):
            legs = debits[drip_date]
            div_total = divs_sum.get(drip_date, _ZERO)
            if div_total <= 0 or abs(sum(legs, _ZERO) - div_total) > Decimal("0.10"):
                continue
            prior = [d for d in snaps if d < drip_date]
            nxt = [d for d in snaps if drip_date <= d <= drip_date + timedelta(days=4)]
            if not prior or not nxt:
                continue
            d0, d1 = prior[-1], nxt[0]
            s0, s1 = ctx.get_snap(aid, d0), ctx.get_snap(aid, d1)
            rec_q: dict[str, Decimal] = defaultdict(lambda: _ZERO)
            for td, _t, _c, qd, k in txs:
                if d0 < td <= d1 and qd is not None and k is not None:
                    rec_q[k] += qd
            used: set[str] = set()
            for leg in sorted(legs, reverse=True):
                tol = max(Decimal("5"), leg * Decimal("0.15"))
                best: tuple[Decimal, str, Decimal] | None = None
                for key in s1.positions:
                    if key in used:
                        continue
                    dq = (
                        s1.positions.get(key, _ZERO)
                        - s0.positions.get(key, _ZERO)
                        - rec_q.get(key, _ZERO)
                    )
                    if dq <= Decimal("0.0001"):
                        continue
                    px = prices.close_for_key(key, d1, max_age_days=7)[0]
                    if (
                        px is not None
                        and px > 0
                        and (diff := abs(dq * px - leg)) <= tol
                        and (best is None or diff < best[0])
                    ):
                        best = (diff, key, dq)
                if best is not None:
                    used.add(best[1])
                    events.append(InferredDripEvent(aid, drip_date, best[1], best[2], leg))
    return tuple(events)


def _compute_account_bridge(
    ledger: AccountLedger, account_id: int, tx_index: _AccountTxIndex
) -> AccountPeriodBridge:
    start_date, end_date = ledger.start_date, ledger.end_date
    d_open, d_end = ledger.day(account_id, start_date), ledger.day(account_id, end_date)
    if d_open is None or d_end is None:
        msg = f"Account #{account_id}: missing boundary value for {start_date}..{end_date}."
        flt = LedgerFault(account_id, "missing_boundary", start_date, end_date, _ZERO, msg)
        return AccountPeriodBridge(account_id, unbounded=True, faults=(flt,))

    delta_value = d_end.value - d_open.value
    faults: list[LedgerFault] = [*d_open.faults, *d_end.faults]
    unbounded = d_open.unbounded or d_end.unbounded
    first_own, last_own = (
        ledger.first_own_snapshot.get(account_id),
        ledger.last_own_snapshot.get(account_id),
    )
    ft_from = ledger.date_rules.flow_through_from.get(account_id)
    flow_res = income = acct_flows = residual = _ZERO
    price_gain = delta_value

    if first_own is not None and last_own is not None:
        r_open, opened = (
            ledger.date_rules.opened_on.get(account_id),
            ledger.opened_on.get(account_id),
        )
        t0 = (
            start_date
            if (r_open is not None and start_date < r_open <= end_date)
            or (opened is not None and start_date < opened <= end_date)
            else max(start_date, first_own)
        )
        t1 = min(end_date, last_own)
        if ft_from is not None:
            t1 = date.min if ft_from <= date.min else min(t1, ft_from - timedelta(days=1))
        day_t0, day_t1 = (
            (ledger.day(account_id, t0), ledger.day(account_id, t1)) if t0 < t1 else (None, None)
        )
        if day_t0 is not None and day_t1 is not None:
            cash_res = day_t1.cash - (day_t0.cash + tx_index.cash_between(account_id, t0, t1))
            tx_qty: dict[str, Decimal] = defaultdict(lambda: _ZERO)
            for td, tx, cash_d, qty_d, key in tx_index.by_account.get(account_id, ()):
                if not (t0 < td <= t1):
                    continue
                tx_type, sub = (tx.type or "").lower().strip(), (tx.subtype or "").lower().strip()
                if qty_d is not None and key is not None:
                    tx_qty[key] += qty_d
                    if (
                        tx_type == InvestmentTransactionType.TRANSFER.value
                        or sub in {"external_asset_transfer_in", "external_asset_transfer_out"}
                        or (tx_type == "other" and sub == "other")
                    ):
                        end_q = day_t1.positions.get(key, _ZERO)
                        unit = (
                            day_t1.position_values[key] / end_q
                            if end_q != 0 and key in day_t1.position_values
                            else tx_index.tx_unit_price.get(key, _ZERO)
                        )
                        acct_flows += qty_d * unit
                elif tx_type == InvestmentTransactionType.FEE.value or (
                    tx_type == InvestmentTransactionType.CASH.value
                    and sub in {"dividend", "interest"}
                ):
                    income += cash_d
                elif (
                    tx_type == InvestmentTransactionType.CASH.value
                    and sub in _OUTFLOW_INTERNAL_CASH_SUBTYPES
                ):
                    ov = tx_index.overrides.get(tx.plaid_investment_transaction_id)
                    dec = external_flow_ledger.classify_transaction_cashflow(
                        tx.type, tx.subtype, Decimal(tx.amount or 0), override=ov, name=tx.name
                    )
                    if dec is not None and dec.classification != "internal":
                        acct_flows += cash_d
                else:
                    acct_flows += cash_d

            inf_qty: dict[str, Decimal] = defaultdict(lambda: _ZERO)
            for drip in ledger.inferred_drips:
                if drip.account_id == account_id and t0 < drip.date <= t1:
                    inf_qty[drip.holding_key] += drip.quantity_delta

            unexp_pos = _ZERO
            for key in set(day_t0.positions) | set(day_t1.positions) | set(tx_qty):
                q0, q1 = day_t0.positions.get(key, _ZERO), day_t1.positions.get(key, _ZERO)
                dq = q1 - (q0 + tx_qty.get(key, _ZERO) + inf_qty.get(key, _ZERO))
                if abs(dq) <= Decimal("0.0001"):
                    continue
                if q1 != 0 and key in day_t1.position_values:
                    unit = abs(day_t1.position_values[key] / q1)
                elif (
                    ledger.prices is not None
                    and (epx := ledger.prices.close_for_key(key, t1, max_age_days=14)[0])
                    is not None
                ):
                    unit = abs(epx)
                elif q0 != 0 and key in day_t0.position_values:
                    unit = abs(day_t0.position_values[key] / q0)
                else:
                    unit = tx_index.tx_unit_price.get(key, _ZERO)
                unexp_pos += dq * unit

            val_res = cash_res + unexp_pos
            flow_res = max(abs(val_res), abs(cash_res))
            if flow_res > Decimal("1"):
                residual = val_res
                price_gain = (day_t1.value - day_t0.value) - income - acct_flows - val_res
                msg = f"Account #{account_id} {t0}..{t1}: conservation residual {_fmt_usd(flow_res)} (cash {_fmt_usd(cash_res)}, positions {_fmt_usd(unexp_pos)})."
                faults.append(
                    LedgerFault(account_id, "conservation_residual", t0, t1, flow_res, msg)
                )
            else:
                flow_res = residual = _ZERO
                price_gain = (day_t1.value - day_t0.value) - income - acct_flows

    total_err = d_open.error_usd + d_end.error_usd + flow_res
    return AccountPeriodBridge(
        account_id,
        d_open.value,
        d_end.value,
        delta_value,
        price_gain,
        income,
        acct_flows,
        residual,
        d_open.error_usd,
        d_end.error_usd,
        flow_res,
        total_err,
        unbounded,
        tuple(faults),
    )


def assess_portfolio_window(
    session: Session,
    start_date: date,
    end_date: date,
    *,
    account_ids: frozenset[int] | None = None,
    exclude_index_etfs: bool = False,
    ignore_statements_on_rebuilt: bool = False,
) -> PortfolioWindowAssessment:
    """Assess portfolio values, conservation residuals, and `< 0.1%` error budget."""
    ledger = build_account_ledger(
        session,
        start_date,
        end_date,
        account_ids=account_ids,
        exclude_index_etfs=exclude_index_etfs,
        ignore_statements_on_rebuilt=ignore_statements_on_rebuilt,
    )
    accts = ledger.account_ids
    ordered = tuple(sorted(accts))
    if not accts or end_date < start_date or ledger.tx_index is None or ledger.securities is None:
        return PortfolioWindowAssessment(start_date, end_date, ordered, unbounded=True)

    daily_values: dict[date, Decimal] = {}
    daily_prov: dict[date, BoundaryProvenance] = {}
    earliest_obs: date | None = None
    for day in _window_days(start_date, end_date):
        req = ledger.date_rules.required_on(accts, day)
        acct_days = [ledger.day(aid, day) for aid in ordered]
        if any(d is None or d.unbounded for d in acct_days):
            continue
        present = [d for d in acct_days if d is not None]
        daily_values[day] = sum((d.value for d in present), _ZERO)
        req_days = [d for d in present if d.account_id in req]
        if (
            req_days
            and all(
                d.method == "snapshot"
                and (d.observation_key == "holdings_snapshot" or d.value == 0)
                for d in req_days
            )
            and any(d.observation_key == "holdings_snapshot" for d in req_days)
        ):
            daily_prov[day] = "observed_complete_snapshot"
            earliest_obs = earliest_obs or day
        elif req_days and all(
            d.method in ("snapshot", "statement") and d.observation_key is not None
            for d in req_days
        ):
            daily_prov[day] = "observed_account_valuation"
            earliest_obs = earliest_obs or day
        else:
            daily_prov[day] = "modeled_transaction_walkback"

    def _obs_keys(bday: date) -> tuple[str, ...]:
        return tuple(
            sorted(
                {
                    d.observation_key
                    for aid in ordered
                    if (d := ledger.day(aid, bday)) is not None
                    and d.observation_key is not None
                    and d.observation_key not in {"holdings_snapshot", "manual_holdings_snapshot"}
                }
            )
        )

    rebuilt = [
        PerformanceRebuiltAccount(
            account_id=aid,
            boundary=cast(Literal["opening", "ending"], boundary),
            method=(
                "carried"
                if acct_day.observation_key == "manual_holdings_snapshot"
                else cast(Literal["carried", "rebuilt", "statement"], acct_day.method)
            ),
            value=acct_day.value,
            error_usd=acct_day.error_usd,
        )
        for boundary, bday in (("opening", start_date), ("ending", end_date))
        for aid in sorted(ledger.date_rules.required_on(accts, bday))
        if (acct_day := ledger.day(aid, bday)) is not None
        and (
            acct_day.method != "snapshot" or acct_day.observation_key == "manual_holdings_snapshot"
        )
    ]

    bridges: dict[int, AccountPeriodBridge] = {}
    all_faults: list[LedgerFault] = []
    any_unb = False
    for aid in ordered:
        b = _compute_account_bridge(ledger, aid, ledger.tx_index)
        bridges[aid] = b
        all_faults.extend(b.faults)
        any_unb = any_unb or b.unbounded

    opening_total = sum((b.opening_value for b in bridges.values()), _ZERO)
    ending_total = sum((b.ending_value for b in bridges.values()), _ZERO)
    assets_usd = max(abs(opening_total), abs(ending_total))
    error_usd = sum((b.total_error_usd for b in bridges.values()), _ZERO)
    error_share = (error_usd / assets_usd) if assets_usd > 0 else None
    within_budget = (
        not any_unb
        and start_date in daily_values
        and end_date in daily_values
        and (
            (assets_usd > 0 and error_usd < FAULT_TOLERANCE_SHARE * assets_usd)
            or (assets_usd == 0 and error_usd == 0)
        )
    )
    notes = tuple(
        dict.fromkeys(
            f.detail
            for f in sorted(all_faults, key=lambda f: (-f.amount_usd, f.account_id, f.start_date))
        )
    )
    return PortfolioWindowAssessment(
        start_date,
        end_date,
        ordered,
        daily_values,
        daily_prov,
        _obs_keys(start_date),
        _obs_keys(end_date),
        earliest_obs,
        assets_usd,
        error_usd,
        error_share,
        within_budget,
        any_unb,
        bridges,
        tuple(rebuilt),
        notes,
        ledger.opened_on,
        ledger.provider_capture_date_only,
    )


def earliest_ledger_market_day(
    session: Session, *, account_ids: frozenset[int] | None = None
) -> date | None:
    """Oldest market day with a complete snapshot or account valuation."""
    accts = (
        account_ids if account_ids is not None else ledger_account_ids(session, date.min, date.max)
    )
    if not accts:
        return None
    carried = snapshot_market_days(session, accts)
    valuations = _load_market_day_valuations(session, date.min, date.max, accts)
    candidate_days: set[date] = set(carried.values()) | set(valuations.selected)
    return min(candidate_days) if candidate_days else None


def latest_ledger_market_day(
    session: Session, *, account_ids: frozenset[int] | None = None
) -> date | None:
    """Newest market day with complete (or `< 0.1%` error) ledger coverage."""
    accts = (
        account_ids if account_ids is not None else ledger_account_ids(session, date.min, date.max)
    )
    if not accts:
        return None
    carried = snapshot_market_days(session, accts)
    valuations = _load_market_day_valuations(session, date.min, date.max, accts)
    candidate_days: set[date] = set(carried.values()) | set(valuations.selected)
    if not candidate_days:
        return None
    for day in sorted(candidate_days, reverse=True)[:14]:
        ledger = build_account_ledger(session, day, day, account_ids=accts)
        acct_days = [ledger.day(aid, day) for aid in accts]
        if any(d is None or d.unbounded for d in acct_days):
            continue
        present = [d for d in acct_days if d is not None]
        total = abs(sum((d.value for d in present), _ZERO))
        err = sum((d.error_usd for d in present), _ZERO)
        if (total > 0 and err < FAULT_TOLERANCE_SHARE * total) or (total == 0 and err == 0):
            return day
    return max(candidate_days)

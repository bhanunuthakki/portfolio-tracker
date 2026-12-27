"""Canonical Current Book read model backed by ``services/account_ledger.py``.

Eliminates semantic divergence between ``/api/v1/portfolio-snapshot`` and
``/api/v1/analytics/*`` by deriving one coherent current book over the latest
resolved Market Day's ``AccountDay`` rows, including:
  * SnapTrade settled ``cash_value`` (and total-only accounts)
  * Lagging accounts carried with explicit ``error_usd`` and ``method``
  * Cross-provider instrument consolidation (by canonical instrument / holding key)
  * Exact Decimal invariant when ``status == "available"``:
      sum(included account values) == total_value
      == sum(by_tax_treatment.values()) == equity_value + cash_value
"""

from __future__ import annotations

from collections import defaultdict
from collections.abc import Sequence
from datetime import date
from decimal import ROUND_HALF_EVEN, Decimal
from typing import Literal

from pydantic import BaseModel, Field
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from portfolio_tracker.models import (
    Account,
    HoldingSnapshot,
    Item,
    Security,
    is_non_investment_subtype,
)
from portfolio_tracker.services.account_ledger import (
    FAULT_TOLERANCE_SHARE,
    LEDGER_ERROR_BUDGET_EXCEEDED,
    build_account_ledger,
    latest_ledger_market_day,
)
from portfolio_tracker.services.account_tax import account_tax_treatments
from portfolio_tracker.services.active_items import active_account_ids
from portfolio_tracker.services.canonical_identity import canonical_instrument_key
from portfolio_tracker.services.tax_treatment import TAX_TREATMENTS

_ZERO = Decimal(0)
_MONEY_QUANT = Decimal("0.000001")
_FRACTION_QUANT = Decimal("0.000001")
_PERCENT_QUANT = Decimal("0.0001")


def _q_money(value: Decimal) -> Decimal:
    return value.quantize(_MONEY_QUANT, rounding=ROUND_HALF_EVEN)


class CurrentBookAccountV1(BaseModel):
    account_id: int
    canonical_account_id: int | None
    provider: str
    institution: str | None
    name: str
    included_in_totals: bool
    tax_treatment: str
    market_day: date | None
    method: Literal["snapshot", "carried", "rebuilt", "statement"] | None
    value: Decimal | None
    cash: Decimal | None
    error_usd: Decimal
    unbounded: bool = False


class CurrentBookPositionV1(BaseModel):
    holding_key: str
    instrument_id: int | None = None
    security_ids: list[int]
    ticker: str | None
    name: str | None
    is_option: bool = False
    quantity: Decimal
    ledger_market_value: Decimal
    raw_broker_value: Decimal | None = None
    percent_of_book: Decimal | None = None
    account_ids: list[int]


class CurrentBookV1(BaseModel):
    """Unified ledger-backed current book attached additively to PortfolioSnapshotV1."""

    methodology: Literal["current_book.account_ledger"] = "current_book.account_ledger"
    methodology_version: Literal["1"] = "1"
    market_day: date | None
    status: Literal["available", "unavailable"]
    reason_codes: list[str] = Field(default_factory=list)
    total_value: Decimal | None
    cash_value: Decimal | None
    equity_value: Decimal | None
    equity_fraction: Decimal | None
    error_usd: Decimal
    by_tax_treatment: dict[str, Decimal]
    accounts: list[CurrentBookAccountV1]
    positions: list[CurrentBookPositionV1]
    notes: list[str] = Field(default_factory=list)


def _latest_raw_broker_values_by_key(
    session: Session,
    account_ids: frozenset[int],
    securities: dict[int, Security],
    key_security_ids: dict[str, frozenset[int]],
    latest_rows: Sequence[tuple[HoldingSnapshot, Account, Security]] | None = None,
) -> dict[str, Decimal]:
    """Sum each active account's latest raw broker institution_value per holding key.

    ``latest_rows`` holds one shared snapshot date, so an account absent from it
    is read at its own latest date instead.
    """
    if not account_ids or not key_security_ids:
        return {}
    sid_to_key: dict[int, str] = {}
    for key, sids in key_security_ids.items():
        for sid in sids:
            sid_to_key[sid] = key
    latest_values = [
        (holding.account_id, holding.security_id, holding.institution_value)
        for holding, _account, _security in latest_rows or ()
        if holding.account_id in account_ids
    ]
    remaining_ids = account_ids - {account_id for account_id, _sid, _value in latest_values}
    if remaining_ids:
        latest_dates = (
            select(
                HoldingSnapshot.account_id,
                func.max(HoldingSnapshot.snapshot_date).label("snapshot_date"),
            )
            .where(HoldingSnapshot.account_id.in_(remaining_ids))
            .group_by(HoldingSnapshot.account_id)
            .subquery()
        )
        latest_values.extend(
            (account_id, sid, value)
            for account_id, sid, value in session.execute(
                select(
                    HoldingSnapshot.account_id,
                    HoldingSnapshot.security_id,
                    HoldingSnapshot.institution_value,
                ).join(
                    latest_dates,
                    (HoldingSnapshot.account_id == latest_dates.c.account_id)
                    & (HoldingSnapshot.snapshot_date == latest_dates.c.snapshot_date),
                )
            ).all()
        )
    totals: dict[str, Decimal] = defaultdict(lambda: _ZERO)
    seen_keys: set[str] = set()
    for _account_id, sid, inst_val in latest_values:
        key = sid_to_key.get(sid)
        if key is None or inst_val is None:
            continue
        sec = securities.get(sid)
        if sec is not None and sec.is_cash_equivalent:
            continue
        totals[key] += Decimal(inst_val)
        seen_keys.add(key)
    return {k: totals[k] for k in seen_keys}


def build_current_book(
    session: Session,
    *,
    market_day: date | None = None,
    latest_rows: Sequence[tuple[HoldingSnapshot, Account, Security]] | None = None,
) -> CurrentBookV1:
    """Build the canonical ``CurrentBookV1`` over the latest ledger market day."""
    raw_active_ids = active_account_ids(session)
    non_inv_ids: set[int] = (
        {
            int(aid)
            for aid, sub in session.execute(
                select(Account.account_id, Account.subtype).where(
                    Account.account_id.in_(raw_active_ids)
                )
            ).all()
            if is_non_investment_subtype(sub)
        }
        if raw_active_ids
        else set()
    )
    active_ids = raw_active_ids - non_inv_ids
    empty_buckets = {bucket: _ZERO for bucket in TAX_TREATMENTS}
    if not active_ids:
        return CurrentBookV1(
            market_day=None,
            status="unavailable",
            reason_codes=["no_active_accounts"],
            total_value=None,
            cash_value=None,
            equity_value=None,
            equity_fraction=None,
            error_usd=_ZERO,
            by_tax_treatment=empty_buckets,
            accounts=[],
            positions=[],
            notes=[],
        )

    target_day = market_day or latest_ledger_market_day(session, account_ids=active_ids)
    if target_day is None:
        return CurrentBookV1(
            market_day=None,
            status="unavailable",
            reason_codes=["no_portfolio_values"],
            total_value=None,
            cash_value=None,
            equity_value=None,
            equity_fraction=None,
            error_usd=_ZERO,
            by_tax_treatment=empty_buckets,
            accounts=[],
            positions=[],
            notes=[],
        )

    ledger = build_account_ledger(session, target_day, target_day, account_ids=active_ids)
    acct_tax = {aid: detail.treatment for aid, detail in account_tax_treatments(session).items()}
    acct_meta = {
        acct.account_id: (acct, item)
        for acct, item in session.execute(
            select(Account, Item)
            .join(Item, Item.item_id == Account.item_id)
            .where(Account.account_id.in_(active_ids))
        ).all()
    }

    book_accounts: list[CurrentBookAccountV1] = []
    by_tax: dict[str, Decimal] = {bucket: _ZERO for bucket in TAX_TREATMENTS}
    total_value = _ZERO
    total_cash = _ZERO
    total_error = _ZERO
    any_unbounded = False
    notes: list[str] = []

    pos_qty: dict[str, Decimal] = defaultdict(lambda: _ZERO)
    pos_val: dict[str, Decimal] = defaultdict(lambda: _ZERO)
    pos_accts: dict[str, set[int]] = defaultdict(set)

    for aid in sorted(active_ids):
        acct, item = acct_meta[aid]
        treatment = acct_tax.get(aid, "unknown")
        day_obj = ledger.day(aid, target_day)
        canonical_id = acct.canonical_account_ref_id
        if day_obj is None:
            any_unbounded = True
            notes.append(f"Account #{aid} on {target_day}: missing ledger day.")
            book_accounts.append(
                CurrentBookAccountV1(
                    account_id=aid,
                    canonical_account_id=canonical_id,
                    provider=item.source,
                    institution=item.institution_name,
                    name=acct.name,
                    included_in_totals=True,
                    tax_treatment=treatment,
                    market_day=target_day,
                    method=None,
                    value=None,
                    cash=None,
                    error_usd=_ZERO,
                    unbounded=True,
                )
            )
            continue

        any_unbounded = any_unbounded or day_obj.unbounded
        q_val = _q_money(day_obj.value)
        q_cash = _q_money(day_obj.cash)
        q_err = _q_money(day_obj.error_usd)
        total_error += q_err
        for flt in day_obj.faults:
            if flt.detail not in notes:
                notes.append(flt.detail)
        total_value += q_val
        total_cash += q_cash
        by_tax[treatment] = by_tax.get(treatment, _ZERO) + q_val
        for hkey, qty in day_obj.positions.items():
            if qty != 0:
                pos_qty[hkey] += qty
                pos_accts[hkey].add(aid)
        for hkey, val in day_obj.position_values.items():
            if val != 0:
                pos_val[hkey] += _q_money(val)
                pos_accts[hkey].add(aid)

        book_accounts.append(
            CurrentBookAccountV1(
                account_id=aid,
                canonical_account_id=canonical_id,
                provider=item.source,
                institution=item.institution_name,
                name=acct.name,
                included_in_totals=True,
                tax_treatment=treatment,
                market_day=target_day,
                method=day_obj.method,
                value=q_val,
                cash=q_cash,
                error_usd=q_err,
                unbounded=day_obj.unbounded,
            )
        )

    within_budget = not any_unbounded and (
        (abs(total_value) > 0 and total_error < FAULT_TOLERANCE_SHARE * abs(total_value))
        or (total_value == 0 and total_error == 0)
    )

    securities = ledger.securities or {}
    # Read persisted instrument_id links from DB for additive cross-provider IDs.
    persisted_inst_ids = (
        {
            int(sid): int(iid) if iid is not None else None
            for sid, iid in session.execute(
                select(Security.security_id, Security.instrument_id).where(
                    Security.security_id.in_(set(securities))
                )
            ).all()
        }
        if securities
        else {}
    )
    raw_broker_by_key = _latest_raw_broker_values_by_key(
        session, active_ids, securities, ledger.key_security_ids, latest_rows
    )

    # Merge holding keys that resolve to the same strict CUSIP/ISIN/OCC canonical key.
    canonical_groups: dict[str, list[str]] = defaultdict(list)
    for hkey in sorted(set(pos_qty) | set(pos_val)):
        sids = sorted(ledger.key_security_ids.get(hkey, frozenset()))
        canonical_keys = {
            canonical_instrument_key(securities[sid])[0]
            for sid in sids
            if sid in securities
            and not canonical_instrument_key(securities[sid])[0].startswith("unlinked:")
        }
        group_key = sorted(canonical_keys)[0] if len(canonical_keys) == 1 else f"key:{hkey}"
        canonical_groups[group_key].append(hkey)

    key_to_inst_id: dict[str, int | None] = {}
    for group_key, hkeys in canonical_groups.items():
        group_inst_ids = {
            iid
            for hk in hkeys
            for sid in ledger.key_security_ids.get(hk, frozenset())
            if (iid := persisted_inst_ids.get(sid)) is not None
        }
        key_to_inst_id[group_key] = sorted(group_inst_ids)[0] if len(group_inst_ids) == 1 else None

    positions: list[CurrentBookPositionV1] = []
    for group_key, hkeys in canonical_groups.items():
        primary_hkey = sorted(hkeys)[0]
        all_sids = sorted(
            {sid for hk in hkeys for sid in ledger.key_security_ids.get(hk, frozenset())}
        )
        all_aids = sorted({aid for hk in hkeys for aid in pos_accts.get(hk, set())})
        qty_sum = sum((pos_qty.get(hk, _ZERO) for hk in hkeys), _ZERO)
        val_sum = sum((pos_val.get(hk, _ZERO) for hk in hkeys), _ZERO)
        raw_vals = [raw_broker_by_key[hk] for hk in hkeys if hk in raw_broker_by_key]
        raw_sum = sum(raw_vals, _ZERO) if raw_vals else None
        ticker = next(
            (
                securities[sid].ticker
                for sid in all_sids
                if sid in securities and securities[sid].ticker
            ),
            None if primary_hkey.startswith("SEC:") else primary_hkey,
        )
        name = next(
            (ledger.key_name.get(hk) for hk in hkeys if ledger.key_name.get(hk)),
            None,
        )
        is_opt = any(ledger.is_option_key.get(hk, False) for hk in hkeys)
        pct = (
            (val_sum / total_value * Decimal(100)).quantize(_PERCENT_QUANT)
            if within_budget and total_value > 0
            else None
        )
        positions.append(
            CurrentBookPositionV1(
                holding_key=primary_hkey,
                instrument_id=key_to_inst_id.get(group_key),
                security_ids=all_sids,
                ticker=ticker,
                name=name,
                is_option=is_opt,
                quantity=qty_sum,
                ledger_market_value=val_sum,
                raw_broker_value=raw_sum,
                percent_of_book=pct,
                account_ids=all_aids,
            )
        )
    positions.sort(key=lambda p: (-abs(p.ledger_market_value), p.holding_key))

    if not within_budget:
        return CurrentBookV1(
            market_day=target_day,
            status="unavailable",
            reason_codes=[LEDGER_ERROR_BUDGET_EXCEEDED],
            total_value=None,
            cash_value=None,
            equity_value=None,
            equity_fraction=None,
            error_usd=total_error,
            by_tax_treatment=empty_buckets,
            accounts=book_accounts,
            positions=positions,
            notes=notes,
        )

    equity_value = total_value - total_cash
    equity_fraction = (
        (equity_value / total_value).quantize(_FRACTION_QUANT) if total_value > 0 else None
    )

    # Hard exact-Decimal book invariant across accounts, tax buckets, and equity+cash.
    # Because every account value/cash was quantized to fixed micro-dollars before
    # summation, addition is exact and associative. If an unexpected mismatch ever
    # occurs, fail closed cleanly instead of turning /portfolio-snapshot into a 500.
    acct_sum = sum(
        (a.value for a in book_accounts if a.included_in_totals and a.value is not None), _ZERO
    )
    tax_sum = sum(by_tax.values(), _ZERO)
    if (
        acct_sum != total_value
        or tax_sum != total_value
        or (equity_value + total_cash) != total_value
    ):
        notes.append(
            "CurrentBookV1 reconciliation mismatch across account totals, tax buckets, and equity+cash."
        )
        return CurrentBookV1(
            market_day=target_day,
            status="unavailable",
            reason_codes=["book_invariant_mismatch"],
            total_value=None,
            cash_value=None,
            equity_value=None,
            equity_fraction=None,
            error_usd=total_error,
            by_tax_treatment=empty_buckets,
            accounts=book_accounts,
            positions=positions,
            notes=notes,
        )

    return CurrentBookV1(
        market_day=target_day,
        status="available",
        reason_codes=[],
        total_value=total_value,
        cash_value=total_cash,
        equity_value=equity_value,
        equity_fraction=equity_fraction,
        error_usd=total_error,
        by_tax_treatment=by_tax,
        accounts=book_accounts,
        positions=positions,
        notes=notes,
    )

"""Shared helpers for ingest jobs (upserts for accounts, securities)."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from typing import TypeVar

from sqlalchemy import select
from sqlalchemy.orm import Session

from portfolio_tracker.models import (
    INVESTMENT_ACCOUNT_TYPES,
    Account,
    Item,
    ItemSource,
    Security,
    is_non_investment_subtype,
)
from portfolio_tracker.plaid_client import PlaidAccount, PlaidSecurity

_ResultT = TypeVar("_ResultT")


@dataclass(frozen=True)
class ItemFailure:
    item_id: int
    error: Exception


class ItemsIncompleteError(RuntimeError):
    """Some Items failed and rolled back; the other Items committed.

    The message names Items only. The private detail stays on `failure.error`.
    """

    def __init__(self, job: str, failures: tuple[ItemFailure, ...]) -> None:
        self.failures = failures
        super().__init__(
            f"{job} failed for item(s) " + ", ".join(str(failure.item_id) for failure in failures)
        )


def run_each_plaid_item(
    session: Session, action: Callable[[Item], _ResultT]
) -> tuple[list[_ResultT], tuple[ItemFailure, ...]]:
    """Run `action` on every Plaid Item, each in its own transaction."""
    results: list[_ResultT] = []
    failures: list[ItemFailure] = []
    item_ids = session.scalars(
        select(Item.item_id).where(Item.source == ItemSource.PLAID.value).order_by(Item.item_id)
    ).all()
    for item_id in item_ids:
        try:
            result = action(session.get_one(Item, item_id))
            session.commit()
        except Exception as exc:
            session.rollback()
            failures.append(ItemFailure(item_id, exc))
            continue
        results.append(result)
    return results, tuple(failures)


# Money-market funds whose NAV is essentially fixed at $1/share. We mark
# them as cash equivalents so the historical valuation in the backfill
# uses face value × quantity instead of asking yfinance for prices that
# don't meaningfully exist.
_KNOWN_MONEY_MARKET_TICKERS: frozenset[str] = frozenset(
    {
        "FDRXX",  # Fidelity Government Cash Reserves
        "SPAXX",  # Fidelity Government Money Market
        "FZFXX",  # Fidelity Treasury Money Market
        "SPRXX",  # Fidelity Money Market
        "FCASH",  # Fidelity Brokerage Cash Sweep
        "FDLXX",  # Fidelity Treasury Only Money Market
        "FZDXX",  # Fidelity Money Market Premium
        "FTEXX",  # Fidelity Tax-Exempt Money Market
        "FMOXX",  # Fidelity Municipal Money Market
        "VMFXX",  # Vanguard Federal Money Market
        "VUSXX",  # Vanguard Treasury Money Market
        "VMRXX",  # Vanguard Cash Reserves Federal Money Market
        "VCTXX",  # Vanguard Municipal Cash Management
        "SWVXX",  # Schwab Value Advantage Money
        "SNSXX",  # Schwab U.S. Treasury Money
        "SNVXX",  # Schwab Government Money
        "SWGXX",  # Schwab Government Money Market
        "SNOXX",  # Schwab Treasury Obligations Money
        "TTTXX",  # BlackRock Treasury Trust
        "FMPXX",  # BlackRock TempCash / Liquidity Money Market
        "CASH",
    }
)

_CASH_EQUIVALENT_SECURITY_TYPES: frozenset[str] = frozenset(
    {"cash", "money market", "money_market", "mmf"}
)
_MMF_NAME_MARKERS: tuple[str, ...] = (
    "money market",
    "cash sweep",
    "cash reserves",
    "liquid reserves",
)


def _is_cash_equivalent(plaid_security: PlaidSecurity) -> bool:
    if plaid_security.is_cash_equivalent:
        return True
    ticker = (plaid_security.ticker or "").strip().upper()
    if ticker in _KNOWN_MONEY_MARKET_TICKERS:
        return True
    sec_type = (plaid_security.type or "").strip().lower()
    if sec_type in _CASH_EQUIVALENT_SECURITY_TYPES:
        return True
    # Only treat name-based sweep/money-market phrases as fixed-$1 cash equivalents
    # when the instrument is untickered sweep cash or a 5-letter `*XX` MMF symbol,
    # never for fluctuating-NAV ETFs such as SGOV/SHV/BIL.
    name = (plaid_security.name or "").strip().lower()
    is_mmf_symbol = len(ticker) == 5 and ticker.endswith("XX")
    return (ticker == "" or is_mmf_symbol) and any(marker in name for marker in _MMF_NAME_MARKERS)


def is_investment_account(plaid_account: PlaidAccount) -> bool:
    """Whether to persist this account. Non-investment accounts are dropped."""
    return plaid_account.type in INVESTMENT_ACCOUNT_TYPES and not is_non_investment_subtype(
        plaid_account.subtype
    )


def upsert_account(session: Session, item_id: int, plaid_account: PlaidAccount) -> Account:
    existing = session.execute(
        select(Account).where(Account.plaid_account_id == plaid_account.plaid_account_id)
    ).scalar_one_or_none()
    if existing is not None:
        existing.item_id = item_id
        existing.name = plaid_account.name
        existing.official_name = plaid_account.official_name
        existing.type = plaid_account.type
        existing.subtype = plaid_account.subtype
        existing.mask = plaid_account.mask
        existing.currency = plaid_account.currency
        return existing
    account = Account(
        item_id=item_id,
        plaid_account_id=plaid_account.plaid_account_id,
        name=plaid_account.name,
        official_name=plaid_account.official_name,
        type=plaid_account.type,
        subtype=plaid_account.subtype,
        mask=plaid_account.mask,
        currency=plaid_account.currency,
    )
    session.add(account)
    session.flush()
    return account


def upsert_security(session: Session, plaid_security: PlaidSecurity) -> Security:
    """Find-or-create a Security row for an aggregator-supplied identity.

    Lookup precedence:
      1. **`plaid_security_id`** (the aggregator's internal ID) — exact
         match. The fast path for "I've seen this exact security row
         before from this aggregator."
      2. **`ticker`** — fall back when the aggregator's ID isn't in the
         table yet but a row with the same ticker exists from a *different*
         aggregator. Without this, both Plaid and SnapTrade ingest paths
         create separate rows for the same instrument (NU, VTI, etc.):
         transactions and prices land under different IDs and the walk-back
         drops positions whose `security_id` happens to be the one without
         pulled prices. We adopt the existing row, repoint
         `plaid_security_id` to whichever aggregator we're currently
         seeing, and refresh metadata. Tickers without a value (None or
         empty) skip step 2.
    """
    existing = session.execute(
        select(Security).where(Security.plaid_security_id == plaid_security.plaid_security_id)
    ).scalar_one_or_none()
    if existing is None and plaid_security.ticker:
        existing = session.execute(
            select(Security)
            .where(Security.ticker == plaid_security.ticker)
            .order_by(Security.security_id.asc())
            .limit(1)
        ).scalar_one_or_none()
    if existing is not None:
        # Keep plaid_security_id stable instead of ping-ponging between Plaid
        # and snaptrade:* on every sync. Only upgrade from a snaptrade:* ID to a
        # native Plaid security_id when no other row already owns that ID.
        if (
            existing.plaid_security_id != plaid_security.plaid_security_id
            and existing.plaid_security_id.startswith("snaptrade:")
            and not plaid_security.plaid_security_id.startswith("snaptrade:")
        ):
            existing.plaid_security_id = plaid_security.plaid_security_id
        existing.ticker = plaid_security.ticker
        existing.cusip = plaid_security.cusip
        existing.isin = plaid_security.isin
        existing.name = plaid_security.name
        existing.type = plaid_security.type
        existing.currency = plaid_security.currency
        existing.is_cash_equivalent = _is_cash_equivalent(plaid_security)
        if plaid_security.option_contract is not None:
            existing.option_contract_json = plaid_security.option_contract.model_dump_json()
        return existing
    security = Security(
        plaid_security_id=plaid_security.plaid_security_id,
        ticker=plaid_security.ticker,
        cusip=plaid_security.cusip,
        isin=plaid_security.isin,
        name=plaid_security.name,
        type=plaid_security.type,
        currency=plaid_security.currency,
        is_cash_equivalent=_is_cash_equivalent(plaid_security),
        option_contract_json=plaid_security.option_contract.model_dump_json()
        if plaid_security.option_contract is not None
        else None,
    )
    session.add(security)
    session.flush()
    return security

"""Owner rulings that the calculation services apply in code.

A ruling records an owner-confirmed fact that provider data cannot express.
Each ruling names the exact account and its expected identity, and each one
verifies itself against stored evidence for the requested window. When the
evidence contradicts a ruling, the ruling does not apply, the calculation fails
closed through its normal coverage checks, and data quality reports the
contradiction.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date

from sqlalchemy import func, or_, select
from sqlalchemy.orm import Session

from portfolio_tracker.models import (
    Account,
    AccountValuationObservation,
    HoldingSnapshot,
    InvestmentTransaction,
    Item,
)


@dataclass(frozen=True)
class ZeroValueFlowThroughRuling:
    """An account that receives external contributions and holds no value.

    Contributions arrive as external inflows and sweep to sibling accounts in
    the same return universe, where they are internal. The account itself
    holds nothing at end of day, so it never reports holdings. It stays in the
    flow ledger and is valued at zero instead of blocking every date as an
    account with missing holdings. When ``effective_from`` is set, the ruling
    applies only on dates ``>= effective_from`` (for example after an initial
    balance was swept to a sibling account).
    """

    account_id: int
    institution_name: str
    ruled_on: date
    effective_from: date | None = None


@dataclass(frozen=True)
class AccountInceptionRuling:
    """Owner-confirmed account open date before which the account held zero."""

    account_id: int
    institution_name: str
    opened_on: date
    ruled_on: date


@dataclass(frozen=True)
class ZeroValueDateRules:
    """Verified per-date zero-value exemptions from active owner rulings."""

    flow_through_from: dict[int, date]
    opened_on: dict[int, date]

    def exempt_on(self, day: date) -> frozenset[int]:
        exempt: set[int] = set()
        for account_id, effective_from in self.flow_through_from.items():
            if day >= effective_from:
                exempt.add(account_id)
        for account_id, opened in self.opened_on.items():
            if day < opened:
                exempt.add(account_id)
        return frozenset(exempt)

    def required_on(self, account_ids: frozenset[int], day: date) -> frozenset[int]:
        return account_ids - self.exempt_on(day)


ZERO_VALUE_FLOW_THROUGH: tuple[ZeroValueFlowThroughRuling, ...] = (
    ZeroValueFlowThroughRuling(
        account_id=19,
        institution_name="Fidelity",
        ruled_on=date(2026, 11, 12),
        effective_from=date(2025, 12, 24),
    ),
    ZeroValueFlowThroughRuling(
        account_id=23, institution_name="Schwab", ruled_on=date(2026, 12, 2)
    ),
)

ACCOUNT_INCEPTION_RULINGS: tuple[AccountInceptionRuling, ...] = (
    AccountInceptionRuling(
        account_id=6,
        institution_name="SoFi",
        opened_on=date(2025, 5, 19),
        ruled_on=date(2026, 12, 2),
    ),
    AccountInceptionRuling(
        account_id=8,
        institution_name="SoFi",
        opened_on=date(2025, 8, 20),
        ruled_on=date(2026, 12, 2),
    ),
    AccountInceptionRuling(
        account_id=9,
        institution_name="Fidelity",
        opened_on=date(2026, 1, 5),
        ruled_on=date(2026, 12, 2),
    ),
    AccountInceptionRuling(
        account_id=10,
        institution_name="Fidelity",
        opened_on=date(2025, 12, 23),
        ruled_on=date(2026, 12, 2),
    ),
    AccountInceptionRuling(
        account_id=17,
        institution_name="SoFi",
        opened_on=date(2026, 5, 9),
        ruled_on=date(2026, 12, 2),
    ),
    AccountInceptionRuling(
        account_id=19,
        institution_name="Fidelity",
        opened_on=date(2025, 8, 15),
        ruled_on=date(2026, 12, 2),
    ),
    AccountInceptionRuling(
        account_id=22,
        institution_name="Schwab",
        opened_on=date(2025, 11, 18),
        ruled_on=date(2026, 12, 2),
    ),
)


def _check_account_identity(session: Session, account_id: int, institution_name: str) -> str | None:
    identity = session.execute(
        select(Item.institution_name)
        .join(Account, Account.item_id == Item.item_id)
        .where(Account.account_id == account_id)
    ).scalar_one_or_none()
    if identity is None:
        return "account_missing"
    if (identity or "").strip().lower() != institution_name.strip().lower():
        return "institution_mismatch"
    return None


def zero_value_ruling_contradictions(
    session: Session,
    start_date: date,
    end_date: date,
    rulings: tuple[ZeroValueFlowThroughRuling, ...] | None = None,
) -> dict[int, str]:
    """Return ``{account_id: reason}`` for each flow-through ruling the evidence contradicts."""
    contradictions: dict[int, str] = {}
    for ruling in ZERO_VALUE_FLOW_THROUGH if rulings is None else rulings:
        check_start = (
            start_date if ruling.effective_from is None else max(start_date, ruling.effective_from)
        )
        if end_date < check_start:
            continue
        identity_error = _check_account_identity(
            session, ruling.account_id, ruling.institution_name
        )
        if identity_error is not None:
            contradictions[ruling.account_id] = identity_error
            continue
        holding_rows = session.scalar(
            select(func.count())
            .select_from(HoldingSnapshot)
            .where(HoldingSnapshot.account_id == ruling.account_id)
            .where(HoldingSnapshot.snapshot_date >= check_start)
            .where(HoldingSnapshot.snapshot_date <= end_date)
            .where(
                or_(
                    func.coalesce(HoldingSnapshot.institution_value, 0) != 0,
                    HoldingSnapshot.quantity != 0,
                )
            )
        )
        if holding_rows:
            contradictions[ruling.account_id] = "holdings_reported"
            continue
        valued_rows = session.scalar(
            select(func.count())
            .select_from(AccountValuationObservation)
            .where(AccountValuationObservation.account_id == ruling.account_id)
            .where(AccountValuationObservation.as_of_date >= check_start)
            .where(AccountValuationObservation.as_of_date <= end_date)
            .where(AccountValuationObservation.total_value != 0)
        )
        if valued_rows:
            contradictions[ruling.account_id] = "nonzero_valuation_reported"
    return contradictions


def inception_ruling_contradictions(
    session: Session,
    rulings: tuple[AccountInceptionRuling, ...] | None = None,
) -> dict[int, str]:
    """Return ``{account_id: reason}`` for each inception ruling contradicted by prior evidence."""
    contradictions: dict[int, str] = {}
    for ruling in ACCOUNT_INCEPTION_RULINGS if rulings is None else rulings:
        identity_error = _check_account_identity(
            session, ruling.account_id, ruling.institution_name
        )
        if identity_error is not None:
            contradictions[ruling.account_id] = identity_error
            continue
        holding_rows = session.scalar(
            select(func.count())
            .select_from(HoldingSnapshot)
            .where(HoldingSnapshot.account_id == ruling.account_id)
            .where(HoldingSnapshot.snapshot_date < ruling.opened_on)
            .where(
                or_(
                    func.coalesce(HoldingSnapshot.institution_value, 0) != 0,
                    HoldingSnapshot.quantity != 0,
                )
            )
        )
        if holding_rows:
            contradictions[ruling.account_id] = "holdings_before_inception"
            continue
        valued_rows = session.scalar(
            select(func.count())
            .select_from(AccountValuationObservation)
            .where(AccountValuationObservation.account_id == ruling.account_id)
            .where(AccountValuationObservation.as_of_date < ruling.opened_on)
            .where(AccountValuationObservation.total_value != 0)
        )
        if valued_rows:
            contradictions[ruling.account_id] = "valuation_before_inception"
            continue
        tx_rows = session.scalar(
            select(func.count())
            .select_from(InvestmentTransaction)
            .where(InvestmentTransaction.account_id == ruling.account_id)
            .where(InvestmentTransaction.date < ruling.opened_on)
        )
        if tx_rows:
            contradictions[ruling.account_id] = "transaction_before_inception"
    return contradictions


def zero_value_account_ids(
    session: Session,
    start_date: date,
    end_date: date,
    rulings: tuple[ZeroValueFlowThroughRuling, ...] | None = None,
) -> frozenset[int]:
    """Ruled zero-value accounts whose ruling holds for the whole window."""
    if start_date > end_date:
        return frozenset()
    active = ZERO_VALUE_FLOW_THROUGH if rulings is None else rulings
    contradicted = zero_value_ruling_contradictions(session, start_date, end_date, active)
    return frozenset(
        r.account_id
        for r in active
        if r.account_id not in contradicted
        and (
            r.effective_from is None
            or (start_date >= r.effective_from and end_date >= r.effective_from)
        )
    )


def build_zero_value_date_rules(
    session: Session,
    end_date: date,
    *,
    flow_through_rulings: tuple[ZeroValueFlowThroughRuling, ...] | None = None,
    inception_rulings: tuple[AccountInceptionRuling, ...] | None = None,
) -> ZeroValueDateRules:
    """Build verified per-date zero-value exemptions across active rulings."""
    active_ft = ZERO_VALUE_FLOW_THROUGH if flow_through_rulings is None else flow_through_rulings
    ft_contradicted = zero_value_ruling_contradictions(session, date.min, end_date, active_ft)
    flow_through_from = {
        r.account_id: (r.effective_from or date.min)
        for r in active_ft
        if r.account_id not in ft_contradicted
        and (r.effective_from is None or end_date >= r.effective_from)
    }

    active_inc = ACCOUNT_INCEPTION_RULINGS if inception_rulings is None else inception_rulings
    inc_contradicted = inception_ruling_contradictions(session, active_inc)
    opened_on = {
        r.account_id: r.opened_on for r in active_inc if r.account_id not in inc_contradicted
    }
    return ZeroValueDateRules(flow_through_from=flow_through_from, opened_on=opened_on)

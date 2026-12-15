"""Owner rulings that the calculation services apply in code.

A ruling records an owner-confirmed fact that provider data cannot express.
Each ruling names the exact account and its expected identity, and each one
verifies itself against stored evidence for the requested window. When the
evidence contradicts a ruling, the ruling does not apply, the calculation fails
closed through its normal coverage checks, and data quality reports the
contradiction.
"""

from __future__ import annotations

from bisect import bisect_left
from collections import defaultdict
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
from portfolio_tracker.services._session_cache import get_session_cache
from portfolio_tracker.services.positions_v1 import TaxTreatmentDetail, tax_treatment_detail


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
class AccountTaxTreatmentRuling:
    """Owner-confirmed tax treatment for an account whose feed does not state one.

    The ruling fills a gap; it never overrides provider evidence. When the
    account's subtype, name, or type resolves to a different treatment, the
    ruling is contradicted and does not apply.
    """

    account_id: int
    institution_name: str
    treatment: str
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

TAX_TREATMENT_RULINGS: tuple[AccountTaxTreatmentRuling, ...] = (
    AccountTaxTreatmentRuling(
        account_id=22,
        institution_name="Schwab",
        treatment="taxable",
        ruled_on=date(2026, 12, 14),
    ),
    AccountTaxTreatmentRuling(
        account_id=23,
        institution_name="Schwab",
        treatment="taxable",
        ruled_on=date(2026, 12, 14),
    ),
)


@dataclass(frozen=True)
class _RulingEvidence:
    institutions: dict[int, str | None]
    holding_dates: dict[int, tuple[date, ...]]
    valuation_dates: dict[int, tuple[date, ...]]
    min_tx_date: dict[int, date]


def _load_ruling_evidence(session: Session, account_ids: frozenset[int]) -> _RulingEvidence:
    """Load identity and date-extent evidence for ruling accounts in 4 bulk queries."""
    if not account_ids:
        return _RulingEvidence({}, {}, {}, {})
    cache = get_session_cache(session)
    # Include all static ruling IDs together with requested custom IDs so one
    # 4-query load serves both flow-through and inception rulings for the session.
    default_ids = frozenset(r.account_id for r in ZERO_VALUE_FLOW_THROUGH) | frozenset(
        r.account_id for r in ACCOUNT_INCEPTION_RULINGS
    )
    target_ids = account_ids | default_ids
    cache_key = ("owner_rulings", "evidence", target_ids)
    cached: _RulingEvidence | None = cache.get(cache_key)
    if cached is not None:
        return cached

    institutions: dict[int, str | None] = {
        account_id: institution_name
        for account_id, institution_name in session.execute(
            select(Account.account_id, Item.institution_name)
            .join(Item, Item.item_id == Account.item_id)
            .where(Account.account_id.in_(target_ids))
        ).all()
    }

    holding_dates_map: dict[int, set[date]] = defaultdict(set)
    for account_id, snap_date in session.execute(
        select(HoldingSnapshot.account_id, HoldingSnapshot.snapshot_date)
        .distinct()
        .where(HoldingSnapshot.account_id.in_(target_ids))
        .where(
            or_(
                func.coalesce(HoldingSnapshot.institution_value, 0) != 0,
                HoldingSnapshot.quantity != 0,
            )
        )
    ).all():
        holding_dates_map[account_id].add(snap_date)

    valuation_dates_map: dict[int, set[date]] = defaultdict(set)
    for account_id, as_of in session.execute(
        select(AccountValuationObservation.account_id, AccountValuationObservation.as_of_date)
        .distinct()
        .where(AccountValuationObservation.account_id.in_(target_ids))
        .where(AccountValuationObservation.total_value != 0)
    ).all():
        valuation_dates_map[account_id].add(as_of)

    min_tx_date: dict[int, date] = {}
    for account_id, earliest in session.execute(
        select(InvestmentTransaction.account_id, func.min(InvestmentTransaction.date))
        .where(InvestmentTransaction.account_id.in_(target_ids))
        .group_by(InvestmentTransaction.account_id)
    ).all():
        if earliest is not None:
            min_tx_date[account_id] = earliest

    evidence = _RulingEvidence(
        institutions=institutions,
        holding_dates={aid: tuple(sorted(dates)) for aid, dates in holding_dates_map.items()},
        valuation_dates={aid: tuple(sorted(dates)) for aid, dates in valuation_dates_map.items()},
        min_tx_date=min_tx_date,
    )
    cache[cache_key] = evidence
    return evidence


def _has_date_in_range(sorted_dates: tuple[date, ...], start: date, end: date) -> bool:
    if not sorted_dates:
        return False
    idx = bisect_left(sorted_dates, start)
    return idx < len(sorted_dates) and sorted_dates[idx] <= end


def _check_account_identity_from_evidence(
    evidence: _RulingEvidence, account_id: int, institution_name: str
) -> str | None:
    if account_id not in evidence.institutions:
        return "account_missing"
    identity = evidence.institutions[account_id]
    if identity is None:
        return "account_missing"
    if identity.strip().lower() != institution_name.strip().lower():
        return "institution_mismatch"
    return None


def zero_value_ruling_contradictions(
    session: Session,
    start_date: date,
    end_date: date,
    rulings: tuple[ZeroValueFlowThroughRuling, ...] | None = None,
) -> dict[int, str]:
    """Return ``{account_id: reason}`` for each flow-through ruling the evidence contradicts."""
    active = ZERO_VALUE_FLOW_THROUGH if rulings is None else rulings
    applicable = [
        (
            ruling,
            start_date if ruling.effective_from is None else max(start_date, ruling.effective_from),
        )
        for ruling in active
        if end_date
        >= (start_date if ruling.effective_from is None else max(start_date, ruling.effective_from))
    ]
    if not applicable:
        return {}
    evidence = _load_ruling_evidence(session, frozenset(r.account_id for r, _ in applicable))
    contradictions: dict[int, str] = {}
    for ruling, check_start in applicable:
        identity_error = _check_account_identity_from_evidence(
            evidence, ruling.account_id, ruling.institution_name
        )
        if identity_error is not None:
            contradictions[ruling.account_id] = identity_error
            continue
        if _has_date_in_range(
            evidence.holding_dates.get(ruling.account_id, ()), check_start, end_date
        ):
            contradictions[ruling.account_id] = "holdings_reported"
            continue
        if _has_date_in_range(
            evidence.valuation_dates.get(ruling.account_id, ()), check_start, end_date
        ):
            contradictions[ruling.account_id] = "nonzero_valuation_reported"
    return contradictions


def inception_ruling_contradictions(
    session: Session,
    rulings: tuple[AccountInceptionRuling, ...] | None = None,
) -> dict[int, str]:
    """Return ``{account_id: reason}`` for each inception ruling contradicted by prior evidence."""
    active = ACCOUNT_INCEPTION_RULINGS if rulings is None else rulings
    if not active:
        return {}
    evidence = _load_ruling_evidence(session, frozenset(r.account_id for r in active))
    contradictions: dict[int, str] = {}
    for ruling in active:
        identity_error = _check_account_identity_from_evidence(
            evidence, ruling.account_id, ruling.institution_name
        )
        if identity_error is not None:
            contradictions[ruling.account_id] = identity_error
            continue
        h_dates = evidence.holding_dates.get(ruling.account_id, ())
        if h_dates and h_dates[0] < ruling.opened_on:
            contradictions[ruling.account_id] = "holdings_before_inception"
            continue
        v_dates = evidence.valuation_dates.get(ruling.account_id, ())
        if v_dates and v_dates[0] < ruling.opened_on:
            contradictions[ruling.account_id] = "valuation_before_inception"
            continue
        earliest_tx = evidence.min_tx_date.get(ruling.account_id)
        if earliest_tx is not None and earliest_tx < ruling.opened_on:
            contradictions[ruling.account_id] = "transaction_before_inception"
    return contradictions


def _tax_treatment_contradiction(
    account: Account, inferred: TaxTreatmentDetail, ruling: AccountTaxTreatmentRuling
) -> str | None:
    institution = account.item.institution_name or ""
    if institution.strip().lower() != ruling.institution_name.strip().lower():
        return "institution_mismatch"
    if inferred.treatment not in ("unknown", ruling.treatment):
        return "provider_tax_treatment_differs"
    return None


def applicable_tax_treatment_ruling(
    account: Account, rulings: tuple[AccountTaxTreatmentRuling, ...] | None = None
) -> AccountTaxTreatmentRuling | None:
    """The owner ruling for this account, unless provider evidence contradicts it."""
    active = TAX_TREATMENT_RULINGS if rulings is None else rulings
    for ruling in active:
        if ruling.account_id == account.account_id:
            inferred = tax_treatment_detail(account.type, account.subtype, account.name)
            if _tax_treatment_contradiction(account, inferred, ruling) is None:
                return ruling
    return None


def account_tax_treatment(
    account: Account, rulings: tuple[AccountTaxTreatmentRuling, ...] | None = None
) -> TaxTreatmentDetail:
    """The account's five-way treatment: an uncontradicted owner ruling, else inference."""
    ruling = applicable_tax_treatment_ruling(account, rulings)
    if ruling is None:
        return tax_treatment_detail(account.type, account.subtype, account.name)
    return TaxTreatmentDetail(
        treatment=ruling.treatment,
        evidence=f"owner_ruling:{ruling.treatment} (confirmed {ruling.ruled_on})",
        confidence="high",
    )


def tax_treatment_ruling_contradictions(
    session: Session, rulings: tuple[AccountTaxTreatmentRuling, ...] | None = None
) -> dict[int, str]:
    """Return ``{account_id: reason}`` for each tax-treatment ruling that does not apply."""
    active = TAX_TREATMENT_RULINGS if rulings is None else rulings
    contradictions: dict[int, str] = {}
    for ruling in active:
        account = session.get(Account, ruling.account_id)
        if account is None:
            contradictions[ruling.account_id] = "account_missing"
            continue
        inferred = tax_treatment_detail(account.type, account.subtype, account.name)
        reason = _tax_treatment_contradiction(account, inferred, ruling)
        if reason is not None:
            contradictions[ruling.account_id] = reason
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

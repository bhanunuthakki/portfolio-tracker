"""Each account's tax treatment: the owner's choice, else the classifier.

Precedence:

* A choice made on this account wins over all provider evidence. If the
  provider's explicit subtype means something else, data quality reports it.
* A choice carried over from an earlier link of the same account fills in or
  replaces weaker evidence (name, type), but never an explicit provider
  subtype, because the match rests on the institution and account number.

A carried choice needs one certain match: the same institution, the same
account number with at least three digits, one stored choice, and no other
active account with that identity. Otherwise it does not apply, the account
keeps the classifier's value, and the Accounts page shows it.
"""

from __future__ import annotations

import re
from collections import defaultdict
from dataclasses import dataclass

from sqlalchemy import select
from sqlalchemy.orm import Session

from portfolio_tracker.models import Account, AccountTaxOverride, Item
from portfolio_tracker.services.tax_treatment import TaxTreatmentDetail, tax_treatment_detail

_MIN_IDENTITY_DIGITS = 3

Identity = tuple[str, str]


@dataclass(frozen=True)
class AppliedChoice:
    """A stored choice resolved to a linked account."""

    override: AccountTaxOverride
    account_id: int
    carried_over: bool
    survives_relink: bool


@dataclass(frozen=True)
class ContradictedChoice:
    account_id: int
    choice: str
    provider_treatment: str
    applied: bool


def account_identity(institution_name: str | None, mask: str | None) -> Identity | None:
    """What recognizes one real account after a relink, or None when nothing does.

    Some brokerages send a label instead of a number ("Equity Awards"). A label
    can belong to two people, so it is not an identity.
    """
    institution = (institution_name or "").strip().lower()
    number = re.sub(r"[^a-z0-9]", "", (mask or "").lower())
    if not institution or sum(c.isdigit() for c in number) < _MIN_IDENTITY_DIGITS:
        return None
    return institution, number


def resolve_tax_choices(session: Session) -> dict[int, AppliedChoice]:
    """Match every stored choice to the linked account it belongs to now."""
    overrides = session.scalars(select(AccountTaxOverride)).all()
    if not overrides:
        return {}
    rows = session.execute(
        select(Account.account_id, Account.mask, Item.institution_name, Item.is_data_active).join(
            Item, Item.item_id == Account.item_id
        )
    ).all()
    identities = {aid: account_identity(institution, mask) for aid, mask, institution, _ in rows}
    active_by_identity: dict[Identity, set[int]] = defaultdict(set)
    for account_id, _, _, is_active in rows:
        identity = identities[account_id]
        if identity is not None and is_active:
            active_by_identity[identity].add(account_id)

    own = {o.account_id: o for o in overrides if o.account_id is not None}
    stored_by_identity: dict[Identity, list[AccountTaxOverride]] = defaultdict(list)
    for override in overrides:
        identity = account_identity(override.institution_name, override.account_mask)
        if identity is not None:
            stored_by_identity[identity].append(override)

    applied: dict[int, AppliedChoice] = {}
    for account_id, identity in identities.items():
        override = own.get(account_id)
        carried_over = False
        if override is None and identity is not None:
            stored = stored_by_identity[identity]
            if len(stored) == 1 and not active_by_identity[identity] - {account_id}:
                override, carried_over = stored[0], True
        if override is not None:
            applied[account_id] = AppliedChoice(
                override, account_id, carried_over, identity is not None
            )
    return applied


def _provider_details(session: Session) -> dict[int, TaxTreatmentDetail]:
    rows = session.execute(
        select(Account.account_id, Account.type, Account.subtype, Account.name)
    ).all()
    return {aid: tax_treatment_detail(type_, sub, name) for aid, type_, sub, name in rows}


def _contradiction(choice: AppliedChoice, provider: TaxTreatmentDetail) -> bool:
    explicit = provider.confidence == "high"
    return explicit and provider.treatment != choice.override.tax_treatment


def account_tax_treatments(session: Session) -> dict[int, TaxTreatmentDetail]:
    """The treatment every consumer must use, for every stored account."""
    details = _provider_details(session)
    for account_id, choice in resolve_tax_choices(session).items():
        if choice.carried_over and _contradiction(choice, details[account_id]):
            continue
        treatment = choice.override.tax_treatment
        origin = " (from an earlier link)" if choice.carried_over else ""
        details[account_id] = TaxTreatmentDetail(
            treatment=treatment, evidence=f"owner_choice:{treatment}{origin}", confidence="high"
        )
    return details


def contradicted_tax_choices(session: Session) -> list[ContradictedChoice]:
    """Choices that differ from the provider's explicit subtype."""
    details = _provider_details(session)
    return [
        ContradictedChoice(
            account_id,
            choice.override.tax_treatment,
            details[account_id].treatment,
            applied=not choice.carried_over,
        )
        for account_id, choice in sorted(resolve_tax_choices(session).items())
        if _contradiction(choice, details[account_id])
    ]


def set_tax_choice(
    session: Session, account: Account, treatment: str, notes: str | None
) -> AppliedChoice:
    """Store the choice on this account; a carried-over choice moves here."""
    current = resolve_tax_choices(session).get(account.account_id)
    override = current.override if current is not None else AccountTaxOverride()
    override.account_id = account.account_id
    override.institution_name = account.item.institution_name
    override.account_mask = account.mask
    override.tax_treatment = treatment
    override.notes = notes
    session.add(override)
    session.commit()
    session.refresh(override)
    identity = account_identity(override.institution_name, override.account_mask)
    return AppliedChoice(override, account.account_id, False, identity is not None)


def clear_tax_choice(session: Session, account_id: int) -> bool:
    """Delete the choice that applies to this account. False when there is none."""
    current = resolve_tax_choices(session).get(account_id)
    if current is None:
        return False
    session.delete(current.override)
    session.commit()
    return True

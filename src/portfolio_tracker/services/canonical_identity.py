"""Canonical cross-provider identity for Instruments and Accounts.

Linking rules (strict, zero silent guesses):
  * Instruments link automatically ONLY on exact normalized CUSIP (9 chars),
    exact normalized ISIN (12 chars), or exact canonical OCC option symbol.
    Bare ticker symbols are NEVER merged automatically because tickers are
    reused across issuers and share classes.
  * Accounts link to a permanent ``CanonicalAccount`` via
    ``AccountProviderLink(provider, provider_account_id)`` so unlinking or
    re-linking a connection closes a provider link rather than erasing history.
"""

from __future__ import annotations

import json
import uuid
from dataclasses import dataclass
from datetime import UTC, datetime
from decimal import Decimal

from sqlalchemy import select
from sqlalchemy.orm import Session

from portfolio_tracker.models import (
    Account,
    AccountProviderLink,
    CanonicalAccount,
    Instrument,
    Item,
    OperationRun,
    Security,
)
from portfolio_tracker.services.evidence import canonical_sha256
from portfolio_tracker.services.option_contracts import (
    OptionContract,
    option_from_occ,
    stored_option,
)
from portfolio_tracker.services.positioning import classify_asset_type


def _clean_cusip(raw: str | None) -> str | None:
    if not raw:
        return None
    cleaned = raw.strip().upper()
    return cleaned if len(cleaned) == 9 and cleaned.isalnum() else None


def _clean_isin(raw: str | None) -> str | None:
    if not raw:
        return None
    cleaned = raw.strip().upper()
    return cleaned if len(cleaned) == 12 and cleaned.isalnum() else None


def _format_canonical_occ(opt: OptionContract) -> str:
    root = opt.underlying_ticker.strip().upper().ljust(6)
    expiry = opt.expiration_date.strftime("%y%m%d")
    side = "C" if opt.contract_type == "call" else "P"
    strike_int = int((opt.strike_price * Decimal(1000)).quantize(Decimal(1)))
    return f"{root}{expiry}{side}{strike_int:08d}"


def _clean_occ(sec: Security) -> str | None:
    parsed = stored_option(sec.option_contract_json, sec.ticker)
    if parsed is not None:
        return _format_canonical_occ(parsed)
    if sec.ticker:
        from_ticker = option_from_occ(sec.ticker)
        if from_ticker is not None:
            return _format_canonical_occ(from_ticker)
    return None


def canonical_instrument_key(sec: Security) -> tuple[str, str | None, str | None, str | None]:
    """Return ``(canonical_key, cusip, isin, occ_symbol)`` without bare-ticker merging."""
    occ = _clean_occ(sec)
    cusip = _clean_cusip(sec.cusip)
    isin = _clean_isin(sec.isin)
    if occ is not None:
        return f"occ:{occ}", cusip, isin, occ
    if cusip is not None:
        return f"cusip:{cusip}", cusip, isin, None
    if isin is not None:
        return f"isin:{isin}", None, isin, None
    return f"unlinked:security:{sec.security_id}", None, None, None


@dataclass(frozen=True)
class CanonicalIdentitySyncResult:
    instruments_created: int
    securities_linked: int
    canonical_accounts_created: int
    provider_links_created: int


def sync_canonical_identities(session: Session) -> CanonicalIdentitySyncResult:
    """Idempotently populate ``instruments``, ``canonical_accounts``, and links."""
    instruments_by_key = {
        inst.canonical_key: inst for inst in session.scalars(select(Instrument)).all()
    }
    instruments_created = 0
    securities_linked = 0

    for sec in session.scalars(select(Security).order_by(Security.security_id)).all():
        key, cusip, isin, occ = canonical_instrument_key(sec)
        inst = instruments_by_key.get(key)
        if inst is None:
            asset_class = classify_asset_type(sec.type, sec.is_cash_equivalent).value
            inst = Instrument(
                canonical_key=key,
                cusip=cusip,
                isin=isin,
                occ_symbol=occ,
                primary_ticker=sec.ticker.strip().upper() if sec.ticker else None,
                name=sec.name,
                asset_class=asset_class,
                is_cash_equivalent=bool(sec.is_cash_equivalent),
            )
            session.add(inst)
            session.flush()
            instruments_by_key[key] = inst
            instruments_created += 1
        if sec.instrument_id != inst.instrument_id:
            sec.instrument_id = inst.instrument_id
            securities_linked += 1

    acct_rows = session.execute(
        select(Account, Item)
        .join(Item, Item.item_id == Account.item_id)
        .order_by(Account.account_id)
    ).all()
    acct_by_ext_key: dict[tuple[str, str], tuple[Account, Item]] = {
        (item.source, acct.plaid_account_id): (acct, item) for acct, item in acct_rows
    }
    acct_item_active: dict[tuple[str, str], bool] = {
        ext_key: bool(item.is_data_active) for ext_key, (_acct, item) in acct_by_ext_key.items()
    }

    now = datetime.now(UTC)
    existing_links = {
        (link.provider, link.provider_account_id): link
        for link in session.scalars(select(AccountProviderLink)).all()
    }
    canonical_accounts_created = 0
    provider_links_created = 0

    # Pass 1 (closures first): close provider links whose underlying Item was
    # unlinked or deactivated so subsequent relinks can recover canonical identity.
    for ext_key, link in existing_links.items():
        is_active = acct_item_active.get(ext_key, False)
        if not is_active and link.valid_to is None:
            link.valid_to = now
            link.closed_reason = "item_inactive"
            link.is_primary = False

    active_canonical_ids: set[int] = {
        link.canonical_account_id for link in existing_links.values() if link.valid_to is None
    }

    # Pass 2 (reopenings): reactivate closed `item_inactive` links ONLY if no
    # other active account currently owns that CanonicalAccount; if another
    # active account took ownership via relink recovery, allocate a dedicated
    # CanonicalAccount so two active accounts NEVER share one canonical ID.
    for ext_key, link in sorted(existing_links.items()):
        is_active = acct_item_active.get(ext_key, False)
        if is_active and link.valid_to is not None and link.closed_reason == "item_inactive":
            prior_canonical_account_id = int(link.canonical_account_id)
            prior_valid_from = link.valid_from
            prior_ended_at = link.valid_to
            prior_closed_reason = link.closed_reason
            acct, item = acct_by_ext_key[ext_key]
            if link.canonical_account_id not in active_canonical_ids:
                reallocated = False
                link.valid_to = None
                link.closed_reason = None
                link.is_primary = True
                active_canonical_ids.add(link.canonical_account_id)
            else:
                reallocated = True
                new_ca = CanonicalAccount(
                    display_name=acct.name,
                    institution_name=item.institution_name,
                    account_mask=acct.mask,
                )
                session.add(new_ca)
                session.flush()
                canonical_accounts_created += 1
                link.canonical_account_id = new_ca.canonical_account_id
                link.valid_from = now
                link.valid_to = None
                link.closed_reason = None
                link.is_primary = True
                acct.canonical_account_ref_id = new_ca.canonical_account_id
                active_canonical_ids.add(new_ca.canonical_account_id)

            run_id = uuid.uuid4().hex
            receipt_payload = {
                "account_id": int(acct.account_id),
                "canonical_account_id": int(link.canonical_account_id),
                "prior_canonical_account_id": prior_canonical_account_id,
                "prior_closed_reason": prior_closed_reason,
                "prior_ended_at": prior_ended_at.isoformat(),
                "prior_valid_from": prior_valid_from.isoformat() if prior_valid_from else None,
                "provider": str(link.provider),
                "reactivated_at": now.isoformat(),
                "reallocated": reallocated,
            }
            plan_digest = canonical_sha256(
                {
                    "operation": "canonical_link_reactivated",
                    "run_id": run_id,
                    **receipt_payload,
                }
            )
            session.add(
                OperationRun(
                    run_id=run_id,
                    operation="canonical_link_reactivated",
                    idempotency_key=f"canonical_link_reactivated:{run_id}",
                    plan_digest=plan_digest,
                    status="succeeded",
                    requested_at=now,
                    finished_at=now,
                    receipt_json=json.dumps(receipt_payload, sort_keys=True, separators=(",", ":")),
                    error_code=None,
                )
            )

    canonical_by_inst_mask: dict[tuple[str, str], list[CanonicalAccount]] = {}
    for ca in session.scalars(
        select(CanonicalAccount).order_by(CanonicalAccount.canonical_account_id)
    ).all():
        if ca.institution_name and ca.account_mask:
            key_pair = (ca.institution_name.strip().lower(), ca.account_mask.strip())
            canonical_by_inst_mask.setdefault(key_pair, []).append(ca)

    for acct, item in acct_rows:
        ext_key = (item.source, acct.plaid_account_id)
        link = existing_links.get(ext_key)
        if link is not None:
            if link.account_id != acct.account_id:
                link.account_id = acct.account_id
            if acct.canonical_account_ref_id != link.canonical_account_id:
                acct.canonical_account_ref_id = link.canonical_account_id
            continue

        # Relink recovery: reuse an existing CanonicalAccount ONLY when
        # (institution_name, account_mask) matches one candidate whose prior
        # links are ALL closed (never silently merge two active accounts).
        chosen_canonical: CanonicalAccount | None = None
        if item.is_data_active and item.institution_name and acct.mask:
            candidates = [
                ca
                for ca in canonical_by_inst_mask.get(
                    (item.institution_name.strip().lower(), acct.mask.strip()), []
                )
                if ca.canonical_account_id not in active_canonical_ids
            ]
            if len(candidates) == 1:
                chosen_canonical = candidates[0]

        if chosen_canonical is None:
            chosen_canonical = CanonicalAccount(
                display_name=acct.name,
                institution_name=item.institution_name,
                account_mask=acct.mask,
            )
            session.add(chosen_canonical)
            session.flush()
            canonical_accounts_created += 1
            if item.institution_name and acct.mask:
                canonical_by_inst_mask.setdefault(
                    (item.institution_name.strip().lower(), acct.mask.strip()), []
                ).append(chosen_canonical)

        new_link = AccountProviderLink(
            canonical_account_id=chosen_canonical.canonical_account_id,
            account_id=acct.account_id,
            provider=item.source,
            provider_account_id=acct.plaid_account_id,
            is_primary=bool(item.is_data_active),
            valid_from=now,
            valid_to=None if item.is_data_active else now,
            closed_reason=None if item.is_data_active else "item_inactive",
        )
        session.add(new_link)
        existing_links[ext_key] = new_link
        if item.is_data_active:
            active_canonical_ids.add(chosen_canonical.canonical_account_id)
        acct.canonical_account_ref_id = chosen_canonical.canonical_account_id
        provider_links_created += 1

    session.flush()
    return CanonicalIdentitySyncResult(
        instruments_created=instruments_created,
        securities_linked=securities_linked,
        canonical_accounts_created=canonical_accounts_created,
        provider_links_created=provider_links_created,
    )


def security_instrument_ids(session: Session) -> dict[int, int | None]:
    """Read-only lookup ``security_id -> instrument_id`` without mutating the DB."""
    return {
        int(sid): int(iid) if iid is not None else None
        for sid, iid in session.execute(select(Security.security_id, Security.instrument_id)).all()
    }

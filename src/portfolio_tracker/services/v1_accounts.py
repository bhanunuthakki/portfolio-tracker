"""`GET /api/v1/accounts` — normalized accounts with canonical identity,
detailed Tax treatment, inclusion state, value, and freshness.

The SC-2 canonical-account contract (`docs/api/v1-overview.md`):
consumers never deduplicate by comparing balances. Today the tracker models
cross-provider duplication at the Item level (`Item.is_data_active` retires a
redundant aggregator connection), so:

  * an account on an active item is its own canonical representative
    (``canonical_account_id == account_id``, ``included_in_totals=True``);
  * an account on a retired item is excluded (``included_in_totals=False``,
    ``exclusion_reason='operator_excluded'``) with ``canonical_account_id=None``
    and a ``NO_CANONICAL_LINK`` warning — the cross-provider counterpart link
    is not modeled yet, and the contract says so rather than guessing.

Values come from each account's own latest holdings snapshot (sum of
``institution_value``), so an excluded or lagging account still reports the
last thing its provider observed, dated.
"""

from __future__ import annotations

from datetime import date, datetime, timedelta
from decimal import Decimal

from pydantic import BaseModel
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from portfolio_tracker.models import (
    Account,
    AccountValuationObservation,
    HoldingSnapshot,
    Item,
    is_non_investment_subtype,
)
from portfolio_tracker.services.account_tax import account_tax_treatments
from portfolio_tracker.services.v1_common import (
    W_NO_CANONICAL_LINK,
    W_UNKNOWN_TAX_TREATMENT,
    V1AccountCoverage,
    V1Meta,
    V1Warning,
    build_meta,
)

EXCLUSION_OPERATOR: str = "operator_excluded"
EXCLUSION_NON_INVESTMENT: str = "non_investment_account"


class AccountV1(BaseModel):
    """One normalized account with provenance — the SC-1/SC-2 contract."""

    account_id: int
    canonical_account_id: int | None
    provider: str
    institution: str | None
    name: str
    official_name: str | None
    type: str
    subtype: str | None
    mask: str | None
    active: bool
    included_in_totals: bool
    exclusion_reason: str | None
    tax_treatment: str
    tax_treatment_evidence: str | None
    tax_treatment_confidence: str
    # Sum of institution_value over the account's own latest snapshot; None
    # when the account has never had a holdings row.
    value: Decimal | None
    value_currency: str
    holdings_as_of: date | None
    last_successful_sync_at: datetime | None
    warnings: list[V1Warning]


class AccountsV1Result(BaseModel):
    meta: V1Meta
    accounts: list[AccountV1]


def _account_snapshot_values(
    session: Session,
) -> dict[int, tuple[date, Decimal]]:
    """Each account's own latest snapshot date and total value on that date."""
    latest_subq = (
        select(
            HoldingSnapshot.account_id.label("account_id"),
            func.max(HoldingSnapshot.snapshot_date).label("latest_date"),
        )
        .group_by(HoldingSnapshot.account_id)
        .subquery()
    )
    rows = session.execute(
        select(
            latest_subq.c.account_id,
            latest_subq.c.latest_date,
            func.coalesce(func.sum(HoldingSnapshot.institution_value), 0),
        )
        .join(
            HoldingSnapshot,
            (HoldingSnapshot.account_id == latest_subq.c.account_id)
            & (HoldingSnapshot.snapshot_date == latest_subq.c.latest_date),
        )
        .group_by(latest_subq.c.account_id, latest_subq.c.latest_date)
    ).all()
    return {
        int(account_id): (latest_date, Decimal(str(total if total is not None else 0)))
        for account_id, latest_date, total in rows
    }


def _latest_empty_observations(
    session: Session,
) -> dict[int, tuple[date, date]]:
    """Latest verified-empty ($0, complete) valuation observation per account.

    Returns ``{account_id: (as_of_date, fetched_date)}`` so an active investment
    account that synced cleanly with zero holdings reports ``value=0`` rather than
    ``None`` (which is indistinguishable from a missing valuation).
    """
    rows = session.execute(
        select(
            AccountValuationObservation.account_id,
            AccountValuationObservation.as_of_date,
            AccountValuationObservation.fetched_at,
        )
        .where(AccountValuationObservation.is_complete.is_(True))
        .where(AccountValuationObservation.is_empty.is_(True))
        .where(AccountValuationObservation.total_value == 0)
        .order_by(
            AccountValuationObservation.account_id,
            AccountValuationObservation.fetched_at.desc(),
            AccountValuationObservation.as_of_date.desc(),
        )
    ).all()
    out: dict[int, tuple[date, date]] = {}
    for account_id, obs_as_of, fetched_at in rows:
        aid = int(account_id)
        if aid not in out and obs_as_of is not None and fetched_at is not None:
            out[aid] = (obs_as_of, fetched_at.date())
    return out


def build_accounts_result(
    session: Session,
    *,
    today: date | None = None,
    generated_at: datetime | None = None,
) -> AccountsV1Result:
    rows = session.execute(
        select(Account, Item).join(Item, Item.item_id == Account.item_id).order_by(Account.name)
    ).all()
    values = _account_snapshot_values(session)
    empty_obs = _latest_empty_observations(session)
    account_tax = account_tax_treatments(session)

    accounts: list[AccountV1] = []
    included: list[int] = []
    excluded: list[int] = []
    lagging: list[int] = []
    providers: set[str] = set()
    global_warnings: list[V1Warning] = []
    last_sync: datetime | None = None
    as_of: date | None = None

    # as_of = latest snapshot date across INCLUDED investment accounts (matches the
    # holdings/positions consolidation rule).
    for account, item in rows:
        if (
            item.is_data_active
            and not is_non_investment_subtype(account.subtype)
            and account.account_id in values
        ):
            d = values[account.account_id][0]
            as_of = d if as_of is None or d > as_of else as_of
    if as_of is None:
        for account, item in rows:
            if (
                item.is_data_active
                and not is_non_investment_subtype(account.subtype)
                and account.account_id in empty_obs
            ):
                d = empty_obs[account.account_id][0]
                as_of = d if as_of is None or d > as_of else as_of

    for account, item in rows:
        detail = account_tax[account.account_id]
        holdings_as_of, value = values.get(account.account_id, (None, None))
        non_investment = is_non_investment_subtype(account.subtype)
        is_included = item.is_data_active and not non_investment
        if holdings_as_of is None and value is None and account.account_id in empty_obs:
            obs_as_of, obs_fetched_date = empty_obs[account.account_id]
            value = Decimal("0")
            # A verified-empty account synced on/after the book's as_of date within a
            # weekend/holiday window is current (not lagging).
            if (
                as_of is not None
                and obs_fetched_date >= as_of
                and obs_as_of >= as_of - timedelta(days=4)
            ):
                holdings_as_of = as_of
            else:
                holdings_as_of = obs_as_of
        acct_warnings: list[V1Warning] = []
        if is_included:
            included.append(account.account_id)
            canonical: int | None = account.account_id
            exclusion_reason = None
            providers.add(item.source)
            if item.last_refreshed_at is not None and (
                last_sync is None or item.last_refreshed_at > last_sync
            ):
                last_sync = item.last_refreshed_at
            if holdings_as_of is not None and as_of is not None and holdings_as_of < as_of:
                lagging.append(account.account_id)
        elif non_investment and item.is_data_active:
            excluded.append(account.account_id)
            canonical = None
            exclusion_reason = EXCLUSION_NON_INVESTMENT
        else:
            excluded.append(account.account_id)
            canonical = None
            exclusion_reason = EXCLUSION_OPERATOR
            acct_warnings.append(
                V1Warning(
                    code=W_NO_CANONICAL_LINK,
                    message=(
                        "Excluded account has no modeled cross-provider counterpart "
                        "link; do not re-add its value to totals."
                    ),
                    scope=f"account:{account.account_id}",
                )
            )
        if detail.treatment == "unknown":
            warning = V1Warning(
                code=W_UNKNOWN_TAX_TREATMENT,
                message=(
                    "Tax treatment could not be inferred from the provider's type, "
                    "subtype or name; set it on the Accounts page. "
                    "Consumers must not silently classify this account."
                ),
                scope=f"account:{account.account_id}",
            )
            acct_warnings.append(warning)
            if is_included:
                global_warnings.append(warning)
        accounts.append(
            AccountV1(
                account_id=account.account_id,
                canonical_account_id=canonical,
                provider=item.source,
                institution=item.institution_name,
                name=account.name,
                official_name=account.official_name,
                type=account.type,
                subtype=account.subtype,
                mask=account.mask,
                active=item.is_data_active,
                included_in_totals=is_included,
                exclusion_reason=exclusion_reason,
                tax_treatment=detail.treatment,
                tax_treatment_evidence=detail.evidence,
                tax_treatment_confidence=detail.confidence,
                value=value,
                value_currency=account.currency,
                holdings_as_of=holdings_as_of,
                last_successful_sync_at=item.last_refreshed_at,
                warnings=acct_warnings,
            )
        )

    coverage = V1AccountCoverage(
        included_account_ids=sorted(included),
        excluded_account_ids=sorted(excluded),
        lagging_account_ids=sorted(lagging),
    )
    meta = build_meta(
        as_of=as_of,
        source_providers=sorted(providers),
        coverage=coverage,
        last_successful_sync_at=last_sync,
        warnings=global_warnings,
        links={
            "portfolio_snapshot": "/api/v1/portfolio-snapshot",
            "positions": "/api/v1/portfolio/positions",
            "positioning": "/api/v1/analytics/positioning",
        },
        today=today,
        generated_at=generated_at,
    )
    return AccountsV1Result(meta=meta, accounts=accounts)


def accounts_envelope(
    accounts: AccountsV1Result,
    *,
    as_of: date | None,
    methodology: str,
    links: dict[str, str],
    methodology_version: str = "1",
    included_account_ids: frozenset[int] | None = None,
    narrow_sources_to_included: bool = False,
    warnings: list[V1Warning] | None = None,
    today: date | None = None,
    generated_at: datetime | None = None,
) -> V1Meta:
    """Envelope for a resource whose sources, coverage, and last sync come
    from the accounts builder.

    ``included_account_ids`` narrows the coverage: every other account counts
    as excluded. ``narrow_sources_to_included`` also narrows the source
    providers and the last successful sync to those accounts.
    """
    accounts_meta = accounts.meta
    coverage = accounts_meta.account_coverage
    source_providers = accounts_meta.source_providers
    last_successful_sync_at = accounts_meta.last_successful_sync_at
    if included_account_ids is not None:
        previously_included = set(coverage.included_account_ids)
        coverage = V1AccountCoverage(
            included_account_ids=sorted(included_account_ids),
            excluded_account_ids=sorted(
                set(coverage.excluded_account_ids) | (previously_included - included_account_ids)
            ),
            lagging_account_ids=sorted(set(coverage.lagging_account_ids) & included_account_ids),
        )
        if narrow_sources_to_included:
            included_accounts = [
                account
                for account in accounts.accounts
                if account.account_id in included_account_ids
            ]
            source_providers = sorted({account.provider for account in included_accounts})
            sync_times = [
                account.last_successful_sync_at
                for account in included_accounts
                if account.last_successful_sync_at is not None
            ]
            last_successful_sync_at = max(sync_times) if sync_times else None
    return build_meta(
        as_of=as_of,
        source_providers=source_providers,
        coverage=coverage,
        last_successful_sync_at=last_successful_sync_at,
        warnings=warnings or [],
        links=links,
        methodology=methodology,
        methodology_version=methodology_version,
        today=today,
        generated_at=generated_at,
    )

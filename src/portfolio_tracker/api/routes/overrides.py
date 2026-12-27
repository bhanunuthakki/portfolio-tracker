"""User-managed overrides for fields the aggregator didn't supply.

Override types:
  * cost-basis  — total dollars paid for a position in a specific account.
    Used when Plaid/SnapTrade returns NULL cost_basis. Records the quantity it
    covers, so a later trade marks it stale (`services/cost_basis.py`).
  * ticker      — yfinance-compatible symbol for a security Plaid couldn't
    ticker. Re-run `jobs/prices.py` after setting one to populate history.
  * transaction — per-tx cashflow classification override. Lets the user
    force a row to count as contribution / withdrawal / internal so the
    contribution number on the chart matches their mental model.
  * tax-treatment — the account's tax type. Wins over provider evidence and is
    found again after a relink (`services/account_tax.py`).

All endpoints are idempotent (PUT semantics — set or replace).
"""

from __future__ import annotations

from datetime import date
from decimal import Decimal
from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException, status
from sqlalchemy import select
from sqlalchemy.orm import Session

from portfolio_tracker.db import get_session
from portfolio_tracker.models import (
    Account,
    CostBasisOverride,
    HoldingSnapshot,
    InvestmentTransaction,
    Security,
    SecurityClassification,
    TickerOverride,
    TransactionOverride,
)
from portfolio_tracker.schemas import (
    AccountTaxOverrideIn,
    AccountTaxOverrideOut,
    BulkTransactionOverrideIn,
    CostBasisOverrideIn,
    CostBasisOverrideOut,
    SecurityClassificationIn,
    SecurityClassificationOut,
    TickerOverrideIn,
    TickerOverrideOut,
    TransactionOverrideIn,
    TransactionOverrideOut,
)
from portfolio_tracker.services.account_tax import (
    AppliedChoice,
    clear_tax_choice,
    resolve_tax_choices,
    set_tax_choice,
)

_VALID_TX_CLASSIFICATIONS: frozenset[str] = frozenset({"external_in", "external_out", "internal"})

router = APIRouter(prefix="/api/overrides", tags=["overrides"])


# ---- cost basis -----------------------------------------------------------


def _serialize_cost_basis(
    ov: CostBasisOverride, account: Account, security: Security
) -> CostBasisOverrideOut:
    return CostBasisOverrideOut(
        account_id=ov.account_id,
        security_id=ov.security_id,
        account_name=account.name,
        ticker=security.ticker,
        security_name=security.name,
        total_cost_basis=ov.total_cost_basis,
        notes=ov.notes,
        source=ov.source,
        acquired_at=ov.acquired_at,
        basis_quantity=ov.basis_quantity,
        as_of_date=ov.as_of_date,
        updated_at=ov.updated_at,
    )


def _covered_quantity(
    session: Session, body: CostBasisOverrideIn
) -> tuple[Decimal | None, date | None]:
    """What the override covers: the caller's values, completed from the latest
    snapshot of the position (on or before `as_of_date` when that is given)."""
    if body.basis_quantity is not None and body.as_of_date is not None:
        return body.basis_quantity, body.as_of_date
    query = (
        select(HoldingSnapshot)
        .where(HoldingSnapshot.account_id == body.account_id)
        .where(HoldingSnapshot.security_id == body.security_id)
        .order_by(HoldingSnapshot.snapshot_date.desc())
        .limit(1)
    )
    if body.as_of_date is not None:
        query = query.where(HoldingSnapshot.snapshot_date <= body.as_of_date)
    snapshot = session.scalars(query).one_or_none()
    if snapshot is None:
        return body.basis_quantity, body.as_of_date
    return (
        body.basis_quantity if body.basis_quantity is not None else snapshot.quantity,
        body.as_of_date or snapshot.snapshot_date,
    )


@router.get("/cost-basis", response_model=list[CostBasisOverrideOut])
def list_cost_basis_overrides(
    session: Annotated[Session, Depends(get_session)],
) -> list[CostBasisOverrideOut]:
    rows = session.execute(
        select(CostBasisOverride, Account, Security)
        .join(Account, Account.account_id == CostBasisOverride.account_id)
        .join(Security, Security.security_id == CostBasisOverride.security_id)
        .order_by(Account.name, Security.ticker)
    ).all()
    return [_serialize_cost_basis(ov, a, s) for ov, a, s in rows]


@router.put("/cost-basis", response_model=CostBasisOverrideOut)
def upsert_cost_basis_override(
    body: CostBasisOverrideIn,
    session: Annotated[Session, Depends(get_session)],
) -> CostBasisOverrideOut:
    if body.total_cost_basis < 0:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "total_cost_basis must be non-negative")
    account = session.get(Account, body.account_id)
    security = session.get(Security, body.security_id)
    if account is None or security is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "account or security not found")

    basis_quantity, as_of_date = _covered_quantity(session, body)
    existing = session.get(CostBasisOverride, (body.account_id, body.security_id))
    if existing is None:
        existing = CostBasisOverride(
            account_id=body.account_id,
            security_id=body.security_id,
            total_cost_basis=body.total_cost_basis,
            notes=body.notes,
            source="manual",
            acquired_at=body.acquired_at,
            basis_quantity=basis_quantity,
            as_of_date=as_of_date,
        )
        session.add(existing)
    else:
        # PUT through the API is always a manual edit; promote source to
        # "manual" so a later inference script doesn't quietly overwrite
        # the user's chosen value.
        existing.total_cost_basis = body.total_cost_basis
        existing.notes = body.notes
        existing.source = "manual"
        existing.acquired_at = body.acquired_at
        existing.basis_quantity = basis_quantity
        existing.as_of_date = as_of_date
    session.commit()
    session.refresh(existing)
    return _serialize_cost_basis(existing, account, security)


@router.delete(
    "/cost-basis/{account_id}/{security_id}",
    status_code=status.HTTP_204_NO_CONTENT,
)
def delete_cost_basis_override(
    account_id: int,
    security_id: int,
    session: Annotated[Session, Depends(get_session)],
) -> None:
    record = session.get(CostBasisOverride, (account_id, security_id))
    if record is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND)
    session.delete(record)
    session.commit()


# ---- account tax treatment ----------------------------------------------


def _serialize_tax_choice(choice: AppliedChoice) -> AccountTaxOverrideOut:
    return AccountTaxOverrideOut(
        account_id=choice.account_id,
        tax_treatment=choice.override.tax_treatment,
        carried_over=choice.carried_over,
        survives_relink=choice.survives_relink,
        notes=choice.override.notes,
        updated_at=choice.override.updated_at,
    )


@router.get("/tax-treatment", response_model=list[AccountTaxOverrideOut])
def list_tax_treatment_overrides(
    session: Annotated[Session, Depends(get_session)],
) -> list[AccountTaxOverrideOut]:
    """Choices that apply to a linked account."""
    choices = resolve_tax_choices(session)
    return [_serialize_tax_choice(choices[account_id]) for account_id in sorted(choices)]


@router.put("/tax-treatment", response_model=AccountTaxOverrideOut)
def upsert_tax_treatment_override(
    body: AccountTaxOverrideIn,
    session: Annotated[Session, Depends(get_session)],
) -> AccountTaxOverrideOut:
    account = session.get(Account, body.account_id)
    if account is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "account not found")
    return _serialize_tax_choice(set_tax_choice(session, account, body.tax_treatment, body.notes))


@router.delete("/tax-treatment/{account_id}", status_code=status.HTTP_204_NO_CONTENT)
def delete_tax_treatment_override(
    account_id: int,
    session: Annotated[Session, Depends(get_session)],
) -> None:
    if not clear_tax_choice(session, account_id):
        raise HTTPException(status.HTTP_404_NOT_FOUND)


# ---- ticker --------------------------------------------------------------


@router.get("/ticker", response_model=list[TickerOverrideOut])
def list_ticker_overrides(
    session: Annotated[Session, Depends(get_session)],
) -> list[TickerOverrideOut]:
    rows = session.execute(
        select(TickerOverride, Security)
        .join(Security, Security.security_id == TickerOverride.security_id)
        .order_by(Security.name)
    ).all()
    return [
        TickerOverrideOut(
            security_id=ov.security_id,
            plaid_security_id=s.plaid_security_id,
            security_name=s.name,
            ticker=ov.ticker,
            notes=ov.notes,
            updated_at=ov.updated_at,
        )
        for ov, s in rows
    ]


@router.put("/ticker", response_model=TickerOverrideOut)
def upsert_ticker_override(
    body: TickerOverrideIn,
    session: Annotated[Session, Depends(get_session)],
) -> TickerOverrideOut:
    ticker = body.ticker.strip().upper()
    if not ticker:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "ticker is required")
    security = session.get(Security, body.security_id)
    if security is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "security not found")

    existing = session.get(TickerOverride, body.security_id)
    if existing is None:
        existing = TickerOverride(security_id=body.security_id, ticker=ticker, notes=body.notes)
        session.add(existing)
    else:
        existing.ticker = ticker
        existing.notes = body.notes
    session.commit()
    session.refresh(existing)
    return TickerOverrideOut(
        security_id=existing.security_id,
        plaid_security_id=security.plaid_security_id,
        security_name=security.name,
        ticker=existing.ticker,
        notes=existing.notes,
        updated_at=existing.updated_at,
    )


@router.delete("/ticker/{security_id}", status_code=status.HTTP_204_NO_CONTENT)
def delete_ticker_override(
    security_id: int,
    session: Annotated[Session, Depends(get_session)],
) -> None:
    record = session.get(TickerOverride, security_id)
    if record is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND)
    session.delete(record)
    session.commit()


# ---- transaction classification ------------------------------------------


def _serialize_tx_override(
    ov: TransactionOverride,
    tx: InvestmentTransaction | None,
    account: Account | None,
    security: Security | None,
) -> TransactionOverrideOut:
    return TransactionOverrideOut(
        plaid_investment_transaction_id=ov.plaid_investment_transaction_id,
        classification=ov.classification,
        notes=ov.notes,
        updated_at=ov.updated_at,
        tx_date=tx.date if tx is not None else None,
        tx_type=tx.type if tx is not None else None,
        tx_subtype=tx.subtype if tx is not None else None,
        tx_amount=tx.amount if tx is not None else None,
        account_name=account.name if account is not None else None,
        ticker=security.ticker if security is not None else None,
    )


@router.get("/transactions", response_model=list[TransactionOverrideOut])
def list_transaction_overrides(
    session: Annotated[Session, Depends(get_session)],
) -> list[TransactionOverrideOut]:
    rows = session.execute(
        select(TransactionOverride, InvestmentTransaction, Account, Security)
        .join(
            InvestmentTransaction,
            InvestmentTransaction.plaid_investment_transaction_id
            == TransactionOverride.plaid_investment_transaction_id,
            isouter=True,
        )
        .join(
            Account,
            Account.account_id == InvestmentTransaction.account_id,
            isouter=True,
        )
        .join(
            Security,
            Security.security_id == InvestmentTransaction.security_id,
            isouter=True,
        )
        .order_by(InvestmentTransaction.date.desc())
    ).all()
    return [_serialize_tx_override(ov, tx, a, s) for ov, tx, a, s in rows]


@router.put("/transactions", response_model=TransactionOverrideOut)
def upsert_transaction_override(
    payload: TransactionOverrideIn,
    session: Annotated[Session, Depends(get_session)],
) -> TransactionOverrideOut:
    if payload.classification not in _VALID_TX_CLASSIFICATIONS:
        raise HTTPException(
            status.HTTP_400_BAD_REQUEST,
            detail=(
                f"classification must be one of "
                f"{sorted(_VALID_TX_CLASSIFICATIONS)}; got '{payload.classification}'"
            ),
        )
    tx = session.get(InvestmentTransaction, payload.plaid_investment_transaction_id)
    if tx is None:
        raise HTTPException(
            status.HTTP_404_NOT_FOUND,
            detail=f"No transaction with id={payload.plaid_investment_transaction_id}",
        )
    existing = session.get(TransactionOverride, payload.plaid_investment_transaction_id)
    if existing is None:
        existing = TransactionOverride(
            plaid_investment_transaction_id=payload.plaid_investment_transaction_id,
            classification=payload.classification,
            notes=payload.notes,
        )
        session.add(existing)
    else:
        existing.classification = payload.classification
        existing.notes = payload.notes
    session.commit()
    session.refresh(existing)
    account = session.get(Account, tx.account_id) if tx else None
    security = session.get(Security, tx.security_id) if tx and tx.security_id else None
    return _serialize_tx_override(existing, tx, account, security)


@router.put("/transactions/bulk", response_model=list[TransactionOverrideOut])
def upsert_transaction_overrides_bulk(
    payload: BulkTransactionOverrideIn,
    session: Annotated[Session, Depends(get_session)],
) -> list[TransactionOverrideOut]:
    for item in payload.items:
        if item.classification not in _VALID_TX_CLASSIFICATIONS:
            raise HTTPException(
                status.HTTP_400_BAD_REQUEST,
                detail=(
                    f"classification must be one of "
                    f"{sorted(_VALID_TX_CLASSIFICATIONS)}; got '{item.classification}'"
                ),
            )

    tx_ids = list(dict.fromkeys(item.plaid_investment_transaction_id for item in payload.items))
    txs_by_id = {
        tx.plaid_investment_transaction_id: tx
        for tx in session.scalars(
            select(InvestmentTransaction).where(
                InvestmentTransaction.plaid_investment_transaction_id.in_(tx_ids)
            )
        )
    }
    missing = [tx_id for tx_id in tx_ids if tx_id not in txs_by_id]
    if missing:
        raise HTTPException(
            status.HTTP_404_NOT_FOUND,
            detail=f"No transaction with id={missing[0]}",
        )

    existing_by_id = {
        ov.plaid_investment_transaction_id: ov
        for ov in session.scalars(
            select(TransactionOverride).where(
                TransactionOverride.plaid_investment_transaction_id.in_(tx_ids)
            )
        )
    }
    account_ids = {tx.account_id for tx in txs_by_id.values()}
    security_ids = {tx.security_id for tx in txs_by_id.values() if tx.security_id is not None}
    accounts_by_id = {
        acct.account_id: acct
        for acct in session.scalars(select(Account).where(Account.account_id.in_(account_ids)))
    }
    securities_by_id = (
        {
            sec.security_id: sec
            for sec in session.scalars(
                select(Security).where(Security.security_id.in_(security_ids))
            )
        }
        if security_ids
        else {}
    )

    ordered_overrides: list[TransactionOverride] = []
    for item in payload.items:
        tx_id = item.plaid_investment_transaction_id
        existing = existing_by_id.get(tx_id)
        if existing is None:
            existing = TransactionOverride(
                plaid_investment_transaction_id=tx_id,
                classification=item.classification,
                notes=item.notes,
            )
            session.add(existing)
            existing_by_id[tx_id] = existing
        else:
            existing.classification = item.classification
            existing.notes = item.notes
        ordered_overrides.append(existing)

    session.commit()
    for ov in existing_by_id.values():
        session.refresh(ov)

    out: list[TransactionOverrideOut] = []
    for ov in ordered_overrides:
        tx = txs_by_id[ov.plaid_investment_transaction_id]
        sec = securities_by_id.get(tx.security_id) if tx.security_id is not None else None
        out.append(_serialize_tx_override(ov, tx, accounts_by_id.get(tx.account_id), sec))
    return out


@router.delete(
    "/transactions/{plaid_investment_transaction_id:path}",
    status_code=status.HTTP_204_NO_CONTENT,
)
def delete_transaction_override(
    plaid_investment_transaction_id: str,
    session: Annotated[Session, Depends(get_session)],
) -> None:
    record = session.get(TransactionOverride, plaid_investment_transaction_id)
    if record is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND)
    session.delete(record)
    session.commit()


# ---- security classification (sector / region) ---------------------------


def _clean(value: str | None) -> str | None:
    """Trim a label; treat blank as 'unset' so the bucket falls back cleanly."""
    if value is None:
        return None
    trimmed = value.strip()
    return trimmed or None


def _serialize_classification(
    classification: SecurityClassification, security: Security
) -> SecurityClassificationOut:
    return SecurityClassificationOut(
        security_id=classification.security_id,
        ticker=security.ticker,
        security_name=security.name,
        sector=classification.sector,
        region=classification.region,
        source=classification.source,
        notes=classification.notes,
        updated_at=classification.updated_at,
    )


@router.get("/security-classification", response_model=list[SecurityClassificationOut])
def list_security_classifications(
    session: Annotated[Session, Depends(get_session)],
) -> list[SecurityClassificationOut]:
    rows = session.execute(
        select(SecurityClassification, Security)
        .join(Security, Security.security_id == SecurityClassification.security_id)
        .order_by(Security.ticker)
    ).all()
    return [_serialize_classification(c, s) for c, s in rows]


@router.put("/security-classification", response_model=SecurityClassificationOut)
def upsert_security_classification(
    body: SecurityClassificationIn,
    session: Annotated[Session, Depends(get_session)],
) -> SecurityClassificationOut:
    security = session.get(Security, body.security_id)
    if security is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "security not found")
    sector = _clean(body.sector)
    region = _clean(body.region)
    existing = session.get(SecurityClassification, body.security_id)
    if existing is None:
        existing = SecurityClassification(
            security_id=body.security_id,
            sector=sector,
            region=region,
            source="manual",
            notes=_clean(body.notes),
        )
        session.add(existing)
    else:
        # A PUT is always a human edit; promote to 'manual' so the yfinance
        # enrichment job won't overwrite the user's chosen value.
        existing.sector = sector
        existing.region = region
        existing.source = "manual"
        existing.notes = _clean(body.notes)
    session.commit()
    session.refresh(existing)
    return _serialize_classification(existing, security)


@router.delete(
    "/security-classification/{security_id}",
    status_code=status.HTTP_204_NO_CONTENT,
)
def delete_security_classification(
    security_id: int,
    session: Annotated[Session, Depends(get_session)],
) -> None:
    record = session.get(SecurityClassification, security_id)
    if record is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND)
    session.delete(record)
    session.commit()

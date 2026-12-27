"""SnapTrade auth + sync HTTP routes (thin adapter over `services/snaptrade_sync.py`)."""

from __future__ import annotations

from collections.abc import Mapping
from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException, Query, status
from pydantic import BaseModel
from sqlalchemy.orm import Session

from portfolio_tracker import snaptrade_client
from portfolio_tracker.db import get_session
from portfolio_tracker.models import Item
from portfolio_tracker.services.provider_transaction_corrections import (
    ProviderTransactionCorrectionApproval,
)
from portfolio_tracker.services.provider_transaction_provenance import (
    ProviderTransactionConflictError,
)
from portfolio_tracker.services.snaptrade_sync import (
    SnapTradeProfile,
    SnapTradeProfileNotRegisteredError,
    SnapTradeRemoteUserConflictError,
    SyncResultOut,
    _transaction_history_gaps,  # pyright: ignore[reportPrivateUsage]
    ensure_user_registered,
    load_credentials,
    sync_profile,
)
from portfolio_tracker.services.snaptrade_sync import (
    _upsert_item as _service_upsert_item,  # pyright: ignore[reportPrivateUsage]
)
from portfolio_tracker.snaptrade_client import (
    SnapTradeBrokerageAuthorization,
    SnapTradeNotConfiguredError,
    SnapTradeUserCredentials,
)

__all__ = [
    "ConnectionPortalUrlOut",
    "SnapTradeProfile",
    "SyncResultOut",
    "_load_credentials",
    "_transaction_history_gaps",
    "_upsert_item",
    "connection_portal_url",
    "router",
    "status_endpoint",
    "sync",
    "sync_with_transaction_correction_approvals",
]

router = APIRouter(prefix="/api/snaptrade", tags=["snaptrade"])


class ConnectionPortalUrlOut(BaseModel):
    url: str


def _load_credentials(
    session: Session, profile: SnapTradeProfile
) -> SnapTradeUserCredentials | None:
    return load_credentials(session, profile)


def _upsert_item(
    session: Session,
    _profile: SnapTradeProfile,
    creds: SnapTradeUserCredentials,
    auth: SnapTradeBrokerageAuthorization,
) -> Item:
    return _service_upsert_item(session, creds, auth)


def _ensure_user_registered(
    session: Session, profile: SnapTradeProfile
) -> SnapTradeUserCredentials:
    try:
        return ensure_user_registered(session, profile)
    except SnapTradeNotConfiguredError as exc:
        raise HTTPException(status.HTTP_503_SERVICE_UNAVAILABLE, str(exc)) from exc
    except SnapTradeRemoteUserConflictError as exc:
        raise HTTPException(status.HTTP_409_CONFLICT, str(exc)) from exc


@router.get("/status")
def status_endpoint() -> dict[str, bool]:
    return {"configured": snaptrade_client.is_configured()}


@router.post("/connection-portal-url", response_model=ConnectionPortalUrlOut)
def connection_portal_url(
    session: Annotated[Session, Depends(get_session)],
    profile: Annotated[SnapTradeProfile, Query()] = SnapTradeProfile.PRIMARY,
) -> ConnectionPortalUrlOut:
    creds = _ensure_user_registered(session, profile)
    try:
        url = snaptrade_client.login_url(creds)
    except SnapTradeNotConfiguredError as exc:
        raise HTTPException(status.HTTP_503_SERVICE_UNAVAILABLE, str(exc)) from exc
    return ConnectionPortalUrlOut(url=url)


@router.post("/sync", response_model=SyncResultOut)
def sync(
    session: Annotated[Session, Depends(get_session)],
    profile: Annotated[SnapTradeProfile, Query()] = SnapTradeProfile.PRIMARY,
    lookback_days: Annotated[
        int,
        Query(
            ge=1,
            le=3650,
            description=(
                "How far back to pull transaction activity. Default 730 (24 months) "
                "matches Plaid's retention so daily syncs don't redo work. The migration "
                "script bumps this to 3650 (10 years) for a one-shot deep pull."
            ),
        ),
    ] = 730,
) -> SyncResultOut:
    try:
        return sync_with_transaction_correction_approvals(session, profile, lookback_days)
    except SnapTradeProfileNotRegisteredError as exc:
        raise HTTPException(status.HTTP_404_NOT_FOUND, str(exc)) from None
    except ProviderTransactionConflictError as exc:
        session.rollback()
        plan = exc.correction_plan
        raise HTTPException(
            status.HTTP_409_CONFLICT,
            detail={
                "code": "PROVIDER_TRANSACTION_CONFLICT",
                "message": (
                    "Transaction evidence changed. The stored transaction was kept and its "
                    "account was not attested; the rest of the sync was saved."
                    if plan is not None
                    else "Transaction evidence changed. The sync was rolled back."
                ),
                "account_id": plan.account_id if plan is not None else None,
                "conflicting_transaction_count": len(plan.corrections)
                if plan is not None
                else None,
                "changed_fields": sorted(
                    {
                        change.field
                        for correction in plan.corrections
                        for change in correction.changed_fields
                    }
                )
                if plan is not None
                else [],
                "recovery": "Inspect the private correction preview before approving historical changes.",
            },
        ) from None


def sync_with_transaction_correction_approvals(
    session: Session,
    profile: SnapTradeProfile = SnapTradeProfile.PRIMARY,
    lookback_days: int = 730,
    *,
    transaction_correction_approvals: Mapping[str, ProviderTransactionCorrectionApproval]
    | None = None,
) -> SyncResultOut:
    """Run the sync with optional exact plan-digest correction approvals."""
    try:
        return sync_profile(
            session,
            profile,
            lookback_days,
            transaction_correction_approvals=transaction_correction_approvals,
            refresh_daily_values=True,
            credentials_loader=_load_credentials,
        )
    except SnapTradeProfileNotRegisteredError as exc:
        raise HTTPException(status.HTTP_404_NOT_FOUND, str(exc)) from None

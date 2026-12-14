"""Additive `/api/v1` positions endpoint.

A first-class, server-derived view of consolidated positions: each carries a
server-computed ``percent_of_portfolio`` and per-account lots tagged with a
five-way ``tax_treatment``. The companion `earnings-summary` client used to derive
both locally by joining ``/api/portfolio/holdings`` with ``/api/plaid/items``;
this endpoint moves that onto the server so the tracker owns the contract.

Single-user, localhost tool: ETag/conditional-GET and pagination are
intentionally omitted (see `docs/api/positions-v1.md`). The route is thin — it
reuses the consolidation in `routes/portfolio.py` and the pure assembler in
`services/positions_v1.py`.
"""

from __future__ import annotations

from typing import Annotated

from fastapi import APIRouter, Depends
from sqlalchemy.orm import Session

from portfolio_tracker.db import get_session
from portfolio_tracker.services.positions_v1 import PositionsV1Result
from portfolio_tracker.services.v1_snapshot import build_positions

router = APIRouter(prefix="/api/v1/portfolio", tags=["positions-v1"])


@router.get("/positions", response_model=PositionsV1Result)
def positions(
    session: Annotated[Session, Depends(get_session)],
) -> PositionsV1Result:
    """Consolidated positions with server-computed weights + per-lot tax bucket.

    Each position is rolled up across every account holding the security (same
    consolidation the Holdings view uses), with ``percent_of_portfolio`` and a
    five-way ``tax_treatment`` per account lot computed server-side. Returns an
    empty-but-valid payload when there are no active holdings.
    """
    return build_positions(session)

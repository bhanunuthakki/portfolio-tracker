"""Stored Plaid rows that a later complete delivery no longer contains.

Plaid can withdraw a row it delivered earlier. Ingest is insert-only, so the
stored row stays and can misstate history. The daily refresh asks for each
Item's whole retention range, compares record IDs, and records the result in
`operation_runs`. Nothing here writes or deletes a transaction.
"""

from __future__ import annotations

import json
from datetime import timedelta
from typing import cast

from sqlalchemy import select
from sqlalchemy.orm import Session

from portfolio_tracker.models import Account, InvestmentTransaction, OperationRun
from portfolio_tracker.plaid_client import InvestmentsTransactionsResponse
from portfolio_tracker.provider_delivery import ProviderPayloadError
from portfolio_tracker.services.evidence import canonical_sha256
from portfolio_tracker.services.provider_transaction_corrections import record_operation_run

WITHDRAWN_OPERATION = "plaid_withdrawn_transactions"
# Rows at the old edge of the range can expire from retention, which is not a withdrawal.
RETENTION_EXPIRY_MARGIN_DAYS = 5

WithdrawnIds = dict[int, list[str]]


def withdrawn_record_ids(
    session: Session, item_id: int, response: InvestmentsTransactionsResponse
) -> WithdrawnIds:
    """Map each delivered account to its stored broker rows the delivery left out."""
    delivery = response.delivery
    if delivery is None or not delivery.is_complete:
        raise ProviderPayloadError("Plaid withdrawal check needs a complete delivery receipt")
    account_ids = list(
        session.scalars(
            select(Account.account_id).where(
                Account.item_id == item_id,
                Account.plaid_account_id.in_([a.plaid_account_id for a in response.accounts]),
            )
        )
    )
    delivered = {tx.plaid_investment_transaction_id for tx in response.transactions}
    withdrawn: WithdrawnIds = {}
    for account_id, record_id in session.execute(
        select(
            InvestmentTransaction.account_id, InvestmentTransaction.plaid_investment_transaction_id
        )
        .where(
            InvestmentTransaction.account_id.in_(account_ids),
            InvestmentTransaction.origin == "broker",
            InvestmentTransaction.date
            >= delivery.requested_start_date + timedelta(days=RETENTION_EXPIRY_MARGIN_DAYS),
            InvestmentTransaction.date <= delivery.requested_end_date,
        )
        .order_by(InvestmentTransaction.plaid_investment_transaction_id)
    ):
        if record_id not in delivered:
            withdrawn.setdefault(account_id, []).append(record_id)
    return withdrawn


def latest_withdrawn_record_ids(session: Session) -> dict[int, WithdrawnIds]:
    """The latest recorded set for each Item."""
    latest: dict[int, WithdrawnIds] = {}
    for receipt_json in session.scalars(
        select(OperationRun.receipt_json)
        .where(OperationRun.operation == WITHDRAWN_OPERATION)
        .order_by(OperationRun.requested_at.desc())
    ):
        receipt = cast("dict[str, object]", json.loads(receipt_json or "{}"))
        item_id = cast("int", receipt["item_id"])
        accounts = cast("dict[str, list[str]]", receipt["withdrawn"])
        latest.setdefault(item_id, {int(a): ids for a, ids in accounts.items()})
    return latest


def record_withdrawn_record_ids(session: Session, item_id: int, withdrawn: WithdrawnIds) -> bool:
    """Record the Item's set when it differs from its latest record. True when recorded."""
    current = {account_id: ids for account_id, ids in sorted(withdrawn.items()) if ids}
    if latest_withdrawn_record_ids(session).get(item_id, {}) == current:
        return False
    receipt: dict[str, object] = {
        "item_id": item_id,
        "withdrawn": {str(account_id): ids for account_id, ids in current.items()},
    }
    record_operation_run(session, WITHDRAWN_OPERATION, canonical_sha256(receipt), receipt)
    return True

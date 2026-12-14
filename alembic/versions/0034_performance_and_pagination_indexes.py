"""Add composite indexes for account joins, cursor pagination, benchmarks, and source events.

Revision ID: 0034
Revises: 0033
"""

from __future__ import annotations

from collections.abc import Sequence

from alembic import op

revision: str = "0034"
down_revision: str | None = "0033"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_index("ix_accounts_item_id", "accounts", ["item_id"])
    op.create_index(
        "ix_inv_tx_security_date",
        "investment_transactions",
        ["security_id", "date"],
    )
    op.create_index(
        "ix_inv_tx_date_id",
        "investment_transactions",
        ["date", "plaid_investment_transaction_id"],
    )
    op.create_index("ix_benchmarks_date_symbol", "benchmarks", ["date", "symbol"])
    op.create_index(
        "ix_cashflow_source_events_record_id",
        "cashflow_source_events",
        ["source_record_id"],
    )


def downgrade() -> None:
    op.drop_index("ix_cashflow_source_events_record_id", table_name="cashflow_source_events")
    op.drop_index("ix_benchmarks_date_symbol", table_name="benchmarks")
    op.drop_index("ix_inv_tx_date_id", table_name="investment_transactions")
    op.drop_index("ix_inv_tx_security_date", table_name="investment_transactions")
    op.drop_index("ix_accounts_item_id", table_name="accounts")

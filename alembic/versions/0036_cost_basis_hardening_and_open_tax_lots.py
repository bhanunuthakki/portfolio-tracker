"""Record what a cost-basis override covers, and store imported open tax lots.

Revision ID: 0036
Revises: 0035
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0036"
down_revision: str | None = "0035"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    # Plain ADD COLUMN: a batch rebuild would rewrite the existing table.
    op.add_column(
        "cost_basis_overrides", sa.Column("basis_quantity", sa.Numeric(18, 10), nullable=True)
    )
    op.add_column("cost_basis_overrides", sa.Column("as_of_date", sa.Date(), nullable=True))
    op.create_table(
        "open_tax_lots",
        sa.Column("lot_id", sa.Integer(), primary_key=True, autoincrement=True),
        sa.Column(
            "account_id",
            sa.Integer(),
            sa.ForeignKey("accounts.account_id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column(
            "security_id",
            sa.Integer(),
            sa.ForeignKey("securities.security_id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("quantity", sa.Numeric(18, 10), nullable=False),
        sa.Column("acquisition_date", sa.Date(), nullable=True),
        sa.Column("cost_basis", sa.Numeric(18, 6), nullable=True),
        sa.Column("adjusted_cost_basis", sa.Numeric(18, 6), nullable=False),
        sa.Column("covered", sa.Boolean(), nullable=True),
        sa.Column("wash_sale_disallowed", sa.Numeric(18, 6), nullable=True),
        sa.Column("term", sa.String(16), nullable=True),
        sa.Column("source", sa.String(32), server_default="broker_csv", nullable=False),
        sa.Column("broker_format", sa.String(32), nullable=True),
        sa.Column("as_of_date", sa.Date(), nullable=False),
        sa.Column("import_batch_id", sa.String(64), nullable=False),
        sa.Column("notes", sa.Text(), nullable=True),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.func.now(),
            nullable=False,
        ),
        sa.Column(
            "updated_at",
            sa.DateTime(timezone=True),
            server_default=sa.func.now(),
            nullable=False,
        ),
    )
    op.create_index("ix_open_tax_lots_account_id", "open_tax_lots", ["account_id"])
    op.create_index("ix_open_tax_lots_security_id", "open_tax_lots", ["security_id"])
    op.create_index("ix_open_tax_lots_import_batch_id", "open_tax_lots", ["import_batch_id"])
    op.create_index(
        "ix_open_tax_lots_account_security", "open_tax_lots", ["account_id", "security_id"]
    )


def downgrade() -> None:
    op.drop_table("open_tax_lots")
    op.drop_column("cost_basis_overrides", "as_of_date")
    op.drop_column("cost_basis_overrides", "basis_quantity")

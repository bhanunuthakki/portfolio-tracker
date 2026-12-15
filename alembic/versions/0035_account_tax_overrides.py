"""Add the owner's tax type for an account.

Revision ID: 0035
Revises: 0034
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0035"
down_revision: str | None = "0034"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table(
        "account_tax_overrides",
        sa.Column("override_id", sa.Integer(), primary_key=True),
        sa.Column(
            "account_id",
            sa.Integer(),
            sa.ForeignKey("accounts.account_id", ondelete="SET NULL"),
            nullable=True,
            unique=True,
        ),
        sa.Column("institution_name", sa.String(), nullable=True),
        sa.Column("account_mask", sa.String(), nullable=True),
        sa.Column("tax_treatment", sa.String(16), nullable=False),
        sa.Column("notes", sa.String(), nullable=True),
        sa.Column(
            "updated_at",
            sa.DateTime(timezone=True),
            server_default=sa.func.now(),
            nullable=False,
        ),
        sa.CheckConstraint(
            "tax_treatment IN ('taxable', 'pretax', 'roth', 'hsa')",
            name="ck_account_tax_overrides_tax_treatment",
        ),
    )


def downgrade() -> None:
    op.drop_table("account_tax_overrides")

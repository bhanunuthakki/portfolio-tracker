"""Add canonical identity, immutable captures, interval memberships, published ledger, and refresh runs.

Revision ID: 0037
Revises: 0036
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0037"
down_revision: str | None = "0036"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    # Plain nullable column additions on existing tables keep this revision 100% additive.
    op.add_column("accounts", sa.Column("canonical_account_ref_id", sa.Integer(), nullable=True))
    op.create_index(
        "ix_accounts_canonical_account_ref_id", "accounts", ["canonical_account_ref_id"]
    )
    op.add_column("securities", sa.Column("instrument_id", sa.Integer(), nullable=True))
    op.create_index("ix_securities_instrument_id", "securities", ["instrument_id"])

    op.create_table(
        "canonical_accounts",
        sa.Column("canonical_account_id", sa.Integer(), primary_key=True, autoincrement=True),
        sa.Column("display_name", sa.String(256), nullable=False),
        sa.Column("institution_name", sa.String(128), nullable=True),
        sa.Column("account_mask", sa.String(32), nullable=True),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.func.now(),
            nullable=False,
        ),
        sqlite_autoincrement=True,
    )

    op.create_table(
        "account_provider_links",
        sa.Column("link_id", sa.Integer(), primary_key=True, autoincrement=True),
        sa.Column(
            "canonical_account_id",
            sa.Integer(),
            sa.ForeignKey("canonical_accounts.canonical_account_id", ondelete="RESTRICT"),
            nullable=False,
        ),
        sa.Column(
            "account_id",
            sa.Integer(),
            sa.ForeignKey("accounts.account_id", ondelete="SET NULL"),
            nullable=True,
        ),
        sa.Column("provider", sa.String(16), nullable=False),
        sa.Column("provider_account_id", sa.String(256), nullable=False),
        sa.Column("is_primary", sa.Boolean(), server_default="1", nullable=False),
        sa.Column(
            "valid_from",
            sa.DateTime(timezone=True),
            server_default=sa.func.now(),
            nullable=False,
        ),
        sa.Column("valid_to", sa.DateTime(timezone=True), nullable=True),
        sa.Column("closed_reason", sa.String(64), nullable=True),
        sa.UniqueConstraint("provider", "provider_account_id", name="uq_account_provider_links_ext"),
    )
    op.create_index(
        "ix_account_provider_links_canonical",
        "account_provider_links",
        ["canonical_account_id"],
    )
    op.create_index("ix_account_provider_links_account", "account_provider_links", ["account_id"])

    op.create_table(
        "instruments",
        sa.Column("instrument_id", sa.Integer(), primary_key=True, autoincrement=True),
        sa.Column("canonical_key", sa.String(128), nullable=False),
        sa.Column("cusip", sa.String(16), nullable=True),
        sa.Column("isin", sa.String(16), nullable=True),
        sa.Column("occ_symbol", sa.String(32), nullable=True),
        sa.Column("primary_ticker", sa.String(32), nullable=True),
        sa.Column("name", sa.String(256), nullable=True),
        sa.Column("asset_class", sa.String(32), nullable=True),
        sa.Column("is_cash_equivalent", sa.Boolean(), server_default="0", nullable=False),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.func.now(),
            nullable=False,
        ),
        sa.UniqueConstraint("canonical_key", name="uq_instruments_canonical_key"),
        sqlite_autoincrement=True,
    )
    op.create_index("ix_instruments_cusip", "instruments", ["cusip"])
    op.create_index("ix_instruments_isin", "instruments", ["isin"])
    op.create_index("ix_instruments_occ_symbol", "instruments", ["occ_symbol"])
    op.create_index("ix_instruments_primary_ticker", "instruments", ["primary_ticker"])

    op.create_table(
        "raw_capture_batches",
        sa.Column("capture_id", sa.Integer(), primary_key=True, autoincrement=True),
        sa.Column("run_id", sa.String(64), nullable=True),
        sa.Column("provider", sa.String(16), nullable=False),
        sa.Column("endpoint", sa.String(32), nullable=False),
        sa.Column(
            "account_id",
            sa.Integer(),
            sa.ForeignKey("accounts.account_id", ondelete="SET NULL"),
            nullable=True,
        ),
        sa.Column("provider_account_id", sa.String(256), nullable=False),
        sa.Column("window_start", sa.Date(), nullable=True),
        sa.Column("window_end", sa.Date(), nullable=True),
        sa.Column("captured_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("market_day", sa.Date(), nullable=False),
        sa.Column("market_day_basis", sa.String(32), nullable=False),
        sa.Column("in_us_session", sa.Boolean(), server_default="0", nullable=False),
        sa.Column("is_complete", sa.Boolean(), server_default="1", nullable=False),
        sa.Column("reported_total", sa.Integer(), nullable=True),
        sa.Column("fetched_count", sa.Integer(), nullable=False),
        sa.Column("cash_micros", sa.BigInteger(), nullable=True),
        sa.Column("cash_semantics", sa.String(32), server_default="unknown", nullable=False),
        sa.Column("total_value_micros", sa.BigInteger(), nullable=True),
        sa.Column("payload_sha256", sa.String(64), nullable=False),
        sa.Column("sanitized_payload_json", sa.Text(), nullable=True),
        sa.CheckConstraint(
            "endpoint IN ('holdings', 'transactions')",
            name="ck_raw_capture_batches_endpoint",
        ),
        sa.CheckConstraint(
            "cash_semantics IN ('settled', 'buying_power', 'unknown')",
            name="ck_raw_capture_batches_cash_semantics",
        ),
        sa.CheckConstraint(
            "length(payload_sha256) = 64",
            name="ck_raw_capture_batches_sha256_len",
        ),
    )
    op.create_index("ix_raw_capture_batches_run_id", "raw_capture_batches", ["run_id"])
    op.create_index(
        "ix_raw_capture_batches_account_day", "raw_capture_batches", ["account_id", "market_day"]
    )
    op.create_index(
        "ix_raw_capture_batches_provider_ext",
        "raw_capture_batches",
        ["provider", "provider_account_id", "endpoint"],
    )

    op.create_table(
        "holding_capture_rows",
        sa.Column(
            "capture_id",
            sa.Integer(),
            sa.ForeignKey("raw_capture_batches.capture_id", ondelete="RESTRICT"),
            primary_key=True,
        ),
        sa.Column(
            "security_id",
            sa.Integer(),
            sa.ForeignKey("securities.security_id", ondelete="RESTRICT"),
            primary_key=True,
        ),
        sa.Column("quantity", sa.String(64), nullable=False),
        sa.Column("quantity_unit", sa.String(32), server_default="unknown", nullable=False),
        sa.Column("price_micros", sa.BigInteger(), nullable=True),
        sa.Column("value_micros", sa.BigInteger(), nullable=True),
        sa.Column("cost_basis_micros", sa.BigInteger(), nullable=True),
        sa.Column("currency", sa.String(3), server_default="USD", nullable=False),
    )
    op.create_index("ix_holding_capture_rows_security", "holding_capture_rows", ["security_id"])

    op.create_table(
        "provider_record_versions",
        sa.Column("version_id", sa.Integer(), primary_key=True, autoincrement=True),
        sa.Column("provider", sa.String(16), nullable=False),
        sa.Column("provider_account_id", sa.String(256), nullable=False),
        sa.Column("record_kind", sa.String(32), nullable=False),
        sa.Column("record_id", sa.String(256), nullable=False),
        sa.Column("version_seq", sa.Integer(), nullable=False),
        sa.Column("payload_sha256", sa.String(64), nullable=False),
        sa.Column("sanitized_payload_json", sa.Text(), nullable=False),
        sa.Column(
            "first_capture_id",
            sa.Integer(),
            sa.ForeignKey("raw_capture_batches.capture_id", ondelete="RESTRICT"),
            nullable=False,
        ),
        sa.Column(
            "last_capture_id",
            sa.Integer(),
            sa.ForeignKey("raw_capture_batches.capture_id", ondelete="RESTRICT"),
            nullable=False,
        ),
        sa.Column(
            "closed_capture_id",
            sa.Integer(),
            sa.ForeignKey("raw_capture_batches.capture_id", ondelete="RESTRICT"),
            nullable=True,
        ),
        sa.Column("closed_reason", sa.String(32), nullable=True),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.func.now(),
            nullable=False,
        ),
        sa.UniqueConstraint(
            "provider",
            "provider_account_id",
            "record_kind",
            "record_id",
            "version_seq",
            name="uq_provider_record_versions_seq",
        ),
        sa.CheckConstraint(
            "closed_reason IS NULL OR closed_reason IN ('restated', 'withdrawn')",
            name="ck_provider_record_versions_closed_reason",
        ),
        sa.CheckConstraint(
            "length(payload_sha256) = 64",
            name="ck_provider_record_versions_sha256_len",
        ),
    )
    op.create_index(
        "ix_provider_record_versions_open",
        "provider_record_versions",
        ["provider", "provider_account_id", "record_kind", "closed_capture_id"],
    )

    op.create_table(
        "source_event_membership_intervals",
        sa.Column(
            "account_id",
            sa.Integer(),
            sa.ForeignKey("accounts.account_id", ondelete="RESTRICT"),
            primary_key=True,
        ),
        sa.Column("source_provider", sa.String(32), primary_key=True),
        sa.Column(
            "source_event_id",
            sa.String(64),
            sa.ForeignKey("cashflow_source_events.source_event_id", ondelete="RESTRICT"),
            primary_key=True,
        ),
        sa.Column("first_delivery_seq", sa.Integer(), primary_key=True),
        sa.Column("last_delivery_seq", sa.Integer(), nullable=True),
        sa.Column("is_open", sa.Boolean(), server_default="1", nullable=False),
        sa.Column(
            "updated_at",
            sa.DateTime(timezone=True),
            server_default=sa.func.now(),
            nullable=False,
        ),
    )
    op.create_index(
        "ix_source_event_intervals_account",
        "source_event_membership_intervals",
        ["account_id", "source_provider"],
    )
    op.create_index(
        "ix_source_event_intervals_event",
        "source_event_membership_intervals",
        ["source_event_id"],
    )

    op.create_table(
        "ledger_publications",
        sa.Column("singleton_id", sa.Integer(), primary_key=True),
        sa.Column("publication_revision", sa.String(64), nullable=False),
        sa.Column("input_fingerprint_sha256", sa.String(64), nullable=False),
        sa.Column("methodology_version", sa.String(32), nullable=False),
        sa.Column("code_fingerprint", sa.String(64), nullable=False),
        sa.Column("first_market_day", sa.Date(), nullable=True),
        sa.Column("last_market_day", sa.Date(), nullable=True),
        sa.Column("account_ids_json", sa.Text(), nullable=False),
        sa.Column("metadata_json", sa.Text(), nullable=False),
        sa.Column("integrity_receipt_sha256", sa.String(64), nullable=True),
        sa.Column("published_at", sa.DateTime(timezone=True), nullable=False),
        sa.CheckConstraint("singleton_id = 1", name="ck_ledger_publications_singleton"),
        sa.CheckConstraint(
            "length(input_fingerprint_sha256) = 64",
            name="ck_ledger_publications_fingerprint_len",
        ),
    )

    op.create_table(
        "ledger_account_days",
        sa.Column("account_id", sa.Integer(), primary_key=True),
        sa.Column("market_day", sa.Date(), primary_key=True),
        sa.Column("method", sa.String(16), nullable=False),
        sa.Column("value_micros", sa.BigInteger(), nullable=False),
        sa.Column("cash_micros", sa.BigInteger(), nullable=False),
        sa.Column("error_micros", sa.BigInteger(), nullable=False),
        sa.Column("unbounded", sa.Boolean(), server_default="0", nullable=False),
        sa.Column("observation_key", sa.String(64), nullable=True),
        sa.Column("positions_json", sa.Text(), nullable=False),
        sa.Column("position_values_json", sa.Text(), nullable=False),
        sa.Column("faults_json", sa.Text(), nullable=False),
        sa.Column("totals_exact_json", sa.Text(), nullable=True),
    )
    op.create_index("ix_ledger_account_days_day", "ledger_account_days", ["market_day"])

    op.create_table(
        "published_external_flows",
        sa.Column("flow_ord", sa.Integer(), primary_key=True, autoincrement=True),
        sa.Column("publication_revision", sa.String(64), nullable=False),
        sa.Column("effective_date", sa.Date(), nullable=False),
        sa.Column("flow_id", sa.String(128), nullable=False),
        sa.Column("account_id", sa.Integer(), nullable=True),
        sa.Column("classification", sa.String(32), nullable=False),
        sa.Column("signed_amount_micros", sa.BigInteger(), nullable=False),
        sa.Column("entry_json", sa.Text(), nullable=False),
    )
    op.create_index(
        "ix_published_external_flows_rev", "published_external_flows", ["publication_revision"]
    )
    op.create_index(
        "ix_published_external_flows_date", "published_external_flows", ["effective_date"]
    )
    op.create_index(
        "ix_published_external_flows_account", "published_external_flows", ["account_id"]
    )

    op.create_table(
        "refresh_runs",
        sa.Column("run_id", sa.String(36), primary_key=True),
        sa.Column("trigger_source", sa.String(32), nullable=False),
        sa.Column("status", sa.String(16), nullable=False),
        sa.Column("published_revision", sa.String(64), nullable=True),
        sa.Column("started_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("finished_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("error_code", sa.String(64), nullable=True),
        sa.Column("summary_json", sa.Text(), nullable=True),
        sa.CheckConstraint(
            "status IN ('running', 'succeeded', 'partial', 'failed')",
            name="ck_refresh_runs_status",
        ),
    )
    op.create_index("ix_refresh_runs_started_at", "refresh_runs", ["started_at"])

    op.create_table(
        "refresh_run_steps",
        sa.Column("step_id", sa.Integer(), primary_key=True, autoincrement=True),
        sa.Column(
            "run_id",
            sa.String(36),
            sa.ForeignKey("refresh_runs.run_id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("step_name", sa.String(64), nullable=False),
        sa.Column("status", sa.String(16), nullable=False),
        sa.Column("rows_written", sa.Integer(), nullable=False),
        sa.Column("reason_code", sa.String(64), nullable=True),
        sa.Column("detail_json", sa.Text(), nullable=True),
        sa.Column("started_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("finished_at", sa.DateTime(timezone=True), nullable=True),
        sa.CheckConstraint(
            "status IN ('ok', 'partial', 'failed', 'skipped')",
            name="ck_refresh_run_steps_status",
        ),
    )
    op.create_index("ix_refresh_run_steps_run_id", "refresh_run_steps", ["run_id"])


def downgrade() -> None:
    op.drop_table("refresh_run_steps")
    op.drop_table("refresh_runs")
    op.drop_table("published_external_flows")
    op.drop_table("ledger_account_days")
    op.drop_table("ledger_publications")
    op.drop_table("source_event_membership_intervals")
    op.drop_table("provider_record_versions")
    op.drop_table("holding_capture_rows")
    op.drop_table("raw_capture_batches")
    op.drop_table("instruments")
    op.drop_table("account_provider_links")
    op.drop_table("canonical_accounts")
    op.drop_index("ix_securities_instrument_id", table_name="securities")
    op.drop_column("securities", "instrument_id")
    op.drop_index("ix_accounts_canonical_account_ref_id", table_name="accounts")
    op.drop_column("accounts", "canonical_account_ref_id")

"""Frozen baseline: the schema and seed rows of the retired 0001-0032 chain.

Revision ID: 0032
Revises:

This revision replaces revisions 0001 through 0032. It recreates, statement for
statement, the schema that the old chain produced at 0032, including the tables
and mismatches that the models no longer declare (see KNOWN_DRIFT in
tests/test_schema_drift.py), then inserts the old chain's seed rows.

It is frozen on purpose: it must not import application code or the models, so
it cannot change when the models change. A database that the old chain upgraded
to 0032 or later already has this schema; Alembic does not run this revision for
it. A database at a revision before 0032 cannot upgrade with this chain.

Wall-clock seed values stay wall-clock: policy_weights.updated_at,
human_capital_overlap.updated_at, and policy_state.updated_at take their
CURRENT_TIMESTAMP column default, and policy_state.as_of is CURRENT_TIMESTAMP,
as in the old revisions 0006, 0015, and 0023.
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0032"
down_revision: str | None = None
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

# Exact sqlite_master SQL of the old chain at 0032, in sqlite_master order.
# Unnamed automatic indexes (sqlite_autoindex_*) follow from these statements.
_SCHEMA: tuple[str, ...] = (
    (
        "CREATE TABLE accounts (\n"
        "\taccount_id INTEGER NOT NULL, \n"
        "\titem_id INTEGER NOT NULL, \n"
        "\tplaid_account_id VARCHAR NOT NULL, \n"
        "\tname VARCHAR NOT NULL, \n"
        "\tofficial_name VARCHAR, \n"
        "\ttype VARCHAR NOT NULL, \n"
        "\tsubtype VARCHAR, \n"
        "\tmask VARCHAR, \n"
        "\tcurrency VARCHAR(3) DEFAULT 'USD' NOT NULL, \n"
        "\tPRIMARY KEY (account_id), \n"
        "\tUNIQUE (plaid_account_id), \n"
        "\tFOREIGN KEY(item_id) REFERENCES items (item_id) ON DELETE CASCADE\n"
        ")"
    ),
    (
        "CREATE TABLE securities (\n"
        "\tsecurity_id INTEGER NOT NULL, \n"
        "\tplaid_security_id VARCHAR NOT NULL, \n"
        "\tticker VARCHAR, \n"
        "\tcusip VARCHAR, \n"
        "\tisin VARCHAR, \n"
        "\tname VARCHAR, \n"
        "\ttype VARCHAR, \n"
        "\tcurrency VARCHAR(3) DEFAULT 'USD' NOT NULL, \n"
        "\tis_cash_equivalent BOOLEAN DEFAULT 0 NOT NULL, option_contract_json TEXT, \n"
        "\tPRIMARY KEY (security_id), \n"
        "\tUNIQUE (plaid_security_id)\n"
        ")"
    ),
    "CREATE INDEX ix_securities_ticker ON securities (ticker)",
    (
        "CREATE TABLE holdings_snapshots (\n"
        "\tsnapshot_date DATE NOT NULL, \n"
        "\taccount_id INTEGER NOT NULL, \n"
        "\tsecurity_id INTEGER NOT NULL, \n"
        "\tquantity NUMERIC(28, 10) NOT NULL, \n"
        "\tinstitution_price NUMERIC(20, 6), \n"
        "\tinstitution_value NUMERIC(20, 6), \n"
        "\tcost_basis NUMERIC(20, 6), \n"
        "\tcurrency VARCHAR(3) DEFAULT 'USD' NOT NULL, origin VARCHAR(16) DEFAULT 'broker' NOT NULL, quantity_unit VARCHAR(32) DEFAULT 'unknown' NOT NULL, \n"
        "\tPRIMARY KEY (snapshot_date, account_id, security_id), \n"
        "\tFOREIGN KEY(account_id) REFERENCES accounts (account_id) ON DELETE CASCADE, \n"
        "\tFOREIGN KEY(security_id) REFERENCES securities (security_id) ON DELETE RESTRICT\n"
        ")"
    ),
    "CREATE INDEX ix_holdings_snapshots_date ON holdings_snapshots (snapshot_date)",
    "CREATE INDEX ix_holdings_snapshots_account ON holdings_snapshots (account_id, snapshot_date)",
    (
        "CREATE TABLE investment_transactions (\n"
        "\tplaid_investment_transaction_id VARCHAR NOT NULL, \n"
        "\taccount_id INTEGER NOT NULL, \n"
        "\tsecurity_id INTEGER, \n"
        "\tdate DATE NOT NULL, \n"
        "\tname VARCHAR, \n"
        "\tquantity NUMERIC(28, 10) DEFAULT '0' NOT NULL, \n"
        "\tamount NUMERIC(20, 6) NOT NULL, \n"
        "\tprice NUMERIC(20, 6), \n"
        "\tfees NUMERIC(20, 6), \n"
        "\ttype VARCHAR NOT NULL, \n"
        "\tsubtype VARCHAR, \n"
        "\tcurrency VARCHAR(3) DEFAULT 'USD' NOT NULL, origin VARCHAR(16) DEFAULT 'broker' NOT NULL, \n"
        "\tPRIMARY KEY (plaid_investment_transaction_id), \n"
        "\tFOREIGN KEY(account_id) REFERENCES accounts (account_id) ON DELETE CASCADE, \n"
        "\tFOREIGN KEY(security_id) REFERENCES securities (security_id) ON DELETE RESTRICT\n"
        ")"
    ),
    "CREATE INDEX ix_inv_tx_account_date ON investment_transactions (account_id, date)",
    "CREATE INDEX ix_inv_tx_date ON investment_transactions (date)",
    (
        "CREATE TABLE benchmarks (\n"
        "\tsymbol VARCHAR(16) NOT NULL, \n"
        "\tdate DATE NOT NULL, \n"
        "\tclose NUMERIC(20, 6) NOT NULL, total_return_close NUMERIC(20, 6), \n"
        "\tPRIMARY KEY (symbol, date)\n"
        ")"
    ),
    (
        "CREATE TABLE portfolio_values_daily (\n"
        "\tdate DATE NOT NULL, \n"
        "\ttotal_value NUMERIC(20, 6) NOT NULL, \n"
        "\ttotal_cost_basis NUMERIC(20, 6), \n"
        "\tsource VARCHAR(16) NOT NULL, \n"
        "\tPRIMARY KEY (date)\n"
        ")"
    ),
    (
        "CREATE TABLE \"items\" (\n"
        "\titem_id INTEGER NOT NULL, \n"
        "\tplaid_item_id VARCHAR, \n"
        "\tplaid_access_token_encrypted VARCHAR, \n"
        "\tplaid_institution_id VARCHAR, \n"
        "\tinstitution_name VARCHAR, \n"
        "\tlinked_at DATETIME DEFAULT (CURRENT_TIMESTAMP) NOT NULL, \n"
        "\tlast_refreshed_at DATETIME, \n"
        "\tlast_transactions_cursor VARCHAR, \n"
        "\tsource VARCHAR(16) DEFAULT 'plaid' NOT NULL, \n"
        "\tsnaptrade_user_id VARCHAR, \n"
        "\tsnaptrade_user_secret_encrypted VARCHAR, \n"
        "\tsnaptrade_authorization_id VARCHAR, is_data_active BOOLEAN DEFAULT 1 NOT NULL, \n"
        "\tPRIMARY KEY (item_id), \n"
        "\tCONSTRAINT uq_items_snaptrade_authorization_id UNIQUE (snaptrade_authorization_id), \n"
        "\tUNIQUE (plaid_item_id)\n"
        ")"
    ),
    (
        "CREATE TABLE snaptrade_users (\n"
        "\tuser_id VARCHAR NOT NULL, \n"
        "\tuser_secret_encrypted VARCHAR NOT NULL, \n"
        "\tregistered_at DATETIME DEFAULT CURRENT_TIMESTAMP NOT NULL, \n"
        "\tPRIMARY KEY (user_id)\n"
        ")"
    ),
    (
        "CREATE TABLE cost_basis_overrides (\n"
        "\taccount_id INTEGER NOT NULL, \n"
        "\tsecurity_id INTEGER NOT NULL, \n"
        "\ttotal_cost_basis NUMERIC(20, 6) NOT NULL, \n"
        "\tnotes VARCHAR, \n"
        "\tupdated_at DATETIME DEFAULT CURRENT_TIMESTAMP NOT NULL, source VARCHAR(32) DEFAULT 'manual' NOT NULL, acquired_at DATE, \n"
        "\tPRIMARY KEY (account_id, security_id), \n"
        "\tFOREIGN KEY(account_id) REFERENCES accounts (account_id) ON DELETE CASCADE, \n"
        "\tFOREIGN KEY(security_id) REFERENCES securities (security_id) ON DELETE CASCADE\n"
        ")"
    ),
    (
        "CREATE TABLE ticker_overrides (\n"
        "\tsecurity_id INTEGER NOT NULL, \n"
        "\tticker VARCHAR(32) NOT NULL, \n"
        "\tnotes VARCHAR, \n"
        "\tupdated_at DATETIME DEFAULT CURRENT_TIMESTAMP NOT NULL, \n"
        "\tPRIMARY KEY (security_id), \n"
        "\tFOREIGN KEY(security_id) REFERENCES securities (security_id) ON DELETE CASCADE\n"
        ")"
    ),
    (
        "CREATE TABLE policy_weights (\n"
        "\tticker VARCHAR(16) NOT NULL, \n"
        "\tweight_bps INTEGER NOT NULL, \n"
        "\tnotes VARCHAR, \n"
        "\tupdated_at DATETIME DEFAULT CURRENT_TIMESTAMP NOT NULL, \n"
        "\tPRIMARY KEY (ticker)\n"
        ")"
    ),
    (
        "CREATE TABLE trade_decisions (\n"
        "\tdecision_id INTEGER NOT NULL, \n"
        "\tdecision_date DATE NOT NULL, \n"
        "\tticker VARCHAR(16) NOT NULL, \n"
        "\taction VARCHAR(16) NOT NULL, \n"
        "\tthesis TEXT NOT NULL, \n"
        "\texpected_outcome TEXT, \n"
        "\tinvalidation_triggers TEXT, \n"
        "\tposition_size_pct NUMERIC(8, 4), \n"
        "\ttime_horizon_months INTEGER, \n"
        "\tconfidence VARCHAR(16), \n"
        "\tnotes TEXT, \n"
        "\toutcome_date DATE, \n"
        "\toutcome_notes TEXT, \n"
        "\toutcome_status VARCHAR(16), \n"
        "\tcreated_at DATETIME DEFAULT CURRENT_TIMESTAMP NOT NULL, \n"
        "\tupdated_at DATETIME DEFAULT CURRENT_TIMESTAMP NOT NULL, linked_brief_path VARCHAR(512), \n"
        "\tPRIMARY KEY (decision_id)\n"
        ")"
    ),
    "CREATE INDEX ix_trade_decisions_ticker_date ON trade_decisions (ticker, decision_date)",
    (
        "CREATE TABLE trade_tags (\n"
        "\ttag_id INTEGER NOT NULL, \n"
        "\tticker VARCHAR(16) NOT NULL, \n"
        "\tperiod_start DATE NOT NULL, \n"
        "\tperiod_end DATE, \n"
        "\ttag VARCHAR(32) NOT NULL, \n"
        "\tnotes TEXT, \n"
        "\tcreated_at DATETIME DEFAULT CURRENT_TIMESTAMP NOT NULL, \n"
        "\tPRIMARY KEY (tag_id)\n"
        ")"
    ),
    "CREATE INDEX ix_trade_tags_ticker ON trade_tags (ticker)",
    (
        "CREATE TABLE earnings_calendar (\n"
        "\tticker VARCHAR(16) NOT NULL, \n"
        "\tearnings_date DATE NOT NULL, \n"
        "\tearnings_time VARCHAR(16), \n"
        "\teps_estimate NUMERIC(12, 4), \n"
        "\teps_actual NUMERIC(12, 4), \n"
        "\trevenue_estimate NUMERIC(20, 2), \n"
        "\trevenue_actual NUMERIC(20, 2), \n"
        "\tnotes TEXT, \n"
        "\tfetched_at DATETIME DEFAULT CURRENT_TIMESTAMP NOT NULL, \n"
        "\tPRIMARY KEY (ticker, earnings_date)\n"
        ")"
    ),
    (
        "CREATE TABLE tax_form_imports (\n"
        "\timport_id INTEGER NOT NULL, \n"
        "\tbroker VARCHAR(32) NOT NULL, \n"
        "\ttax_year INTEGER NOT NULL, \n"
        "\taccount_mask VARCHAR(32), \n"
        "\taccount_id INTEGER, \n"
        "\tform_types VARCHAR(128), \n"
        "\tfile_path VARCHAR(512), \n"
        "\tdocument_id VARCHAR(64), \n"
        "\tstatement_date DATE, \n"
        "\trecipient_name VARCHAR(128), \n"
        "\tnotes TEXT, \n"
        "\timported_at DATETIME DEFAULT CURRENT_TIMESTAMP NOT NULL, \n"
        "\tPRIMARY KEY (import_id), \n"
        "\tFOREIGN KEY(account_id) REFERENCES accounts (account_id) ON DELETE SET NULL\n"
        ")"
    ),
    "CREATE INDEX ix_tax_form_imports_broker_year ON tax_form_imports (broker, tax_year)",
    (
        "CREATE TABLE tax_form_realized_lots (\n"
        "\tlot_id INTEGER NOT NULL, \n"
        "\timport_id INTEGER NOT NULL, \n"
        "\tdescription VARCHAR(256), \n"
        "\tsymbol VARCHAR(16), \n"
        "\tcusip VARCHAR(16), \n"
        "\tsecurity_id INTEGER, \n"
        "\tacquired_date DATE, \n"
        "\tacquired_various BOOLEAN DEFAULT 0 NOT NULL, \n"
        "\tdisposed_date DATE NOT NULL, \n"
        "\tquantity NUMERIC(28, 10) NOT NULL, \n"
        "\tproceeds NUMERIC(20, 6) NOT NULL, \n"
        "\tcost_basis NUMERIC(20, 6) NOT NULL, \n"
        "\twash_sale_loss_disallowed NUMERIC(20, 6), \n"
        "\tnet_gain_loss NUMERIC(20, 6) NOT NULL, \n"
        "\tterm VARCHAR(16) NOT NULL, \n"
        "\tform_8949_type VARCHAR(8), \n"
        "\tproceeds_net_or_gross VARCHAR(8), \n"
        "\tadditional_info VARCHAR(256), \n"
        "\tnotes TEXT, \n"
        "\tPRIMARY KEY (lot_id), \n"
        "\tFOREIGN KEY(import_id) REFERENCES tax_form_imports (import_id) ON DELETE CASCADE, \n"
        "\tFOREIGN KEY(security_id) REFERENCES securities (security_id) ON DELETE SET NULL\n"
        ")"
    ),
    "CREATE INDEX ix_tax_form_realized_lots_import_id ON tax_form_realized_lots (import_id)",
    "CREATE INDEX ix_tax_form_realized_lots_security_id ON tax_form_realized_lots (security_id)",
    (
        "CREATE TABLE tax_form_dividends (\n"
        "\tdiv_id INTEGER NOT NULL, \n"
        "\timport_id INTEGER NOT NULL, \n"
        "\tsecurity_description VARCHAR(256), \n"
        "\tsymbol VARCHAR(16), \n"
        "\tcusip VARCHAR(16), \n"
        "\tsecurity_id INTEGER, \n"
        "\tpayment_date DATE, \n"
        "\tamount NUMERIC(20, 6) NOT NULL, \n"
        "\ttransaction_type VARCHAR(64) NOT NULL, \n"
        "\tcountry VARCHAR(8), \n"
        "\tnotes TEXT, \n"
        "\tPRIMARY KEY (div_id), \n"
        "\tFOREIGN KEY(import_id) REFERENCES tax_form_imports (import_id) ON DELETE CASCADE, \n"
        "\tFOREIGN KEY(security_id) REFERENCES securities (security_id) ON DELETE SET NULL\n"
        ")"
    ),
    "CREATE INDEX ix_tax_form_dividends_import_id ON tax_form_dividends (import_id)",
    (
        "CREATE TABLE tax_form_interest (\n"
        "\tint_id INTEGER NOT NULL, \n"
        "\timport_id INTEGER NOT NULL, \n"
        "\tdescription VARCHAR(256), \n"
        "\tpayment_date DATE, \n"
        "\tamount NUMERIC(20, 6) NOT NULL, \n"
        "\ttransaction_type VARCHAR(32) DEFAULT 'Interest' NOT NULL, \n"
        "\tPRIMARY KEY (int_id), \n"
        "\tFOREIGN KEY(import_id) REFERENCES tax_form_imports (import_id) ON DELETE CASCADE\n"
        ")"
    ),
    "CREATE INDEX ix_tax_form_interest_import_id ON tax_form_interest (import_id)",
    (
        "CREATE TABLE tax_form_retirement_distributions (\n"
        "\tdist_id INTEGER NOT NULL, \n"
        "\timport_id INTEGER NOT NULL, \n"
        "\tgross_distribution NUMERIC(20, 6), \n"
        "\ttaxable_amount NUMERIC(20, 6), \n"
        "\tfederal_tax_withheld NUMERIC(20, 6), \n"
        "\tstate_tax_withheld NUMERIC(20, 6), \n"
        "\tdistribution_code VARCHAR(8), \n"
        "\tpayer VARCHAR(128), \n"
        "\tnotes TEXT, \n"
        "\tPRIMARY KEY (dist_id), \n"
        "\tFOREIGN KEY(import_id) REFERENCES tax_form_imports (import_id) ON DELETE CASCADE\n"
        ")"
    ),
    "CREATE INDEX ix_tax_form_retirement_distributions_import_id ON tax_form_retirement_distributions (import_id)",
    (
        "CREATE TABLE transaction_overrides (\n"
        "\tplaid_investment_transaction_id VARCHAR NOT NULL, \n"
        "\tclassification VARCHAR(32) NOT NULL, \n"
        "\tnotes TEXT, \n"
        "\tupdated_at DATETIME DEFAULT CURRENT_TIMESTAMP NOT NULL, \n"
        "\tPRIMARY KEY (plaid_investment_transaction_id), \n"
        "\tCONSTRAINT ck_transaction_overrides_classification CHECK (classification IN ('external_in', 'external_out', 'internal')), \n"
        "\tFOREIGN KEY(plaid_investment_transaction_id) REFERENCES investment_transactions (plaid_investment_transaction_id) ON DELETE CASCADE\n"
        ")"
    ),
    (
        "CREATE TABLE chat_sessions (\n"
        "\tsession_id INTEGER NOT NULL, \n"
        "\ttitle VARCHAR(200) NOT NULL, \n"
        "\tcreated_at DATETIME DEFAULT CURRENT_TIMESTAMP NOT NULL, \n"
        "\tupdated_at DATETIME DEFAULT CURRENT_TIMESTAMP NOT NULL, \n"
        "\tlast_context_refresh_at DATETIME, \n"
        "\tPRIMARY KEY (session_id)\n"
        ")"
    ),
    (
        "CREATE TABLE chat_turns (\n"
        "\tturn_id INTEGER NOT NULL, \n"
        "\tsession_id INTEGER NOT NULL, \n"
        "\trole VARCHAR(16) NOT NULL, \n"
        "\tcontent TEXT NOT NULL, \n"
        "\tmodel_used VARCHAR(64), \n"
        "\tcreated_at DATETIME DEFAULT CURRENT_TIMESTAMP NOT NULL, \n"
        "\tPRIMARY KEY (turn_id), \n"
        "\tFOREIGN KEY(session_id) REFERENCES chat_sessions (session_id) ON DELETE CASCADE\n"
        ")"
    ),
    "CREATE INDEX ix_chat_turns_session ON chat_turns (session_id, turn_id)",
    (
        "CREATE TABLE monthly_briefs (\n"
        "\tbrief_id INTEGER NOT NULL, \n"
        "\tperiod_yyyymm VARCHAR(7) NOT NULL, \n"
        "\thtml TEXT NOT NULL, \n"
        "\tmodel_used VARCHAR(64), \n"
        "\tgenerated_at DATETIME DEFAULT CURRENT_TIMESTAMP NOT NULL, \n"
        "\tPRIMARY KEY (brief_id), \n"
        "\tCONSTRAINT uq_monthly_briefs_period UNIQUE (period_yyyymm)\n"
        ")"
    ),
    (
        "CREATE TABLE human_capital_overlap (\n"
        "\tticker VARCHAR(16) NOT NULL, \n"
        "\tbucket VARCHAR(64) NOT NULL, \n"
        "\tweight_pct NUMERIC(6, 3) NOT NULL, \n"
        "\tnotes VARCHAR, \n"
        "\tupdated_at DATETIME DEFAULT CURRENT_TIMESTAMP NOT NULL, \n"
        "\tPRIMARY KEY (ticker, bucket)\n"
        ")"
    ),
    (
        "CREATE TABLE monthly_brief_jobs (\n"
        "\tjob_id INTEGER NOT NULL, \n"
        "\tperiod_yyyymm VARCHAR(7) NOT NULL, \n"
        "\tstatus VARCHAR(16) NOT NULL, \n"
        "\tstarted_at DATETIME DEFAULT CURRENT_TIMESTAMP NOT NULL, \n"
        "\tcompleted_at DATETIME, \n"
        "\tbrief_id INTEGER, \n"
        "\terror TEXT, \n"
        "\tPRIMARY KEY (job_id), \n"
        "\tFOREIGN KEY(brief_id) REFERENCES monthly_briefs (brief_id) ON DELETE SET NULL\n"
        ")"
    ),
    "CREATE INDEX ix_monthly_brief_jobs_status ON monthly_brief_jobs (status)",
    "CREATE INDEX ix_monthly_brief_jobs_period ON monthly_brief_jobs (period_yyyymm, started_at)",
    (
        "CREATE TABLE security_classifications (\n"
        "\tsecurity_id INTEGER NOT NULL, \n"
        "\tsector VARCHAR(64), \n"
        "\tregion VARCHAR(32), \n"
        "\tsource VARCHAR(16) DEFAULT 'auto' NOT NULL, \n"
        "\tnotes VARCHAR, \n"
        "\tupdated_at DATETIME DEFAULT CURRENT_TIMESTAMP NOT NULL, \n"
        "\tPRIMARY KEY (security_id), \n"
        "\tFOREIGN KEY(security_id) REFERENCES securities (security_id) ON DELETE CASCADE\n"
        ")"
    ),
    (
        "CREATE TABLE action_queue (\n"
        "\tid INTEGER NOT NULL, \n"
        "\tsignature VARCHAR(64) NOT NULL, \n"
        "\tticker VARCHAR(32) NOT NULL, \n"
        "\tname VARCHAR, \n"
        "\ttier VARCHAR(8) NOT NULL, \n"
        "\taction VARCHAR(16) NOT NULL, \n"
        "\trank INTEGER DEFAULT '0' NOT NULL, \n"
        "\theadline TEXT NOT NULL, \n"
        "\trationale TEXT NOT NULL, \n"
        "\tsuggested_action TEXT NOT NULL, \n"
        "\tweight_pct NUMERIC(9, 4) DEFAULT '0' NOT NULL, \n"
        "\tevidence_json TEXT DEFAULT '{}' NOT NULL, \n"
        "\tsignal_kinds_json TEXT DEFAULT '[]' NOT NULL, \n"
        "\tllm_ranked BOOLEAN DEFAULT 1 NOT NULL, \n"
        "\tstatus VARCHAR(16) DEFAULT 'open' NOT NULL, \n"
        "\tsnooze_until DATE, \n"
        "\tcommitment_json TEXT, \n"
        "\taccepted_at DATETIME, \n"
        "\tdismissed_at DATETIME, \n"
        "\tfirst_seen_at DATETIME DEFAULT CURRENT_TIMESTAMP NOT NULL, \n"
        "\tlast_seen_at DATETIME DEFAULT CURRENT_TIMESTAMP NOT NULL, \n"
        "\tupdated_at DATETIME DEFAULT CURRENT_TIMESTAMP NOT NULL, execution_status VARCHAR(16) DEFAULT 'pending' NOT NULL, executed_at DATETIME, executed_weight_pct NUMERIC(9, 4), execution_notes TEXT, execution_overridden BOOLEAN DEFAULT 0 NOT NULL, \n"
        "\tPRIMARY KEY (id), \n"
        "\tCONSTRAINT uq_action_queue_signature UNIQUE (signature)\n"
        ")"
    ),
    "CREATE INDEX ix_action_queue_status ON action_queue (status)",
    (
        "CREATE TABLE stock_splits (\n"
        "\tsecurity_id INTEGER NOT NULL, \n"
        "\tsplit_date DATE NOT NULL, \n"
        "\tratio NUMERIC(20, 10) NOT NULL, \n"
        "\tPRIMARY KEY (security_id, split_date), \n"
        "\tFOREIGN KEY(security_id) REFERENCES securities (security_id) ON DELETE CASCADE\n"
        ")"
    ),
    (
        "CREATE TABLE policy_state (\n"
        "\tsingleton_id INTEGER NOT NULL, \n"
        "\trevision INTEGER NOT NULL, \n"
        "\tsource VARCHAR(64) NOT NULL, \n"
        "\tas_of DATETIME NOT NULL, \n"
        "\tbenchmark_status VARCHAR(16) NOT NULL, \n"
        "\tbenchmark_invalidated_at DATETIME, \n"
        "\tupdated_at DATETIME DEFAULT CURRENT_TIMESTAMP NOT NULL, \n"
        "\tPRIMARY KEY (singleton_id), \n"
        "\tCONSTRAINT ck_policy_state_singleton CHECK (singleton_id = 1), \n"
        "\tCONSTRAINT ck_policy_state_revision_nonnegative CHECK (revision >= 0), \n"
        "\tCONSTRAINT ck_policy_state_benchmark_status CHECK (benchmark_status IN ('current', 'required'))\n"
        ")"
    ),
    (
        "CREATE TABLE policy_write_receipts (\n"
        "\treceipt_id VARCHAR(36) NOT NULL, \n"
        "\tidempotency_key VARCHAR(128) NOT NULL, \n"
        "\trequest_hash VARCHAR(64) NOT NULL, \n"
        "\texpected_revision INTEGER NOT NULL, \n"
        "\taccepted_revision INTEGER NOT NULL, \n"
        "\tsource VARCHAR(64) NOT NULL, \n"
        "\tas_of DATETIME NOT NULL, \n"
        "\toutcome VARCHAR(16) NOT NULL, \n"
        "\tresponse_json TEXT NOT NULL, \n"
        "\tcreated_at DATETIME DEFAULT CURRENT_TIMESTAMP NOT NULL, \n"
        "\tPRIMARY KEY (receipt_id), \n"
        "\tCONSTRAINT ck_policy_write_receipts_outcome CHECK (outcome IN ('applied', 'unchanged')), \n"
        "\tCONSTRAINT uq_policy_write_receipts_key UNIQUE (idempotency_key)\n"
        ")"
    ),
    (
        "CREATE TABLE \"prices\" (\n"
        "\tsecurity_id INTEGER NOT NULL, \n"
        "\tdate DATE NOT NULL, \n"
        "\tclose NUMERIC(20, 6) NOT NULL, \n"
        "\tsource VARCHAR(32) DEFAULT 'unknown' NOT NULL, \n"
        "\tadjustment_basis VARCHAR(32) DEFAULT 'unknown' NOT NULL, \n"
        "\tPRIMARY KEY (security_id, date), \n"
        "\tCONSTRAINT ck_prices_source CHECK (source IN ('unknown', 'yfinance', 'stooq')), \n"
        "\tCONSTRAINT ck_prices_adjustment_basis CHECK (adjustment_basis IN ('unknown', 'raw_unadjusted', 'split_adjusted', 'total_return_adjusted')), \n"
        "\tFOREIGN KEY(security_id) REFERENCES securities (security_id) ON DELETE CASCADE\n"
        ")"
    ),
    (
        "CREATE TABLE cashflow_source_gaps (\n"
        "\tgap_id INTEGER NOT NULL, \n"
        "\tattestation_id INTEGER NOT NULL, \n"
        "\tgap_start DATE NOT NULL, \n"
        "\tgap_end DATE NOT NULL, \n"
        "\treason_code VARCHAR(48) NOT NULL, \n"
        "\tPRIMARY KEY (gap_id), \n"
        "\tCONSTRAINT ck_cashflow_source_gaps_date_order CHECK (gap_start <= gap_end), \n"
        "\tCONSTRAINT ck_cashflow_source_gaps_reason_code CHECK (reason_code IN ('provider_history_unavailable', 'statement_missing', 'unresolved_classification', 'unreconciled_difference')), \n"
        "\tFOREIGN KEY(attestation_id) REFERENCES cashflow_source_attestations (attestation_id) ON DELETE CASCADE\n"
        ")"
    ),
    "CREATE INDEX ix_cashflow_source_gaps_attestation ON cashflow_source_gaps (attestation_id)",
    (
        "CREATE TABLE cashflow_source_events (\n"
        "\tsource_event_id VARCHAR(64) NOT NULL, \n"
        "\tattestation_id INTEGER NOT NULL, \n"
        "\tsource_record_id VARCHAR(512), \n"
        "\tsource_locator_kind VARCHAR(32) NOT NULL, \n"
        "\tsource_locator VARCHAR(512) NOT NULL, \n"
        "\tsource_row_ordinal INTEGER, \n"
        "\tsource_page INTEGER, \n"
        "\tsource_line INTEGER, \n"
        "\tsource_row_sha256 VARCHAR(64) NOT NULL, \n"
        "\tactivity_date DATE, \n"
        "\tprocess_date DATE, \n"
        "\tsettlement_date DATE, \n"
        "\tsource_amount NUMERIC(20, 6) NOT NULL, \n"
        "\tsource_amount_sign_basis VARCHAR(32) NOT NULL, \n"
        "\tcurrency VARCHAR(3) NOT NULL, \n"
        "\tsource_code VARCHAR(32), \n"
        "\tcreated_at DATETIME DEFAULT CURRENT_TIMESTAMP NOT NULL, \n"
        "\tPRIMARY KEY (source_event_id), \n"
        "\tCONSTRAINT ck_cashflow_source_events_id_length CHECK (length(source_event_id) = 64), \n"
        "\tCONSTRAINT ck_cashflow_source_events_row_sha256_length CHECK (length(source_row_sha256) = 64), \n"
        "\tCONSTRAINT ck_cashflow_source_events_locator_kind CHECK (source_locator_kind IN ('row', 'page_line', 'provider_record')), \n"
        "\tCONSTRAINT ck_cashflow_source_events_amount_sign_basis CHECK (source_amount_sign_basis IN ('statement_printed', 'provider_reported', 'normalized_external')), \n"
        "\tCONSTRAINT ck_cashflow_source_events_has_date CHECK (activity_date IS NOT NULL OR process_date IS NOT NULL OR settlement_date IS NOT NULL), \n"
        "\tCONSTRAINT ck_cashflow_source_events_locator_shape CHECK ((source_locator_kind = 'row' AND source_row_ordinal IS NOT NULL AND source_page IS NULL AND source_line IS NULL) OR (source_locator_kind = 'page_line' AND source_row_ordinal IS NULL AND source_page IS NOT NULL AND source_line IS NOT NULL) OR (source_locator_kind = 'provider_record' AND source_row_ordinal IS NULL AND source_page IS NULL AND source_line IS NULL AND source_record_id IS NOT NULL)), \n"
        "\tCONSTRAINT ck_cashflow_source_events_row_ordinal_positive CHECK (source_row_ordinal IS NULL OR source_row_ordinal > 0), \n"
        "\tCONSTRAINT ck_cashflow_source_events_page_positive CHECK (source_page IS NULL OR source_page > 0), \n"
        "\tCONSTRAINT ck_cashflow_source_events_line_positive CHECK (source_line IS NULL OR source_line > 0), \n"
        "\tFOREIGN KEY(attestation_id) REFERENCES cashflow_source_attestations (attestation_id) ON DELETE RESTRICT, \n"
        "\tCONSTRAINT uq_cashflow_source_events_attestation_locator UNIQUE (attestation_id, source_locator_kind, source_locator)\n"
        ")"
    ),
    "CREATE INDEX ix_cashflow_source_events_attestation ON cashflow_source_events (attestation_id)",
    "CREATE INDEX ix_cashflow_source_events_activity_date ON cashflow_source_events (activity_date)",
    (
        "CREATE TABLE cashflow_reconciliation_decisions (\n"
        "\tdecision_key VARCHAR(64) NOT NULL, \n"
        "\tsource_event_id VARCHAR(64) NOT NULL, \n"
        "\ttarget_transaction_id VARCHAR, \n"
        "\tresolution_kind VARCHAR(48) NOT NULL, \n"
        "\tclassification VARCHAR(32), \n"
        "\tsigned_external_amount NUMERIC(20, 6), \n"
        "\teffective_date DATE, \n"
        "\teffective_date_basis VARCHAR(32), \n"
        "\teffective_timezone VARCHAR(64), \n"
        "\tdecision_authority VARCHAR(32) NOT NULL, \n"
        "\tconfidence VARCHAR(16) NOT NULL, \n"
        "\tassumption_code VARCHAR(64), \n"
        "\tmethodology_version VARCHAR(16) NOT NULL, \n"
        "\tdecision_payload_sha256 VARCHAR(64) NOT NULL, \n"
        "\tapproved_at DATETIME, \n"
        "\tcreated_at DATETIME DEFAULT CURRENT_TIMESTAMP NOT NULL, \n"
        "\tsuperseded_at DATETIME, \n"
        "\tsuperseded_by_decision_key VARCHAR(64), \n"
        "\tPRIMARY KEY (decision_key), \n"
        "\tCONSTRAINT ck_cashflow_reconciliation_decisions_key_length CHECK (length(decision_key) = 64), \n"
        "\tCONSTRAINT ck_cashflow_reconciliation_decisions_payload_sha256_length CHECK (length(decision_payload_sha256) = 64), \n"
        "\tCONSTRAINT ck_cashflow_reconciliation_decisions_resolution_kind CHECK (resolution_kind IN ('provider_exact', 'statement_supplement', 'internal', 'excluded', 'unresolved', 'provider_supersedes_supplement')), \n"
        "\tCONSTRAINT ck_cashflow_reconciliation_decisions_classification CHECK (classification IS NULL OR classification IN ('external_in', 'external_out', 'internal', 'excluded')), \n"
        "\tCONSTRAINT ck_cashflow_reconciliation_decisions_authority CHECK (decision_authority IN ('provider', 'brokerage_statement', 'owner_approved')), \n"
        "\tCONSTRAINT ck_cashflow_reconciliation_decisions_confidence CHECK (confidence IN ('exact', 'high', 'provisional')), \n"
        "\tCONSTRAINT ck_cashflow_reconciliation_decisions_date_basis CHECK (effective_date_basis IS NULL OR effective_date_basis IN ('source_activity', 'source_process', 'source_settlement', 'provider_posting', 'owner_resolved')), \n"
        "\tCONSTRAINT ck_cashflow_reconciliation_decisions_resolution_fields CHECK ((resolution_kind = 'unresolved' AND classification IS NULL AND signed_external_amount IS NULL AND effective_date IS NULL AND effective_date_basis IS NULL AND effective_timezone IS NULL AND target_transaction_id IS NULL) OR (resolution_kind != 'unresolved' AND classification IS NOT NULL AND signed_external_amount IS NOT NULL AND effective_date IS NOT NULL AND effective_date_basis IS NOT NULL AND effective_timezone IS NOT NULL)), \n"
        "\tCONSTRAINT ck_cashflow_reconciliation_decisions_amount_direction CHECK ((classification = 'external_in' AND signed_external_amount > 0) OR (classification = 'external_out' AND signed_external_amount < 0) OR (classification IN ('internal', 'excluded') AND signed_external_amount = 0) OR (classification IS NULL AND signed_external_amount IS NULL)), \n"
        "\tCONSTRAINT ck_cashflow_reconciliation_decisions_resolution_semantics CHECK ((resolution_kind IN ('provider_exact', 'statement_supplement', 'provider_supersedes_supplement') AND classification IN ('external_in', 'external_out') AND target_transaction_id IS NOT NULL) OR (resolution_kind = 'internal' AND classification = 'internal' AND signed_external_amount = 0) OR (resolution_kind = 'excluded' AND classification = 'excluded' AND signed_external_amount = 0) OR (resolution_kind = 'unresolved' AND classification IS NULL AND signed_external_amount IS NULL AND target_transaction_id IS NULL)), \n"
        "\tCONSTRAINT ck_cashflow_reconciliation_decisions_supersession_pair CHECK ((superseded_at IS NULL AND superseded_by_decision_key IS NULL) OR (superseded_at IS NOT NULL AND superseded_by_decision_key IS NOT NULL)), \n"
        "\tCONSTRAINT ck_cashflow_reconciliation_decisions_no_self_supersession CHECK (superseded_by_decision_key IS NULL OR superseded_by_decision_key != decision_key), \n"
        "\tFOREIGN KEY(source_event_id) REFERENCES cashflow_source_events (source_event_id) ON DELETE RESTRICT, \n"
        "\tFOREIGN KEY(target_transaction_id) REFERENCES investment_transactions (plaid_investment_transaction_id) ON DELETE RESTRICT, \n"
        "\tCONSTRAINT fk_cashflow_reconciliation_decisions_same_event_successor FOREIGN KEY(source_event_id, superseded_by_decision_key) REFERENCES cashflow_reconciliation_decisions (source_event_id, decision_key) ON DELETE RESTRICT DEFERRABLE INITIALLY DEFERRED, \n"
        "\tCONSTRAINT uq_cashflow_reconciliation_decisions_event_key UNIQUE (source_event_id, decision_key)\n"
        ")"
    ),
    "CREATE UNIQUE INDEX uq_cashflow_reconciliation_decisions_current_event ON cashflow_reconciliation_decisions (source_event_id) WHERE superseded_at IS NULL",
    "CREATE INDEX ix_cashflow_reconciliation_decisions_target ON cashflow_reconciliation_decisions (target_transaction_id)",
    (
        "CREATE TABLE cashflow_reconciliation_run_decisions (\n"
        "\trun_id VARCHAR(64) NOT NULL, \n"
        "\tdecision_key VARCHAR(64) NOT NULL, \n"
        "\tmembership_kind VARCHAR(16) NOT NULL, \n"
        "\tcreated_at DATETIME DEFAULT CURRENT_TIMESTAMP NOT NULL, \n"
        "\tPRIMARY KEY (run_id, decision_key), \n"
        "\tCONSTRAINT ck_cashflow_reconciliation_run_decisions_membership_kind CHECK (membership_kind IN ('created', 'superseded', 'verified')), \n"
        "\tFOREIGN KEY(run_id) REFERENCES cashflow_reconciliation_runs (run_id) ON DELETE RESTRICT, \n"
        "\tFOREIGN KEY(decision_key) REFERENCES cashflow_reconciliation_decisions (decision_key) ON DELETE RESTRICT\n"
        ")"
    ),
    "CREATE INDEX ix_cashflow_reconciliation_run_decisions_decision ON cashflow_reconciliation_run_decisions (decision_key)",
    (
        "CREATE TABLE cashflow_reconciliation_run_transaction_mutations (\n"
        "\trun_id VARCHAR(64) NOT NULL, \n"
        "\ttarget_transaction_id VARCHAR NOT NULL, \n"
        "\tmutation_kind VARCHAR(32) NOT NULL, \n"
        "\tbefore_payload_sha256 VARCHAR(64), \n"
        "\tafter_payload_sha256 VARCHAR(64) NOT NULL, \n"
        "\tcreated_at DATETIME DEFAULT CURRENT_TIMESTAMP NOT NULL, \n"
        "\tPRIMARY KEY (run_id, target_transaction_id, mutation_kind), \n"
        "\tCONSTRAINT ck_cashflow_reconciliation_run_tx_mutations_kind CHECK (mutation_kind IN ('transaction_insert', 'override_insert', 'override_update')), \n"
        "\tCONSTRAINT ck_cashflow_reconciliation_run_tx_mutations_before_sha256_length CHECK (before_payload_sha256 IS NULL OR length(before_payload_sha256) = 64), \n"
        "\tCONSTRAINT ck_cashflow_reconciliation_run_tx_mutations_after_sha256_length CHECK (length(after_payload_sha256) = 64), \n"
        "\tCONSTRAINT ck_cashflow_reconciliation_run_tx_mutations_payload_shape CHECK ((mutation_kind IN ('transaction_insert', 'override_insert') AND before_payload_sha256 IS NULL) OR (mutation_kind = 'override_update' AND before_payload_sha256 IS NOT NULL)), \n"
        "\tFOREIGN KEY(run_id) REFERENCES cashflow_reconciliation_runs (run_id) ON DELETE RESTRICT, \n"
        "\tFOREIGN KEY(target_transaction_id) REFERENCES investment_transactions (plaid_investment_transaction_id) ON DELETE RESTRICT\n"
        ")"
    ),
    "CREATE INDEX ix_cashflow_reconciliation_run_tx_mutations_target ON cashflow_reconciliation_run_transaction_mutations (target_transaction_id)",
    (
        "CREATE TABLE \"cashflow_reconciliation_runs\" (\n"
        "\trun_id VARCHAR(64) NOT NULL, \n"
        "\tplan_digest VARCHAR(64) NOT NULL, \n"
        "\tmanifest_set_sha256 VARCHAR(64) NOT NULL, \n"
        "\tsoftware_revision VARCHAR(64) NOT NULL, \n"
        "\tbackup_reference VARCHAR(512) NOT NULL, \n"
        "\tpreview_reference VARCHAR(512) NOT NULL, \n"
        "\taffected_start DATE NOT NULL, \n"
        "\taffected_end DATE NOT NULL, \n"
        "\taffected_account_count INTEGER NOT NULL, \n"
        "\tsource_event_count INTEGER NOT NULL, \n"
        "\tplanned_mutation_count INTEGER NOT NULL, \n"
        "\tapplied_mutation_count INTEGER NOT NULL, \n"
        "\tstatus VARCHAR(16) NOT NULL, \n"
        "\tapproved_at DATETIME, \n"
        "\tapplied_at DATETIME, \n"
        "\tcreated_at DATETIME DEFAULT (CURRENT_TIMESTAMP) NOT NULL, \n"
        "\trequested_return_start DATE, \n"
        "\trequested_return_end DATE, \n"
        "\tPRIMARY KEY (run_id), \n"
        "\tCONSTRAINT ck_cashflow_reconciliation_runs_status_fields CHECK ((status = 'previewed' AND applied_at IS NULL AND applied_mutation_count = 0) OR (status = 'applied' AND approved_at IS NOT NULL AND applied_at IS NOT NULL AND applied_at >= approved_at AND applied_mutation_count = planned_mutation_count)), \n"
        "\tCONSTRAINT ck_cashflow_reconciliation_runs_counts CHECK (affected_account_count >= 0 AND source_event_count >= 0 AND planned_mutation_count >= 0 AND applied_mutation_count >= 0 AND applied_mutation_count <= planned_mutation_count), \n"
        "\tCONSTRAINT ck_cashflow_reconciliation_runs_plan_digest_length CHECK (length(plan_digest) = 64), \n"
        "\tCONSTRAINT ck_cashflow_reconciliation_runs_status CHECK (status IN ('previewed', 'applied')), \n"
        "\tCONSTRAINT ck_cashflow_reconciliation_runs_manifest_sha256_length CHECK (length(manifest_set_sha256) = 64), \n"
        "\tCONSTRAINT ck_cashflow_reconciliation_runs_id_length CHECK (length(run_id) = 64), \n"
        "\tCONSTRAINT ck_cashflow_reconciliation_runs_date_order CHECK (affected_start <= affected_end), \n"
        "\tCONSTRAINT ck_cashflow_reconciliation_runs_requested_return_window CHECK ((requested_return_start IS NULL AND requested_return_end IS NULL) OR (requested_return_start IS NOT NULL AND requested_return_end IS NOT NULL AND requested_return_start < requested_return_end)), \n"
        "\tUNIQUE (plan_digest)\n"
        ")"
    ),
    "CREATE INDEX ix_cashflow_reconciliation_runs_status_created ON cashflow_reconciliation_runs (status, created_at)",
    (
        "CREATE TABLE account_valuation_observations (\n"
        "\tvaluation_observation_id INTEGER NOT NULL, \n"
        "\tobservation_key VARCHAR(64) NOT NULL, \n"
        "\taccount_id INTEGER NOT NULL, \n"
        "\tas_of_date DATE NOT NULL, \n"
        "\tas_of_at DATETIME, \n"
        "\ttotal_value NUMERIC(20, 6) NOT NULL, \n"
        "\tcash_value NUMERIC(20, 6), \n"
        "\tcurrency VARCHAR(3) NOT NULL, \n"
        "\tsource_kind VARCHAR(32) NOT NULL, \n"
        "\tsource_provider VARCHAR(64) NOT NULL, \n"
        "\tsource_reference VARCHAR(512) NOT NULL, \n"
        "\tsource_record_id VARCHAR(512), \n"
        "\tsource_payload_sha256 VARCHAR(64), \n"
        "\tnormalization_version VARCHAR(16) DEFAULT '1' NOT NULL, \n"
        "\tfetched_at DATETIME NOT NULL, \n"
        "\tis_complete BOOLEAN NOT NULL, \n"
        "\tis_empty BOOLEAN NOT NULL, \n"
        "\tcreated_at DATETIME DEFAULT CURRENT_TIMESTAMP NOT NULL, \n"
        "\tPRIMARY KEY (valuation_observation_id), \n"
        "\tCONSTRAINT ck_account_valuation_observations_key_length CHECK (length(observation_key) = 64), \n"
        "\tCONSTRAINT ck_account_valuation_observations_source_kind CHECK (source_kind IN ('provider_api', 'brokerage_statement', 'provider_export')), \n"
        "\tCONSTRAINT ck_account_valuation_observations_currency_length CHECK (length(currency) = 3), \n"
        "\tCONSTRAINT ck_account_valuation_observations_source_locator_present CHECK (length(source_provider) > 0 AND length(source_reference) > 0), \n"
        "\tCONSTRAINT ck_account_valuation_observations_source_identity CHECK (source_record_id IS NOT NULL OR source_payload_sha256 IS NOT NULL), \n"
        "\tCONSTRAINT ck_account_valuation_observations_payload_sha256_length CHECK (source_payload_sha256 IS NULL OR length(source_payload_sha256) = 64), \n"
        "\tCONSTRAINT ck_account_valuation_observations_empty_zero CHECK (is_empty = 0 OR (is_complete = 1 AND total_value = 0 AND (cash_value IS NULL OR cash_value = 0))), \n"
        "\tFOREIGN KEY(account_id) REFERENCES accounts (account_id) ON DELETE CASCADE, \n"
        "\tUNIQUE (observation_key)\n"
        ")"
    ),
    "CREATE INDEX ix_account_valuation_observations_account_date ON account_valuation_observations (account_id, as_of_date)",
    (
        "CREATE TABLE \"cashflow_source_attestations\" (\n"
        "\tattestation_id INTEGER NOT NULL, \n"
        "\tattestation_key VARCHAR(64) NOT NULL, \n"
        "\taccount_id INTEGER NOT NULL, \n"
        "\tcoverage_start DATE NOT NULL, \n"
        "\tcoverage_end DATE NOT NULL, \n"
        "\tsource_type VARCHAR(32) NOT NULL, \n"
        "\tsource_reference VARCHAR(512) NOT NULL, \n"
        "\tsource_sha256 VARCHAR(64) NOT NULL, \n"
        "\tcaptured_at DATETIME NOT NULL, \n"
        "\tapproved_at DATETIME, \n"
        "\tmethodology_version VARCHAR(16) NOT NULL, \n"
        "\tcreated_at DATETIME DEFAULT (CURRENT_TIMESTAMP) NOT NULL, \n"
        "\tsuperseded_at DATETIME, \n"
        "\tsuperseded_by_attestation_id INTEGER, \n"
        "\taccount_identity_sha256 VARCHAR(64), \n"
        "\taccount_mapping_basis VARCHAR(32), \n"
        "\taccount_mapping_confidence VARCHAR(16), \n"
        "\tsource_format VARCHAR(64), \n"
        "\tparser_version VARCHAR(32), \n"
        "\tsource_timezone VARCHAR(64), \n"
        "\tsource_row_count INTEGER, \n"
        "\tcashflow_candidate_count INTEGER, \n"
        "\tsource_event_set_sha256 VARCHAR(64), \n"
        "\tmanifest_sha256 VARCHAR(64), \n"
        "\tbroker_archive_coverage VARCHAR(32), \n"
        "\tPRIMARY KEY (attestation_id), \n"
        "\tCONSTRAINT ck_cashflow_source_attestations_candidate_count CHECK (cashflow_candidate_count IS NULL OR cashflow_candidate_count >= 0), \n"
        "\tCONSTRAINT ck_cashflow_source_attestations_candidate_within_rows CHECK (source_row_count IS NULL OR cashflow_candidate_count IS NULL OR cashflow_candidate_count <= source_row_count), \n"
        "\tCONSTRAINT ck_cashflow_source_attestations_mapping_confidence CHECK (account_mapping_confidence IS NULL OR account_mapping_confidence IN ('exact', 'high', 'provisional')), \n"
        "\tCONSTRAINT ck_cashflow_source_attestations_approval_order CHECK (approved_at IS NULL OR approved_at >= captured_at), \n"
        "\tCONSTRAINT ck_cashflow_source_attestations_source_row_count CHECK (source_row_count IS NULL OR source_row_count >= 0), \n"
        "\tCONSTRAINT ck_cashflow_source_attestations_account_sha256_length CHECK (account_identity_sha256 IS NULL OR length(account_identity_sha256) = 64), \n"
        "\tCONSTRAINT ck_cashflow_source_attestations_manifest_sha256_length CHECK (manifest_sha256 IS NULL OR length(manifest_sha256) = 64), \n"
        "\tCONSTRAINT ck_cashflow_source_attestations_provenance_bundle CHECK ((account_identity_sha256 IS NULL AND account_mapping_basis IS NULL AND account_mapping_confidence IS NULL AND source_format IS NULL AND parser_version IS NULL AND source_timezone IS NULL AND source_row_count IS NULL AND cashflow_candidate_count IS NULL AND source_event_set_sha256 IS NULL AND manifest_sha256 IS NULL) OR (account_identity_sha256 IS NOT NULL AND account_mapping_basis IS NOT NULL AND account_mapping_confidence IS NOT NULL AND source_format IS NOT NULL AND parser_version IS NOT NULL AND source_timezone IS NOT NULL AND source_row_count IS NOT NULL AND cashflow_candidate_count IS NOT NULL AND source_event_set_sha256 IS NOT NULL AND manifest_sha256 IS NOT NULL)), \n"
        "\tCONSTRAINT ck_cashflow_source_attestations_date_order CHECK (coverage_start <= coverage_end), \n"
        "\tCONSTRAINT ck_cashflow_source_attestations_mapping_basis CHECK (account_mapping_basis IS NULL OR account_mapping_basis IN ('provider_account_id', 'statement_account_identifier', 'owner_confirmed')), \n"
        "\tCONSTRAINT ck_cashflow_source_attestations_sha256_length CHECK (length(source_sha256) = 64), \n"
        "\tCONSTRAINT ck_cashflow_source_attestations_event_set_sha256_length CHECK (source_event_set_sha256 IS NULL OR length(source_event_set_sha256) = 64), \n"
        "\tCONSTRAINT ck_cashflow_source_attestations_supersession_pair CHECK ((superseded_at IS NULL AND superseded_by_attestation_id IS NULL) OR (superseded_at IS NOT NULL AND superseded_by_attestation_id IS NOT NULL)), \n"
        "\tCONSTRAINT ck_cashflow_source_attestations_source_type CHECK (source_type IN ('brokerage_statement', 'provider_api', 'provider_export', 'owner_reconciliation')), \n"
        "\tCONSTRAINT ck_cashflow_source_attestations_broker_archive_coverage CHECK (broker_archive_coverage IS NULL OR broker_archive_coverage IN ('unasserted', 'provider_asserted')), \n"
        "\tFOREIGN KEY(superseded_by_attestation_id) REFERENCES cashflow_source_attestations (attestation_id) ON DELETE RESTRICT, \n"
        "\tFOREIGN KEY(account_id) REFERENCES accounts (account_id) ON DELETE RESTRICT, \n"
        "\tUNIQUE (attestation_key)\n"
        ")"
    ),
    "CREATE INDEX ix_cashflow_source_attestations_account_dates ON cashflow_source_attestations (account_id, coverage_start, coverage_end)",
    (
        "CREATE TABLE cashflow_source_attestation_event_links (\n"
        "\tattestation_id INTEGER NOT NULL, \n"
        "\tsource_event_id VARCHAR(64) NOT NULL, \n"
        "\tcreated_at DATETIME DEFAULT CURRENT_TIMESTAMP NOT NULL, \n"
        "\tPRIMARY KEY (attestation_id, source_event_id), \n"
        "\tFOREIGN KEY(attestation_id) REFERENCES cashflow_source_attestations (attestation_id) ON DELETE CASCADE, \n"
        "\tFOREIGN KEY(source_event_id) REFERENCES cashflow_source_events (source_event_id) ON DELETE RESTRICT\n"
        ")"
    ),
    "CREATE INDEX ix_cashflow_source_attestation_event_links_event ON cashflow_source_attestation_event_links (source_event_id)",
    (
        "CREATE TABLE provider_transaction_correction_receipts (\n"
        "\trun_id VARCHAR(64) NOT NULL, \n"
        "\tprovider_record_id VARCHAR NOT NULL, \n"
        "\taccount_id INTEGER NOT NULL, \n"
        "\tsource_provider VARCHAR(16) NOT NULL, \n"
        "\tsource_locator_kind VARCHAR(32) NOT NULL, \n"
        "\tchanged_fields_json TEXT NOT NULL, \n"
        "\tbefore_payload_json TEXT NOT NULL, \n"
        "\tafter_payload_json TEXT NOT NULL, \n"
        "\tbefore_payload_sha256 VARCHAR(64) NOT NULL, \n"
        "\tafter_payload_sha256 VARCHAR(64) NOT NULL, \n"
        "\tdelivery_record_set_sha256 VARCHAR(64) NOT NULL, \n"
        "\tdecision_authority VARCHAR(32) NOT NULL, \n"
        "\tbackup_sha256 VARCHAR(64) NOT NULL, \n"
        "\tpreview_sha256 VARCHAR(64) NOT NULL, \n"
        "\tapproved_at DATETIME NOT NULL, \n"
        "\tcreated_at DATETIME DEFAULT CURRENT_TIMESTAMP, \n"
        "\tPRIMARY KEY (run_id, provider_record_id), \n"
        "\tCONSTRAINT ck_provider_tx_correction_receipts_provider CHECK (source_provider IN ('plaid', 'snaptrade')), \n"
        "\tCONSTRAINT ck_provider_tx_correction_receipts_locator_kind CHECK (source_locator_kind = 'provider_record'), \n"
        "\tCONSTRAINT ck_provider_tx_correction_receipts_authority CHECK (decision_authority = 'owner_approved'), \n"
        "\tCONSTRAINT ck_provider_tx_correction_receipts_sha256_lengths CHECK (length(before_payload_sha256) = 64 AND length(after_payload_sha256) = 64 AND length(delivery_record_set_sha256) = 64 AND length(backup_sha256) = 64 AND length(preview_sha256) = 64), \n"
        "\tCONSTRAINT ck_provider_tx_correction_receipts_payloads_present CHECK (length(changed_fields_json) > 2 AND length(before_payload_json) > 2 AND length(after_payload_json) > 2), \n"
        "\tFOREIGN KEY(run_id) REFERENCES cashflow_reconciliation_runs (run_id) ON DELETE RESTRICT, \n"
        "\tFOREIGN KEY(provider_record_id) REFERENCES investment_transactions (plaid_investment_transaction_id) ON DELETE RESTRICT, \n"
        "\tFOREIGN KEY(account_id) REFERENCES accounts (account_id) ON DELETE RESTRICT\n"
        ")"
    ),
    "CREATE INDEX ix_provider_tx_correction_receipts_record ON provider_transaction_correction_receipts (provider_record_id)",
)

_POLICY_WEIGHTS_COLUMNS: tuple[str, ...] = ('ticker', 'weight_bps', 'notes')
_POLICY_WEIGHTS: tuple[tuple[object, ...], ...] = (
    ('QQQ', 6000, 'US large-cap growth (Nasdaq-100)'),
    ('VXUS', 2000, 'International equity ex-US'),
    ('SGOV', 2000, '0–3mo Treasury bills (USD risk-free)'),
)

_HUMAN_CAPITAL_OVERLAP_COLUMNS: tuple[str, ...] = ('ticker', 'bucket', 'weight_pct', 'notes')
_HUMAN_CAPITAL_OVERLAP: tuple[tuple[object, ...], ...] = (
    ('META', 'big_tech_ads', 100, 'employer overlap — full exposure.'),
    ('GOOG', 'big_tech_ads', 100, 'Alphabet — split with ai_infra below; see GOOGL row.'),
    ('MSFT', 'big_tech_ads', 100, 'Microsoft — ads + cloud + AI; treated as 100% Big-Tech bucket here.'),
    ('AAPL', 'big_tech_ads', 100, 'Apple — services/ads exposure.'),
    ('NFLX', 'big_tech_ads', 100, 'Netflix — ads + consumer Internet.'),
    ('SNAP', 'big_tech_ads', 100, 'Snap — ads-funded consumer Internet.'),
    ('PINS', 'big_tech_ads', 100, 'Pinterest — ads-funded consumer Internet.'),
    ('TTD', 'big_tech_ads', 100, 'The Trade Desk — programmatic ads.'),
    ('RDDT', 'big_tech_ads', 100, 'Reddit — ads-funded consumer Internet.'),
    ('APP', 'big_tech_ads', 100, 'AppLovin — mobile ads.'),
    ('ROKU', 'big_tech_ads', 100, 'Roku — connected-TV ads.'),
    ('COIN', 'startup_vc_fintech', 100, 'Crypto exchange — VC-cycle sensitive.'),
    ('AFRM', 'startup_vc_fintech', 100, 'BNPL fintech — ZIRP/VC-cycle sensitive.'),
    ('UPST', 'startup_vc_fintech', 100, 'Consumer-lending fintech.'),
    ('HOOD', 'startup_vc_fintech', 100, 'Retail-broker — VC-era fintech.'),
    ('SOFI', 'startup_vc_fintech', 100, 'Consumer fintech — VC-era.'),
    ('MQ', 'startup_vc_fintech', 100, 'Marqeta — fintech infra.'),
    ('MNDY', 'startup_vc_fintech', 100, 'Monday.com — SaaS for VC-funded startups.'),
    ('DDOG', 'startup_vc_fintech', 100, "Datadog — SaaS observability for VC-funded co's."),
    ('NET', 'startup_vc_fintech', 100, "Cloudflare — infra for VC-funded co's."),
    ('CRWD', 'startup_vc_fintech', 100, "CrowdStrike — security SaaS for VC-funded co's."),
    ('SNOW', 'startup_vc_fintech', 100, 'Snowflake — VC-funded data stack.'),
    ('RBLX', 'startup_vc_fintech', 100, 'Roblox — VC-era gaming platform.'),
    ('GOOGL', 'big_tech_ads', 80, 'Search + YouTube ads; majority of revenue.'),
    ('GOOGL', 'ai_infra', 20, 'Google Cloud + Gemini — AI-infra exposure.'),
    ('AMZN', 'big_tech_ads', 10, 'Sponsored-products ads layer.'),
    ('AMZN', 'cloud', 70, 'AWS — core revenue + margin engine.'),
    ('AMZN', 'retail', 20, 'First-party + 3P marketplace.'),
    ('NVDA', 'ai_infra', 100, 'Pure-play AI accelerator silicon.'),
    ('AVGO', 'ai_infra', 70, 'Custom AI silicon + networking; rest is broader semis.'),
)


def _seed(table: str, columns: tuple[str, ...], rows: tuple[tuple[object, ...], ...]) -> None:
    # Untyped columns bind the stored Python values unchanged.
    target = sa.table(table, *(sa.column(name) for name in columns))
    op.bulk_insert(target, [dict(zip(columns, row, strict=True)) for row in rows])


def upgrade() -> None:
    for statement in _SCHEMA:
        op.execute(sa.text(statement))
    _seed("policy_weights", _POLICY_WEIGHTS_COLUMNS, _POLICY_WEIGHTS)
    _seed("human_capital_overlap", _HUMAN_CAPITAL_OVERLAP_COLUMNS, _HUMAN_CAPITAL_OVERLAP)
    op.execute(
        sa.text(
            "INSERT INTO policy_state (singleton_id, revision, source, as_of, benchmark_status) "
            "VALUES (1, 0, 'migration_0023', CURRENT_TIMESTAMP, 'current')"
        )
    )


def downgrade() -> None:
    raise NotImplementedError(
        "0032 is the frozen baseline of a squashed history; it cannot be downgraded. "
        "Restore a backup instead."
    )

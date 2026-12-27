export interface AccountOut {
  account_id: number;
  name: string;
  official_name: string | null;
  type: string;
  subtype: string | null;
  mask: string | null;
  currency: string;
}

export interface ItemOut {
  item_id: number;
  source: string;
  institution_name: string | null;
  plaid_institution_id: string | null;
  linked_at: string;
  last_refreshed_at: string | null;
  is_data_active: boolean;
  accounts: AccountOut[];
}

export type TaxChoice = "taxable" | "pretax" | "roth" | "hsa";

/** The fields of `GET /api/v1/accounts` that the Accounts page reads. */
export interface V1AccountOut {
  account_id: number;
  institution: string | null;
  name: string;
  included_in_totals: boolean;
  tax_treatment: TaxChoice | "unknown";
  tax_treatment_evidence: string | null;
}

export interface AccountTaxOverrideOut {
  account_id: number;
  tax_treatment: TaxChoice;
  carried_over: boolean;
  survives_relink: boolean;
  notes: string | null;
  updated_at: string;
}

export type CostBasisOverrideSource = "manual" | "inferred_acats" | "inferred_1099";
export type CostBasisSource = "broker_lots" | CostBasisOverrideSource;

export type CostBasisUnreliableReason =
  | "missing_cost_basis"
  | "non_positive_cost_basis"
  | "implausibly_low_cost_basis"
  | "override_quantity_drift"
  | "open_tax_lots_quantity_mismatch"
  | "partial_missing_cost_basis";

export interface CostBasisOverrideOut {
  account_id: number;
  security_id: number;
  account_name: string;
  ticker: string | null;
  security_name: string | null;
  total_cost_basis: string;
  notes: string | null;
  source: CostBasisOverrideSource;
  acquired_at: string | null;
  basis_quantity: string | null;
  as_of_date: string | null;
  updated_at: string;
}

export interface HoldingByAccountOut {
  account_id: number;
  account_name: string;
  quantity: string;
  institution_value: string | null;
  cost_basis: string | null;
  cost_basis_source: CostBasisSource | null;
  cost_basis_unreliable: boolean;
  cost_basis_unreliable_reason: CostBasisUnreliableReason | null;
}

export interface ConsolidatedHoldingOut {
  snapshot_date: string;
  security_id: number;
  ticker: string | null;
  name: string | null;
  total_quantity: string;
  total_value: string | null;
  total_cost_basis: string | null;
  weighted_avg_cost_per_share: string | null;
  unrealized_pnl: string | null;
  accounts: HoldingByAccountOut[];
  currency: string;
  has_unreliable_cost_basis: boolean;
  cost_basis_unreliable_reason: CostBasisUnreliableReason | null;
}

export interface DataQualityFindingOut {
  category: string;
  severity: "info" | "warning" | "error";
  title: string;
  detail: string;
  recommended_action: string | null;
  context: Record<string, string>;
}

export interface DataQualityReportOut {
  generated_at: string;
  findings: DataQualityFindingOut[];
  summary_counts: Record<string, number>;
}

export interface PolicyWeightOut {
  ticker: string;
  weight_pct: string;
  notes: string | null;
  updated_at: string;
}

export interface PolicyOut {
  weights: PolicyWeightOut[];
  total_pct: string;
  is_balanced: boolean;
  revision: number;
  source: string;
  as_of: string;
  recomputation: {
    status: "current" | "required";
    policy_revision: number;
    reason: "policy_weights_changed" | null;
  };
  receipt: {
    receipt_id: string;
    idempotency_key: string;
    outcome: "applied" | "unchanged";
    recorded_at: string;
  } | null;
}

export interface PolicyWeightIn {
  ticker: string;
  weight_pct: number;
  notes?: string | null;
}

export interface PolicyReplaceIn {
  weights: PolicyWeightIn[];
  expected_revision: number;
  idempotency_key: string;
  source: "portfolio_tracker_ui";
  as_of: string;
}

export type TxClassification = "external_in" | "external_out" | "internal";

export interface InvestmentTransactionOut {
  plaid_investment_transaction_id: string;
  account_id: number;
  account_name: string;
  security_id: number | null;
  ticker: string | null;
  date: string;
  name: string | null;
  quantity: string;
  amount: string;
  price: string | null;
  fees: string | null;
  type: string;
  subtype: string | null;
  currency: string;
  override_classification: TxClassification | null;
  effective_classification: TxClassification | null;
}

export interface TransactionOverrideIn {
  plaid_investment_transaction_id: string;
  classification: TxClassification;
  notes?: string | null;
}

export interface TransactionOverrideOut {
  plaid_investment_transaction_id: string;
  classification: TxClassification;
  notes: string | null;
  updated_at: string;
  tx_date: string | null;
  tx_type: string | null;
  tx_subtype: string | null;
  tx_amount: string | null;
  account_name: string | null;
  ticker: string | null;
}

export interface LinkTokenOut {
  link_token: string;
}

export interface ExchangePublicTokenOut {
  item_id: number;
  accounts_linked: number;
}

// Positioning (Holdings positioning section)

export interface PositioningBucketOut {
  label: string;
  value: string;
  weight_pct: string;
  count: number;
}

export interface ConcentrationOut {
  num_positions: number;
  top1_weight_pct: string | null;
  top5_weight_pct: string | null;
  top10_weight_pct: string | null;
  hhi: number | null;
  effective_holdings: number | null;
}

export interface PositionCorrelationRow {
  security_id: number;
  ticker: string | null;
  name: string | null;
  value: string;
  weight_pct: string;
  sample_size: number;
  correlation_spy: number | null;
  beta_spy: number | null;
  correlation_qqq: number | null;
  beta_qqq: number | null;
  correlation_policy: number | null;
  beta_policy: number | null;
}

export interface PositioningOut {
  snapshot_date: string;
  start_date: string;
  end_date: string;
  total_value: string;
  by_asset_type: PositioningBucketOut[];
  by_sector: PositioningBucketOut[];
  by_region: PositioningBucketOut[];
  by_account_type: PositioningBucketOut[];
  concentration: ConcentrationOut;
  correlations: PositionCorrelationRow[];
  weighted_avg_correlation_spy: number | null;
  has_policy: boolean;
  notes: string[];
}

export interface SecurityClassificationOut {
  security_id: number;
  ticker: string | null;
  security_name: string | null;
  sector: string | null;
  region: string | null;
  source: string;
  notes: string | null;
  updated_at: string;
}

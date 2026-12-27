import type {
  AccountTaxOverrideOut,
  ConsolidatedHoldingOut,
  CostBasisOverrideOut,
  DataQualityReportOut,
  ExchangePublicTokenOut,
  InvestmentTransactionOut,
  ItemOut,
  LinkTokenOut,
  PolicyOut,
  PolicyReplaceIn,
  PositioningOut,
  SecurityClassificationOut,
  TaxChoice,
  TransactionOverrideIn,
  TransactionOverrideOut,
  V1AccountOut,
} from "@/types";

async function request<T>(path: string, init?: RequestInit): Promise<T> {
  const response = await fetch(path, {
    ...init,
    headers: {
      "Content-Type": "application/json",
      ...(init?.headers ?? {}),
    },
  });
  if (!response.ok) {
    const text = await response.text();
    throw new Error(`${response.status} ${response.statusText}: ${text}`);
  }
  if (response.status === 204) {
    return undefined as T;
  }
  return (await response.json()) as T;
}

export const api = {
  createLinkToken: (profile: "primary" | "spouse" = "primary"): Promise<LinkTokenOut> =>
    request(`/api/plaid/link-token?profile=${profile}`, { method: "POST" }),

  exchangePublicToken: (input: {
    public_token: string;
    institution_id?: string | null;
    institution_name?: string | null;
  }): Promise<ExchangePublicTokenOut> =>
    request("/api/plaid/exchange-token", {
      method: "POST",
      body: JSON.stringify(input),
    }),

  listItems: (options?: { signal?: AbortSignal }): Promise<ItemOut[]> =>
    request("/api/plaid/items", { signal: options?.signal }),

  unlinkItem: (itemId: number): Promise<void> =>
    request(`/api/plaid/items/${itemId}`, { method: "DELETE" }),

  setItemDataActive: (itemId: number, isActive: boolean): Promise<ItemOut> =>
    request(`/api/plaid/items/${itemId}/data-active`, {
      method: "PATCH",
      body: JSON.stringify({ is_data_active: isActive }),
    }),

  latestHoldings: (options?: {
    signal?: AbortSignal;
  }): Promise<ConsolidatedHoldingOut[]> =>
    request("/api/portfolio/holdings", { signal: options?.signal }),

  positioning: (
    params?: {
      startDate?: string;
      endDate?: string;
    },
    options?: { signal?: AbortSignal },
  ): Promise<PositioningOut> => {
    const search = new URLSearchParams();
    if (params?.startDate) search.set("start_date", params.startDate);
    if (params?.endDate) search.set("end_date", params.endDate);
    const qs = search.toString();
    return request(`/api/portfolio/positioning${qs ? `?${qs}` : ""}`, {
      signal: options?.signal,
    });
  },

  setSecurityClassification: (input: {
    security_id: number;
    sector?: string | null;
    region?: string | null;
    notes?: string | null;
  }): Promise<SecurityClassificationOut> =>
    request("/api/overrides/security-classification", {
      method: "PUT",
      body: JSON.stringify(input),
    }),

  deleteSecurityClassification: (securityId: number): Promise<void> =>
    request(`/api/overrides/security-classification/${securityId}`, {
      method: "DELETE",
    }),

  dataQuality: (options?: { signal?: AbortSignal }): Promise<DataQualityReportOut> =>
    request("/api/portfolio/data-quality", { signal: options?.signal }),

  getPolicy: (options?: { signal?: AbortSignal }): Promise<PolicyOut> =>
    request("/api/policy", { signal: options?.signal }),

  putPolicy: (input: PolicyReplaceIn): Promise<PolicyOut> =>
    request("/api/policy", {
      method: "PUT",
      headers: { "X-Portfolio-Write-Intent": "replace-policy" },
      body: JSON.stringify(input),
    }),

  listCostBasisOverrides: (options?: {
    signal?: AbortSignal;
  }): Promise<CostBasisOverrideOut[]> =>
    request("/api/overrides/cost-basis", { signal: options?.signal }),

  // The server replaces the whole override: a field left out is cleared, except
  // basis_quantity and as_of_date, which it fills from the latest snapshot.
  setCostBasisOverride: (input: {
    account_id: number;
    security_id: number;
    total_cost_basis: string;
    notes?: string | null;
    acquired_at?: string | null;
    basis_quantity?: string | null;
    as_of_date?: string | null;
  }): Promise<CostBasisOverrideOut> =>
    request("/api/overrides/cost-basis", {
      method: "PUT",
      body: JSON.stringify(input),
    }),

  deleteCostBasisOverride: (
    accountId: number,
    securityId: number,
  ): Promise<void> =>
    request(`/api/overrides/cost-basis/${accountId}/${securityId}`, {
      method: "DELETE",
    }),

  listV1Accounts: (options?: {
    signal?: AbortSignal;
  }): Promise<{ accounts: V1AccountOut[] }> =>
    request("/api/v1/accounts", { signal: options?.signal }),

  listTaxOverrides: (options?: {
    signal?: AbortSignal;
  }): Promise<AccountTaxOverrideOut[]> =>
    request("/api/overrides/tax-treatment", { signal: options?.signal }),

  setTaxOverride: (input: {
    account_id: number;
    tax_treatment: TaxChoice;
  }): Promise<AccountTaxOverrideOut> =>
    request("/api/overrides/tax-treatment", {
      method: "PUT",
      body: JSON.stringify(input),
    }),

  deleteTaxOverride: (accountId: number): Promise<void> =>
    request(`/api/overrides/tax-treatment/${accountId}`, { method: "DELETE" }),

  setTickerOverride: (input: {
    security_id: number;
    ticker: string;
    notes?: string | null;
  }): Promise<unknown> =>
    request("/api/overrides/ticker", {
      method: "PUT",
      body: JSON.stringify(input),
    }),

  setTransactionOverride: (
    input: TransactionOverrideIn,
  ): Promise<TransactionOverrideOut> =>
    request("/api/overrides/transactions", {
      method: "PUT",
      body: JSON.stringify(input),
    }),

  setTransactionOverridesBulk: (
    items: TransactionOverrideIn[],
  ): Promise<TransactionOverrideOut[]> =>
    request("/api/overrides/transactions/bulk", {
      method: "PUT",
      body: JSON.stringify({ items }),
    }),

  deleteTransactionOverride: (
    plaidInvestmentTransactionId: string,
  ): Promise<void> =>
    request(
      `/api/overrides/transactions/${encodeURIComponent(plaidInvestmentTransactionId)}`,
      { method: "DELETE" },
    ),

  transactions: (
    params?: {
      startDate?: string;
      endDate?: string;
      limit?: number;
    },
    options?: { signal?: AbortSignal },
  ): Promise<InvestmentTransactionOut[]> => {
    const search = new URLSearchParams();
    if (params?.startDate) search.set("start_date", params.startDate);
    if (params?.endDate) search.set("end_date", params.endDate);
    if (params?.limit) search.set("limit", String(params.limit));
    const qs = search.toString();
    return request(`/api/portfolio/transactions${qs ? `?${qs}` : ""}`, {
      signal: options?.signal,
    });
  },

  // SnapTrade
  snaptradeStatus: (options?: {
    signal?: AbortSignal;
  }): Promise<{ configured: boolean }> =>
    request("/api/snaptrade/status", { signal: options?.signal }),

  snaptradePortalUrl: (
    profile: "primary" | "spouse" = "primary",
  ): Promise<{ url: string }> =>
    request(`/api/snaptrade/connection-portal-url?profile=${profile}`, { method: "POST" }),

  snaptradeSync: (
    profile: "primary" | "spouse" = "primary",
  ): Promise<{
    profile: string;
    items_synced: number;
    accounts_synced: number;
    holdings_written: number;
    transactions_written: number;
  }> => request(`/api/snaptrade/sync?profile=${profile}`, { method: "POST" }),
};

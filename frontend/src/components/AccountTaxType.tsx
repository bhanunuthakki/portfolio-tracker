import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { useState } from "react";

import { api } from "@/api/client";
import { Pill, WarningBanner } from "@/components/ui";
import type { AccountTaxOverrideOut, TaxChoice, V1AccountOut } from "@/types";

const TAX_LABELS: Record<TaxChoice, string> = {
  taxable: "Taxable",
  pretax: "Pretax",
  roth: "Roth",
  hsa: "HSA",
};
const CHOICES = Object.keys(TAX_LABELS) as TaxChoice[];

function taxLabel(treatment: string): string {
  return TAX_LABELS[treatment as TaxChoice] ?? "Unknown";
}

function sourceLabel(
  account: V1AccountOut,
  choice: AccountTaxOverrideOut | undefined,
): string {
  const field = account.tax_treatment_evidence?.split(":", 1)[0];
  if (field === "owner_choice") {
    if (choice?.carried_over) return "Set by you on an earlier link";
    return choice && !choice.survives_relink
      ? "Set by you. Set it again after a relink"
      : "Set by you";
  }
  if (account.tax_treatment === "unknown") return "Not recognized";
  return field === "name" ? "From the account name" : "From the provider";
}

/** Tax type of every account, as the v1 API reports it, plus the owner's choices. */
export function useAccountTaxTypes() {
  const accounts = useQuery({
    queryKey: ["v1-accounts"],
    queryFn: ({ signal }) => api.listV1Accounts({ signal }),
  });
  const choices = useQuery({
    queryKey: ["tax-overrides"],
    queryFn: ({ signal }) => api.listTaxOverrides({ signal }),
  });
  return {
    byId: new Map(accounts.data?.accounts.map((a) => [a.account_id, a])),
    choiceById: new Map(choices.data?.map((c) => [c.account_id, c])),
    unknown: (accounts.data?.accounts ?? []).filter(
      (a) => a.included_in_totals && a.tax_treatment === "unknown",
    ),
    isLoading: accounts.isLoading || choices.isLoading,
    error: accounts.error ?? choices.error,
  };
}

export function UnknownTaxTypeBanner({
  accounts,
}: {
  accounts: V1AccountOut[];
}): JSX.Element | null {
  if (accounts.length === 0) return null;
  return (
    <WarningBanner
      title={`${accounts.length} ${accounts.length === 1 ? "account needs" : "accounts need"} a tax type`}
    >
      Set it below for{" "}
      {accounts
        .map((a) => [a.institution, a.name].filter(Boolean).join(" "))
        .join(", ")}
      . Plans that use these balances cannot place an account with an unknown tax
      type.
    </WarningBanner>
  );
}

export function AccountTaxType({
  account,
  choice,
}: {
  account: V1AccountOut;
  choice: AccountTaxOverrideOut | undefined;
}): JSX.Element {
  const queryClient = useQueryClient();
  const saved = choice?.tax_treatment ?? "";
  const [draft, setDraft] = useState<string | null>(null);
  const selected = draft ?? saved;
  const unknown = account.tax_treatment === "unknown";

  const save = useMutation({
    mutationFn: async (value: string): Promise<void> => {
      if (value === "") await api.deleteTaxOverride(account.account_id);
      else
        await api.setTaxOverride({
          account_id: account.account_id,
          tax_treatment: value as TaxChoice,
        });
    },
    onSuccess: async () => {
      await Promise.all(
        [["v1-accounts"], ["tax-overrides"], ["positioning"], ["data-quality"]].map(
          (queryKey) => queryClient.invalidateQueries({ queryKey }),
        ),
      );
      setDraft(null);
    },
  });

  return (
    <div className="mt-2 border-t border-hairline pt-2">
      <div className="flex flex-wrap items-center gap-2">
        <Pill tone={unknown ? "warn" : "neutral"}>
          {unknown ? "Tax type unknown" : taxLabel(account.tax_treatment)}
        </Pill>
        <span className="text-xs text-muted">{sourceLabel(account, choice)}</span>
      </div>
      <div className="mt-2 flex flex-wrap items-center gap-2">
        <select
          aria-label={`Tax type for ${account.name}`}
          value={selected}
          disabled={save.isPending}
          onChange={(event) => setDraft(event.target.value)}
          className="rounded-md border border-line-strong bg-surface px-2 py-1 text-xs text-ink-soft"
        >
          <option value="">{choice ? "Clear my choice" : "Automatic"}</option>
          {CHOICES.map((value) => (
            <option key={value} value={value}>
              {TAX_LABELS[value]}
            </option>
          ))}
        </select>
        {selected !== saved && (
          <>
            <button
              type="button"
              disabled={save.isPending}
              onClick={() => save.mutate(selected)}
              className="rounded-md bg-ink px-2 py-1 text-xs font-medium text-canvas transition-colors hover:bg-ink-soft disabled:opacity-50"
            >
              {save.isPending ? "Saving…" : "Save"}
            </button>
            <button
              type="button"
              disabled={save.isPending}
              onClick={() => {
                setDraft(null);
                save.reset();
              }}
              className="text-xs text-muted hover:text-ink"
            >
              Cancel
            </button>
          </>
        )}
      </div>
      {save.isError && (
        <p role="alert" className="mt-1 text-xs text-loss-strong">
          Not saved. {save.error.message}
        </p>
      )}
    </div>
  );
}

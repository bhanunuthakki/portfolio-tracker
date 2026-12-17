# Definitions

**Scope:** project
**Owner:** portfolio-tracker
**Inherits:** none

Canonical domain vocabulary. Use these terms verbatim in code (variables,
functions, types, columns), comments, commit messages, and conversation.
Seeded with the **positioning** vocabulary; extend as other areas are
standardized.

## Positioning

- **Positioning** — the breakdown of the *current* book (latest snapshot of
  active accounts) along several axes: asset type, sector, region, account
  tax-treatment, concentration, and per-ticker correlation. Surfaced as a
  section on the Holdings page. Always value-weighted by current market value.

- **Asset type** — coarse instrument class of a security, derived from the
  broker `type` code plus the cash-equivalent flag. Canonical values:
  `Stock`, `ETF`, `Mutual fund`, `Crypto`, `Cash`, `Other`. ADRs are `Stock`.
  Money-market funds (flagged cash-equivalent) are `Cash`.

- **Sector** — GICS-style sector for an individual equity (e.g. `Technology`).
  Funds have no single sector and are bucketed as **`ETF/Fund`**; crypto as
  `Crypto`; cash as `Cash`; an unclassified equity as `Unclassified`.

- **Region** — coarse geographic cut. Canonical values: `US`, `International`,
  `Global`, `Unknown`. For a stock, it is derived from the classified country
  (`United States` ⇒ `US`). For a fund, it is the geography of the fund's stated
  mandate or benchmark, not the fund's domicile: `US` when the mandate is limited
  to the United States, `International` when it excludes the United States, and
  `Global` when it spans both. A fund has no automatic Region; only a `manual`
  Classification backed by the fund's own documents sets it, and `Unknown`
  remains when that evidence does not settle the geography.

- **Tax treatment** — an account's tax location. Canonical values: `Taxable`,
  `Retirement / tax-advantaged` (IRA / 401(k) / Roth / HSA / 529 / …),
  `Unknown`. Collapsed from the detailed five-way value below; it has no rules
  of its own. A known shelter that the five values cannot name (529) still counts
  as tax-advantaged here.

- **Classification (security)** — the cached `(sector, region)` for a security,
  stored in `security_classifications`. **Source** is `auto` (yfinance
  enrichment) or `manual` (user override); the enrichment job never overwrites
  a `manual` row.

- **Concentration** — how concentrated the book is across consolidated-by-
  security positions: top-N weight (`top1`/`top5`/`top10`), position count,
  **HHI** (Herfindahl-Hirschman Index, Σ of squared percent weights, 0–10000),
  and **effective holdings** (`1 / Σ(weight_fraction²)` — "behaves like ~N
  equally-weighted positions").

- **Correlation / beta (per ticker)** — a security's daily-return correlation
  and beta to a benchmark (`SPY`, `QQQ`, or the policy mix) over the window,
  via the OLS routine in `services/beta.py`. Cash is excluded.

## Portfolio Data Service

- **Portfolio Data Service** — the backend-first operating mode of Portfolio
  Tracker. It owns linked-account ingestion, normalized portfolio records,
  source-data corrections, provenance, freshness, and deterministic portfolio
  calculations exposed through the versioned `/api/v1` HTTP contract consumed
  by `earnings-summary` and `wealthplan`. It does not own research, valuation,
  portfolio judgment, recommendations, or the Owner Decision journal.

- **Tax treatment (detailed, v1 API)** — the five-way account tax location the
  `/api/v1` contract preserves distinctly: `taxable`, `pretax`, `roth`, `hsa`,
  `unknown` (field `tax_treatment`, with `tax_treatment_evidence` and
  `tax_treatment_confidence`). Refines the coarse Positioning **Tax
  treatment** above (which may still group `Retirement / tax-advantaged` for
  display); consumers requiring Roth/HSA distinction (wealthplan tax buckets)
  must use the detailed field, never account-name inference. The rules are in
  `services/tax_treatment.py`. The owner's choice on the Accounts page wins over
  them, with `owner_choice:` evidence, and is found again after a relink by
  institution and account number (`services/account_tax.py`). Data quality
  reports `tax_choice_contradicted` when it differs from an explicit provider
  subtype.

- **Canonical account** — the API-owned reconciliation of duplicate provider
  representations of one real account. Every v1 account carries
  `canonical_account_id`, `included_in_totals`, and `exclusion_reason`
  (`duplicate_of_canonical` / `inactive` / `operator_excluded`); consumers
  never deduplicate by comparing balances.

## Source Event

**Definition.** An immutable observation of one exact record in an authoritative
cash-flow source, identified by the source document or provider record, its
stable locator, and a content digest. A Source event preserves what the source
said; it does not decide whether the movement is external, internal, duplicated,
or usable in a return calculation.
**Lives in.** `cashflow_source_events`, linked to
`cashflow_source_attestations`.
**Not to be confused with.** An `investment_transactions` row is the normalized
economic record; a Reconciliation decision interprets and links the Source
event.

## Reconciliation Decision

**Definition.** An append-only, attributable resolution of one Source event. It
records the normalized transaction target, external-flow classification,
effective date and date basis, authority, confidence, assumptions, methodology,
approval, and supersession history. Exactly one non-superseded decision may
exist for a Source event.
**Lives in.** `cashflow_reconciliation_decisions` and the apply receipt in
`cashflow_reconciliation_runs`.
**Not to be confused with.** A Transaction override is a legacy mutable
classification input; it is not a complete provenance or decision history.

## Provider Classification Rule

**Definition.** A deterministic rule that closes one current, provider-authored
`unresolved` Reconciliation decision when the stored evidence allows exactly one
economic reading: a zero-amount, zero-quantity row moves nothing; a transfer
described exactly as "contribution" with a positive amount is an external
inflow; an in-kind ACATS leg with an equal opposite leg in another account of
the same return universe is internal. A rule never overrides an owner or
statement decision and never invents an amount. The flow ledger fails closed
(`provenance_rule_resolution_mismatch`) when its treatment of the record
differs from the rule. A return that relies on a rule carries
`provider_classification_rule_resolved` in its certification reasons.
**Lives in.** `services/provider_decision_rules.py`, consumed by the
external-flow ledger and source-coverage assessment.
**Not to be confused with.** A Reconciliation decision. The rule is computed at
read time; the stored provider decision stays `unresolved` and unchanged.

## Zero-Value Flow-Through Account

**Definition.** An owner-ruled account that receives external contributions and
holds no value at end of day, because the contributions sweep to sibling
accounts in the same return universe. Its flows stay in the Effective external
flow set; it is valued at zero instead of blocking every date as an account with
missing holdings. The ruling verifies itself for each window: a missing account,
a different institution, a nonzero holding snapshot, or a nonzero account
valuation contradicts it, and then the ruling does not apply and data quality
reports `owner_ruling_contradicted`.
**Lives in.** `services/owner_rulings.py`.
**Not to be confused with.** An inactive or excluded account. A flow-through
account stays in the account universe.

## Effective External Flow

**Definition.** The single deduplicated cash movement into or out of the tracked
portfolio that is eligible for Modified-Dietz weighting after current approved
Reconciliation decisions, transaction authority, account-universe scope, and
supersession are applied. It is a derived projection, not a second persisted
economic record.
**Lives in.** The canonical external-flow ledger consumed by performance and
benchmark calculations.
**Not to be confused with.** A Source event may be corroborating, duplicated,
internal, excluded, or unresolved and therefore need not become an Effective
external flow.

## Market Day

**Definition.** The calendar day whose end-of-day state a stored value holds. A
weekend or market holiday is its own market day, valued at the last session's
close. A provider capture at or after 16:00 New York holds that date; an earlier
capture holds the previous calendar date. A statement or export total holds its
`as_of_date`. A holdings snapshot labelled L holds L-1, unless the account's last
capture on L came after L's close; then it holds L. When several captures of one
account hold the same market day, the latest one that was not taken during a US
session is used, and an in-session capture only when there is no other. Two
labels that hold one market day are never summed: the later label is used.
**Lives in.** `services/market_day.py`, used by every return calculation and by
the `portfolio_values_daily` cache.
**Not to be confused with.** A snapshot label (`snapshot_date`), which is the
host's calendar date at capture time. The 05:00 Pacific capture labelled Tuesday
holds Monday's close. Raw snapshot endpoints still report labels.

## Portfolio Value Basis

**Definition.** The single per-account daily ledger (`AccountDay`) produced by
`services/account_ledger.py` for every active account and market day. Each
`AccountDay` carries split-normalized positions and market values, USD cash,
total value, valuation method (`snapshot`, `carried`, `rebuilt`, or
`statement`), `error_usd`, and structured `LedgerFault` entries naming the
account, dates, cause, and dollar size. Each equity holding is valued at
split-normalized quantity x the eligible official close of its market day,
keeping the broker's value when a close-based value falls outside 0.67-1.5x the
broker's. Option quantities are normalized to underlying share units and checked
against broker fill direction. A SnapTrade account's cash is the `cash_value` of
the capture that wrote its holdings rows (replacing cash-equivalent rows), or
carried through recorded transactions from the account's nearest settled cash
capture; Plaid's `cash_value` is buying power and is never used. Every return,
risk, attribution, weekly-value, benchmark-estimate, and daily cache calculation
reads this ledger.
**Lives in.** `services/account_ledger.py`.
**Not to be confused with.** Separate per-endpoint valuation paths or legacy
cached `portfolio_values_daily` rows.

## Account History Rebuild

**Definition.** How `services/account_ledger.py` constructs `AccountDay` when an
account has no direct holding snapshot on a market day, using only that
account's own records. In priority order: (a) `snapshot` — the account's own
holding snapshot (or provider API total for a total-only account); (b) `carried`
— a missing interior gap day or unrefreshed trailing day walked through the
account's recorded transactions (carrying the discrepancy or unrefreshed balance
in `error_usd`), a SnapTrade snapshot whose cash is carried from a settled cash
capture, or a total-only account interpolated between surrounding statements;
(c) `rebuilt` — a day before the account's first snapshot walked backward from
that snapshot through its own transactions (checked against any complete broker
statement on a rebuilt day); (d) `statement` — a complete broker statement or
export total on a total-only account. Every account window also computes one
conservation bridge (`delta_value = price_gain + income + external_flows +
residual`). A window publishes when no account is unbounded and total
`error_usd < 0.001 * assets_usd` (0.1% of portfolio assets), surfacing small
faults in `notes`; larger faults withhold the result with
`error_budget_exceeded` and name the account, dates, and dollar amount.
Stored provider rows (`holdings_snapshots`, `investment_transactions`,
`account_valuation_observations`) are never mutated; query-time normalizations
of provider quirks in `services/account_ledger.py` are recorded on
`AccountLedger.adjustments`, and any future unmodeled provider drift surfaces
automatically in the per-account conservation residual.
**Lives in.** `services/account_ledger.py`.
**Not to be confused with.** A portfolio-wide backcast from one anchor date or
binary yes/no attestation gates. Each account walks only from its own records,
and source-coverage attestations remain supporting metadata rather than a hard
blocker.

## Reconstruction Certification

**Definition.** The fail-closed determination that a requested return window has
supported opening and ending boundaries, a dated account universe, complete
source-event dispositions, an Effective external flow set, required prices, and
a reproducible calculation receipt. Certification describes evidence sufficiency;
it is not the return value itself.
**Lives in.** Portfolio performance prerequisite assessment and its equation
receipt.
**Not to be confused with.** A mathematically balanced equation or an approved
source date range alone does not certify the underlying reconstruction.

## Canonical Portfolio Return

**Definition.** The whole-portfolio result produced only by
`performance.modified_dietz` methodology version `4` over an explicit
`(start_date, end_date]` window, the dated account universe, the canonical
Effective external flow ledger, and cash-flow-matched benchmark books. For a
"latest" lookback, `end_date` is first resolved to the latest complete broker
observation and the requested 90-, 180-, 365-, or 730-day opening date is then
calculated from that returned date. Identical explicit parameters against an
unchanged database must produce the same `series` and, when available, the same
input-derived `equation_receipt.calculation_id`.
**Lives in.** `services/performance.py` and
`GET /api/v1/analytics/performance`; the versioned API is the canonical fetch
for application consumers and agent answers.
**Not to be confused with.** An offline estimate, a current-holdings backcast,
position-level alpha, or an unversioned verbal calculation. If the endpoint
returns `calculation_status=unavailable`, consumers preserve that result and
its reason codes rather than substituting another number as the Canonical
portfolio return. A separately disclosed estimate remains an estimate.

## Benchmark Comparison Estimate

**Definition.** A separately labeled, banded comparison of the portfolio with any
stored benchmark over a lookback window, produced by
`benchmark_comparison.estimate` methodology version `2`. It uses the retained
value history (the `weekly-values` bases at daily resolution), the canonical
Effective external flow ledger, and stored benchmark total-return closes. It
treats a derived share transfer as internal when an equal opposite leg exists in
another valued account. Its band is the minimum and maximum over named
scenarios: each available opening and ending basis and, for a modeled opening, a
proportional error per 180 days before the earliest observed full book. The band
is not a statistical confidence interval.
**Lives in.** `services/benchmark_estimate.py` and
`GET /api/v1/analytics/benchmark-estimate`.
**Not to be confused with.** The Canonical portfolio return. Each window reports
the canonical calculation status next to the estimate; a consumer presents the
estimate as an estimate even when its central value agrees.

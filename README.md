# Portfolio Tracker

Self-hosted, single-user portfolio data service. Aggregates holdings and
transactions from Plaid + SnapTrade, snapshots them daily, computes risk and
return metrics against multiple benchmarks, and serves them through a versioned
`/api/v1` contract (`docs/api/v1-overview.md`).

It is headless: there is no UI in this repository. Other applications and agents
read `/api/v1`; see `docs/api/agent-adapter.md` and `docs/api/adhoc-views.md`.

Runs entirely on localhost. No multi-tenant auth, no cloud dependencies except
your aggregator(s) and yfinance.

All numbers in checked-in fixtures and examples are synthetic. They are for
development and contract tests only, not investment advice or any person's
portfolio.

> **Anonymized public template.** This repository is scrubbed of personal data
> — no names, addresses, account numbers, balances, holdings, or tax records,
> in either the current tree or its git history (history was rewritten to
> purge it). All portfolio-specific data and one-off scripts live locally
> (gitignored); the repo ships a generic template instead (`.env.example`). See
> **Privacy — what stays local** below. If you fork it, keep it that way —
> never commit PII.

## What it does

**Aggregation**
- Plaid for most US brokerages, SnapTrade for the ones Plaid handles poorly
  (Fidelity especially). Both data paths are normalized into the same
  tables.
- Per-Item `is_data_active` flag — keep redundant connections linked (so the
  Plaid Item slot stays occupied) while excluding their data from every
  aggregation. Useful when the same brokerage is reachable through two
  aggregators.
- Consolidated holdings rolled up by ticker with weighted-average cost
  basis, with per-account lots.

**Time series**
- Forward-snapshot writer (`jobs.snapshot`) appends today's positions
  permanently, so you keep history past Plaid's 24-month transaction
  retention floor.
- Walk-back reconstruction for any date older than the earliest snapshot,
  including ACATS in/out events, option assignment/expiration, and dividend
  reinvestments — anything SnapTrade emits as `cash/*` that changes share
  quantity.
- Cached `portfolio_values_daily` table so history reads are O(days), not
  O(transactions).

**Returns vs benchmarks**
- Modified Dietz on a money-flow-matched basis. Same `V_start`, same
  cashflows, same dates across the portfolio and synthetic SPY/QQQ/policy
  portfolios — the gap between series is true relative performance.
- User-defined **policy benchmark**: enter target weights (`/api/policy`),
  the performance series adds a synthetic "what your intended allocation would
  have done." line. Missing-data weights renormalize automatically.
- Two carve-outs: subtract a fixed cash reserve (e.g. $30k in SGOV) and/or
  strip broad-market US ETFs (VTI/VOO/SPY/IVV/RSP) to isolate the active
  stock-picking portion.

**Risk metrics** (`/api/v1/analytics/risk`)
- Beta + alpha + R² (regression vs any benchmark), Sharpe, Sortino,
  Information Ratio, tracking error, annualized σ. Same carve-outs
  apply.

**Trade analysis**
- Per-ticker lifetime P&L (winners / losers / open). Detects ACATS-in /
  pre-history shares and flags rows as `cost_basis_unreliable` so the
  numbers aren't trusted past their data.

**Data quality** (`/api/v1/data-quality`)
- Surfaces missing, implausible and out-of-date cost basis, accounts with an
  unconfirmed tax type, untickered securities, missing prices,
  anomalous backfill days, stale items, sparse forward snapshots,
  overlapping aggregator connections, missing policy-ticker benchmarks,
  stored rows that Plaid withdrew, and share changes that no recorded trade
  explains. Each finding has a recommended fix.

**Operations**
- One-shot `daily_refresh` orchestrates Plaid snapshot → Plaid activity capture → Plaid
  withdrawal check → SnapTrade sync → benchmarks pull → prices → cache rebuild. The
  cache values each holding at its market-day close, so it runs after prices; a 05:00
  run writes the previous market day.
- Daily SQLite backup (`jobs.backup --keep 365`) — point the folder at
  iCloud/Dropbox/OneDrive for off-machine durability.

## Architecture

```
Plaid / SnapTrade / yfinance
        │
        ▼
src/portfolio_tracker/
  jobs/         Daily ingest CLIs
  models.py     SQLAlchemy schema (SQLite)
  services/     Ledger, performance, risk, data quality
  api/routes/   /api/v1 reads + operator routes
  agent/        Read-only MCP adapter
  plaid_client.py, snaptrade_client.py
  crypto.py     Fernet at-rest
alembic/        DB migrations
        │
        ▼
/api/v1 on 127.0.0.1:8000  →  consumer applications and agents
```

Operator routes outside `/api/v1` link accounts (`/api/plaid`, `/api/snaptrade`),
save corrections (`/api/overrides`), and set the policy benchmark (`/api/policy`).

## How the V series actually gets built

Neither Plaid nor SnapTrade returns a true time series of past portfolio
value. The pipeline is three-tiered, in priority order:

| Source | Coverage | Notes |
|---|---|---|
| `holdings_snapshots` (forward) | from the day you start running `jobs.snapshot` | Authoritative — straight from the institution. |
| `portfolio_values_daily` (cache) | reflects past walk-backs, plus today's snapshot | Avoids re-walking transactions on every history read. Forward snapshots always win on overlap. |
| Walk-back reconstruction | up to ~24 months back (Plaid retention) or as far as SnapTrade's history reaches (~5 years for some) | Tracks two parallel state machines: positions (reverses every BUY/SELL/TRANSFER + share-moving `cash/*` event) and a cash adjustment series (so V_start doesn't collapse on net deployment). |

**Active-item filter**: every aggregation query goes through
`active_account_ids()`, which returns only accounts whose Item has
`is_data_active=True`. Set an Item inactive with
`PATCH /api/plaid/items/{item_id}/data-active` when you have the same brokerage
connected through two aggregators.

**ACATS as cashflow**: outgoing share-side ACATS events have `amount=$0`
in the txn record, but represent value leaving the portfolio. The
performance pipeline values them at the close on the transfer date and
adds them to the cashflow series, so a $136k transfer doesn't show as a
phantom market loss.

## Cashflow direction inference

Brokers report `cash` transaction signs inconsistently. Each `(type, subtype)`
is classified by NAME, not sign:

| Subtype | Treated as |
|---|---|
| `deposit`, `contribution`, `rollover`, `wire`, `ach` | external inflow |
| `withdrawal` | external outflow |
| `transfer` (cash type) | sign-based (Plaid amount) |
| `transfer` (top-level) | external in/out by Plaid sign — except internal subtypes (`assignment`, `merger`, `spin off`, `split`, `stock distribution`) which are skipped |
| `external_asset_transfer_in/out` | net residual after matching internal moves → external in/out, valued at close |
| `optionassignment`, `optionexpiration`, `rei` | internal — share-moving with no external cash effect |
| `dividend`, `interest`, `buy`, `sell`, `fee` | internal — affects value, not basis |

Inspect via `GET /api/v1/cash-flows?include_internal=true`.

## Data preservation

Plaid retains investment transactions for **only 24 months**. Two layers
protect against losing data:

1. **Application never deletes.** Every `holdings_snapshots`,
   `investment_transactions`, `prices`, and `benchmarks` row is appended
   forever. After 5 years of nightly snapshots you'll have 5 years of
   data even though Plaid only ever shows 2.
2. **Daily SQLite backup** to `backups/` —
   `python -m portfolio_tracker.jobs.backup --keep 365` writes a
   transactionally-consistent copy and prunes old ones.

## Privacy — what stays local

This repo is meant to be shareable **without exposing anyone's personal
financial data**. The application code is generic; your portfolio-specific
data and one-off scripts stay on your machine, gitignored.

Kept local (never committed):

- **`.env`** — Plaid/SnapTrade credentials, Fernet key. Template: `.env.example`.
- **`portfolio.db`**, **`backups/`** — your holdings, transactions, balances.
- **`tax_forms/`** — source 1099 PDFs (SSN digits, account numbers, addresses).
- **`scripts/private/`** — one-shot importers hardcoded to your accounts
  (e.g. broker 1099 transcriptions).

Rule of thumb for any change: no real names, addresses, account
numbers/masks, dollar balances tied to a person, or local machine paths in
tracked files. CUSIPs (public security IDs) and illustrative round numbers
are fine.

## One-time setup

### 1. Install

```bash
git clone https://github.com/<you>/portfolio-tracker.git
cd portfolio-tracker
python -m venv .venv

# Linux/macOS
source .venv/bin/activate
# Windows PowerShell
.\.venv\Scripts\Activate.ps1

pip install -e ".[dev]" -c constraints.txt   # the versions the checks are verified on
```

### 2. Aggregator credentials

**Plaid** (free Trial covers personal use up to 10 institutions): sign up at
<https://dashboard.plaid.com/signup>, pull `client_id` + production secret
from Team Settings → Keys.

**SnapTrade** (optional, recommended for Fidelity and for >24mo Robinhood
history): free Developer plan at <https://snaptrade.com/signup>, pull
`clientId` + `consumerKey`.

### 3. Generate a Fernet key (encrypts access tokens at rest)

```bash
python -c "from cryptography.fernet import Fernet; print(Fernet.generate_key().decode())"
```

### 4. Configure `.env`

```bash
cp .env.example .env
# Fill in: PLAID_CLIENT_ID, PLAID_SECRET, PLAID_ENV=production, FERNET_KEY,
# optionally SNAPTRADE_CLIENT_ID + SNAPTRADE_CONSUMER_KEY.
```

`.env` is gitignored. Never commit it.

### 5. Initialize the database

```bash
alembic upgrade head
```

## Daily use

```bash
uvicorn portfolio_tracker.api.main:app --reload --port 8000
```

The contract is at <http://127.0.0.1:8000/docs>; start with `GET /api/v1/health`.

### Linking accounts

- **Plaid**: `POST /api/plaid/link-token` mints a Link token. Plaid Link runs in a
  browser, and this repository does not ship a Link client: open the token in your
  own, then send the public token to `POST /api/plaid/exchange-token`. Pass `item_id`
  to the first call to repair an existing link.
- **SnapTrade**: `POST /api/snaptrade/connection-portal-url` returns a portal URL.
  Open it, connect the brokerage, then call `POST /api/snaptrade/sync`.

Both take `profile=primary` or `profile=spouse` for separate logins.

### Pulling data

After linking at least one Item:

```bash
python -m portfolio_tracker.jobs.daily_refresh    # everything below, in one shot
# OR individually:
python -m portfolio_tracker.jobs.snapshot         # today's Plaid holdings
python -m portfolio_tracker.jobs.backfill         # 24mo of Plaid transactions
python -m portfolio_tracker.jobs.benchmarks --start 2024-01-01
python -m portfolio_tracker.jobs.prices --start 2024-01-01
python -m portfolio_tracker.jobs.scrub            # drop any non-investment accounts
```

`POST /api/snaptrade/sync` does its own snapshot + backfill inline.

### Daily schedule

```cron
# Linux/macOS — 8 PM ET, weekdays
0 20 * * 1-5  cd /path/to/portfolio-tracker && .venv/bin/python -m portfolio_tracker.jobs.daily_refresh
0 21 * * *    cd /path/to/portfolio-tracker && .venv/bin/python -m portfolio_tracker.jobs.backup --keep 365
```

Windows: see `scripts/SCHEDULING.md`.

## Manual overrides

Some institutions don't expose `cost_basis` (notably SoFi via Plaid).
`GET /api/v1/data-quality` reports these as findings. Fix them with the
`/api/overrides` routes:

- **Cost basis** (`PUT /api/overrides/cost-basis`) — total dollars paid (price × shares + fees) for
  an `(account, security)` pair. Optional `acquired_at` records the date
  the shares were originally bought (useful for ACATS-in lots that
  predate the receiving broker's snapshot history) — Trade Timeline and
  Position Alpha use it as the SPY counterfactual anchor instead of the
  receiving broker's first-snapshot proxy. Leave blank if unknown; the
  fallback (`min(earliest_snapshot, earliest_activity)`) preserves the
  prior behavior.
  An override records the share count it was entered for and is flagged when
  the holding changes.
- **Open tax lots** — import a broker's unrealized gain/loss CSV with
  `jobs.import_open_tax_lots`; its lots win over an override. See
  [operations.md](docs/api/operations.md).
- **Ticker** (`PUT /api/overrides/ticker`) — for un-tickered securities (mutual funds with
  internal codes, foreign listings), enter a yfinance-compatible symbol,
  re-run `jobs.prices`.
- **Tax type** (`PUT /api/overrides/tax-treatment`) — taxable, pretax, Roth or HSA.
  The tracker works it out from the provider's data; set it when an account's
  treatment is `unknown` or wrong.
  Your choice wins, and it returns after a relink when the account has a number.

## Checks

```bash
bash scripts/check.sh            # ruff, strict pyright, pytest, public-tree guard
bash scripts/check.sh python     # one group: python | public
```

The pre-push hook (`.githooks/pre-push`) and CI run the same script. It finds the
interpreter in `.venv`, in the main checkout's `.venv` when you are in a git worktree,
or in `PYTHON_BIN`.

## Troubleshooting

- **Plaid Link won't open OAuth institutions** (Chase, Schwab, Capital One):
  add your Link client's redirect URI to Team Settings → API → Allowed
  redirect URIs.
- **SnapTrade portal succeeds but Sync 404s**: lost `user_secret` mid-flow
  (early bug, fixed). Request the portal URL again — auto-recovery deletes the
  orphaned user and re-registers, persisting the secret.
- **`investments_transactions_get` returns 0**: Plaid sometimes needs ~2
  minutes to ingest historical transactions for a freshly linked Item.
  Wait, re-run `jobs.backfill`.
- **yfinance can't find a ticker**: set a `ticker_override`, re-run
  `jobs.prices` for a window in which the security was held or traded. The
  job has a Stooq fallback.
- **Phantom V steps in the historical series**: usually a duplicate
  `securities` row or an ACATS that wasn't in
  the cashflow series (already handled, but check
  `/api/v1/cash-flows?include_internal=true` for unclassified subtypes).

## License

MIT.

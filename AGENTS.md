# Portfolio Tracker — Project Rulebook

Single-user portfolio data service: FastAPI, SQLAlchemy, SQLite; React frontend.

- Run `bash scripts/check.sh` before you finish. A rule that a check can carry belongs in
  `tests/test_repo_conventions.py`, not in this file.
- Never print, log, or commit secrets or real holdings (`.env`, `*.db`, backups, `tax_forms/`,
  `*.local.md`).

## Authority

No check can make these calls, and no eval run could exercise them.

- **Live state.** The Windows host owns the live database and the always-on loopback API.
  Remote Mac access goes through the approved key-only SSH route
  (`docs/api/agent-adapter.md`), never a Mac loopback, a raw Tailnet IP, or a new listener.
  A request to edit code does not authorize a live run.
- **Schema changes.** Live schema changes go through `jobs.operations`
  (`docs/api/operations.md`), never a direct `alembic` run. Run an `additive` plan for work
  the owner asked for after you report its preview; every other plan waits for the owner.

## External source limits

If a limit below, or one you find in a new source, prevents an answer, stop and report it. Never substitute a proxy silently.

- `plaid_client.py` / `snaptrade_client.py` (`provider_delivery.py`): receipts prove provider-response completeness only, not broker history retention; absence of ledger errors is not coverage (`services/cashflow_source_coverage.py`).
- `jobs/prices.py`: `yfinance` keeps split-adjusted `Close` without dividend reinvestment and skips closed/expired/delisted issues; `Stooq` fallback has `unknown` basis. Neither series alone supports a total-return claim.

## Interface

- Profile: dense-desktop
- Contract: docs/UI_CONTRACT.md
- Executable authority: frontend/src/index.css, frontend/src/components/ui.tsx, frontend/tailwind.config.js
- Render: `cd frontend && npm run dev -- --host 127.0.0.1`, then inspect the affected route at 1440 × 900 and a narrow 390 × 844 viewport
- Gate: `bash scripts/check.sh frontend`

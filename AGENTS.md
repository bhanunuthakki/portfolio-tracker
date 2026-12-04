# Portfolio Tracker — Project Rulebook

Single-user portfolio data service: FastAPI, SQLAlchemy, SQLite; React frontend.

- Run `bash scripts/check.sh` before you finish. A rule that a check can carry belongs in
  `tests/test_repo_conventions.py`, not in this file.
- Never print, log, or commit secrets or real holdings (`.env`, `*.db`, backups, `tax_forms/`,
  `*.local.md`).

## Authority

No check can make these calls, and no eval run could exercise them.

- **Live state.** The Windows host owns the live database and the always-on loopback API.
  Remote Mac access goes through the Earnings Summary HTTPS origin printed by live Windows
  `tailscale serve status`, never a Mac loopback, a raw Tailnet IP, or a new listener. A
  request to edit code does not authorize a live run.
- **Schema and data changes.** Live schema changes go through `jobs.operations`
  (`docs/api/operations.md`). Run an `additive` plan for work the owner asked for after you
  report its preview. Any other plan, backfill, relink, or destructive correction needs a
  verified backup and the owner's approval of the exact preview: accounts, dates, row counts.
- **Product boundary.** Earnings Summary owns the consolidated analysis experience. A second
  analytical dashboard here needs an owner decision.

## Interface

- Profile: dense-desktop
- Contract: docs/UI_CONTRACT.md
- Executable authority: frontend/src/index.css, frontend/src/components/ui.tsx, frontend/tailwind.config.js
- Render: `cd frontend && npm run dev -- --host 127.0.0.1`, then inspect the affected route at 1440 × 900 and a narrow 390 × 844 viewport
- Gate: `bash scripts/check.sh frontend`

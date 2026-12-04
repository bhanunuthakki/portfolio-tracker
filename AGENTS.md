# Portfolio Tracker — Project Rulebook

Single-user, self-hosted portfolio data service. It ingests Plaid and SnapTrade, snapshots
daily, and serves deterministic returns and risk through `/api/v1`. It owns calculation and
data authority; Earnings Summary owns the consolidated analysis experience
(`docs/UI_CONTRACT.md`). A second analytical dashboard here needs an owner decision. There is
no multi-tenant authentication; harden in proportion to real state durability and exposure.

## Checks

`bash scripts/check.sh` is the validation gate; the pre-push hook and CI run it. A rule that a
check can carry belongs in `tests/test_repo_conventions.py`, not in this file.

## Judgment the checks cannot make

- **Live state.** The Windows host owns the live database and the always-on loopback API.
  Remote Mac access goes through the Earnings Summary HTTPS origin printed by live Windows
  `tailscale serve status`, never a Mac loopback, a raw Tailnet IP, or a new listener. A
  request to edit code does not authorize a live run.
- **Schema and data changes.** Live schema changes go through `jobs.operations`
  (`docs/api/operations.md`). Run an `additive` plan for work the owner asked for after you
  report its preview. Any other plan, backfill, relink, or destructive correction needs a
  verified backup and the owner's approval of the exact preview: accounts, dates, row counts.
- **Private data.** `.env`, `*.db`, backups, `tax_forms/`, and `*.local.md` hold real keys and
  holdings. Never print, log, or decrypt-and-print their contents.
- **Financial correctness.** Fail closed: return unavailable, stale, or partial with reason
  codes; never substitute a last good or estimated value. Compare returns only on the same
  as-of date, account universe, window, and matched cash flows, and state the difference in
  percentage points. Output is decision support, not advice.
- **Vocabulary.** `DEFINITIONS.md` terms are canonical. Propose an addition there before you
  coin a domain term.

## Interface

- Profile: dense-desktop
- Contract: docs/UI_CONTRACT.md
- Executable authority: frontend/src/index.css, frontend/src/components/ui.tsx, frontend/tailwind.config.js
- Render: `cd frontend && npm run dev -- --host 127.0.0.1`, then inspect the affected route at 1440 × 900 and a narrow 390 × 844 viewport
- Gate: `bash scripts/check.sh frontend`

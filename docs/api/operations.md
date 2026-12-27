# Governed operations

One contract for work that changes state: **catalog → preview (plan digest) → run →
receipt**. Code: `services/operations.py`.

## Surfaces

| Surface | Catalog | Preview | Run | Run status |
|---|---|---|---|---|
| CLI `python -m portfolio_tracker.jobs.operations` | `catalog` | `preview NAME` | `run NAME` | `show RUN_ID` |
| HTTP `/api/v1/operations` | `GET` | `POST /{name}/preview` | none | `GET /runs/{id}` |
| Agent tools (MCP) | `operations` | `operations_preview` | none | `operations_runs` |

Runs start only from the CLI on the canonical host. An agent or a browser can preview
and read status, never commit.

- **Preview** writes nothing. It returns a value-free summary and a `plan_digest`.
- **Run** needs `--expected-plan-digest` (the preview's digest) and `--idempotency-key`.
  A repeated key returns the first run (`replayed: true`); the same key with another
  operation or digest is refused (`idempotency_key_reused`).
- Every run is recorded in `operation_runs` with its status (`succeeded`, `refused`,
  `failed`), a stable error code, and a receipt of revisions, counts, and file names.
  Receipts never contain balances or holdings.

## Catalog

| Operation | Effect | Interface | Backup |
|---|---|---|---|
| `schema_migrate` | local_write | service | written and verified by the run |
| `backup` | local_write | service | is the backup |
| `daily_refresh` | external_call | own CLI | no |
| `benchmarks` | external_call | own CLI | no |
| `reconcile_cashflow_manifest` | local_write | own CLI (preview, digest, `--commit`) | yes |
| `import_account_valuation_manifest` | local_write | own CLI (preview, digest, `--commit`) | yes |
| `import_open_tax_lots` | local_write | own CLI (`preview`, digest, `commit`) | written and verified by the commit |

`provider_transaction_corrections` keeps no HTTP or operations commit path.

## Open tax lots (`import_open_tax_lots`)

Imports one account's open lots from a broker's unrealized gain/loss CSV, so its
positions use the broker's own lots (`cost_basis_source` = `broker_lots`) ahead of an
override or the snapshot value.

```bash
python -m portfolio_tracker.jobs.import_open_tax_lots preview \
  --account-id 1 --csv lots.csv --as-of 2026-09-03 --preview lots.preview.json
python -m portfolio_tracker.jobs.import_open_tax_lots commit \
  --account-id 1 --csv lots.csv --as-of 2026-09-03 \
  --expected-plan-digest <digest> --idempotency-key <unique key>
```

- **File.** The canonical columns are `ticker`, `quantity`, `acquisition_date`,
  `cost_basis`, `adjusted_cost_basis`, `covered`, `wash_sale_disallowed`, `term` and
  `notes`. Schwab, Fidelity, Robinhood and SoFi exports are detected from their headers;
  `--format` names one when detection cannot. The broker header sets have not been
  checked against real exports, so read the first preview of each broker closely.
- **Refusals.** Totals, cash rows and footers are skipped and counted. Any other row that
  does not parse refuses the whole file and names the row and column, not the value. A row
  with no basis is refused, never read as zero. One file holds one account.
- **Preview.** Prints counts and the plan digest. The lots, the difference from the held
  quantity, the difference from the current basis, and any unmatched ticker go to the
  owner-only `--preview` file. An unmatched ticker blocks the commit; a quantity
  difference does not, but the position is then marked unreliable.
- **Commit.** Needs the same arguments. It replaces the lots of each position in the file
  as a set; `--replace-account` also removes the account's lots for positions that are not
  in the file. A repeated key returns the first receipt.

Both files hold private holdings: keep them outside the repository.
`GET /api/v1/open-tax-lots` reads the result.

## Database additions (`schema_migrate`)

The fast, tested path for schema changes:

1. **Develop.** Add the model and an Alembic revision. `tests/test_schema_drift.py`
   fails if the migrated schema and the models disagree. Add a focused migration test
   only when the revision moves data. Use `alembic upgrade head` only on disposable state.
2. **Preview.** `preview schema_migrate --database-path <db>` copies the database into
   memory, runs every pending revision on the copy, and compares before and after. The
   live file is opened read-only.
   - `additive`: only new tables, nullable or defaulted columns, and new
     non-destructive indexes; every existing table keeps its columns, indexes,
     foreign keys, inline unique/primary-key constraints, table `CHECK`
     constraints, triggers, views, and row content; integrity and foreign-key
     checks pass.
   - `requires_approval`: anything else (removed or changed columns, indexes,
     foreign keys, inline unique constraints, or `CHECK` constraints; added,
     changed, or dropped triggers or views; changed rows; a NOT NULL column
     without a default).
   - `blocked`: the rehearsal failed or an integrity check failed.
   - `noop`: the database is already at head.
3. **Run.** `run schema_migrate --database-path <db> --expected-plan-digest <digest>
   --idempotency-key <key>`. The run rehearses again and needs the same digest, so
   the schema has not changed since the preview. It writes a backup to `backups/` next to
   the database and checks that the backup opens, passes `integrity_check`, and is at the
   previewed revision. Then it upgrades the live file and proves the live schema equals
   the rehearsed schema. A `requires_approval` plan also needs `--approve-non-additive`,
   which records the owner's approval.

On a failed post-check the run is `refused` with `post_check_failed`, and the receipt
names the backup file to restore from. Nothing is restored automatically.

Authority to run a plan is in `AGENTS.md` (Schema changes).

# PostgreSQL deployment checks and recovery

## Role contract

Provision four separate roles under a separately approved database change.
Use the same role matrix as the deployment check. See
[database/preflight.py](../database/preflight.py). The following grants cover
normal runtime flows. Controlled financial repair, ledger import, and
historical correction need separate authorization and scoped DML.

| Tables | Dashboard | Daily Report | Schema Checker |
| --- | --- | --- | --- |
| `schema_version` | SELECT | SELECT | SELECT |
| `holdings`, for entry and global-market position projection | SELECT, INSERT, UPDATE | SELECT, INSERT, UPDATE | — |
| `transactions` | SELECT, INSERT | SELECT | — |
| `liabilities`, `margin_financing_positions` | SELECT, INSERT, UPDATE | SELECT | — |
| `liability_principal_events` | SELECT, INSERT | SELECT | — |
| `investment_cost_events` | SELECT, INSERT | SELECT, INSERT | — |
| `corporate_actions`, `lot_allocations`, `transaction_cost_pool_openings` | SELECT | SELECT | — |
| `price_quotes` | SELECT | SELECT, INSERT, UPDATE, DELETE | — |
| `fx_rates`, `dividend_events` | SELECT | SELECT, INSERT, UPDATE | — |
| `daily_snapshots`, `position_snapshots` | SELECT | SELECT, INSERT, DELETE | — |
| `annual_pnl_snapshots` | SELECT | SELECT, INSERT | — |
| `report_deliveries` | — | SELECT, INSERT, UPDATE | — |
| `watchlist`, `stock_net_equity_history` | — | SELECT | — |
| `dividends`, `broker_import_records` | — | — | — |

Daily Report's DELETE grants support the existing date-scoped quote and snapshot
replacement. Annual P&L remains insert-only in normal operation. The roles use
no application sequences. The Schema Checker also reads PostgreSQL catalog
metadata. Runtime roles may connect to the target database and use the PAMS
schema. Give them no database CREATE or TEMP, no schema CREATE, no ownership,
no memberships, no GRANT OPTION, and no elevated attributes such as CREATEROLE
or BYPASSRLS. They cannot CREATE, ALTER, DROP, or CREATE INDEX, or change schema
version rows. Checker credentials are separate from both runtime credentials.

The Migration Admin can CONNECT and owns the PAMS schema and schema objects,
so it can create indexes and tables, alter or drop owned objects, perform
approved migration DML, and write schema version rows. It does not require
cluster superuser, database creation, replication, or a runtime role
membership. In the test, a disposable administrator provisions roles and
creates databases before handing schema ownership to the Migration Admin.

Review effective PUBLIC and default privileges before provisioning.
On the dedicated test database, revoke PUBLIC access on the database and
schema, grant CONNECT and USAGE explicitly, and grant table privileges
by name after initialization. Do not grant runtime privileges to future tables
or sequences through default ACLs. Inspect owner-specific default changes,
effective ACLs, and any hosted-service role inheritance before adoption.
Supabase's current engine major version and hosted-role behavior remain
unverified. Schema version 17 is the application format.

## Preflight

Every runtime startup uses the lightweight schema ledger check. Deployment
preflight adds targeted tables, critical column types, primary and unique
keys, foreign keys, the broker-order partial unique index, the report status
constraint and effective runtime privileges. SQLite uses read-only metadata
PRAGMAs. PostgreSQL uses catalog queries and privilege functions. No DDL or
repair is executed.

```text
pams db preflight --database data/pams.db
pams db preflight --dashboard-role pams_dashboard --daily-report-role pams_report --migration-role pams_migration
```

For the PostgreSQL form, configure the connection as the Schema Checker.
A preflight failure blocks activation. The checks describe the PAMS schema
contract, not a full catalog comparison. On PostgreSQL, run the actual role
smoke tests as well, particularly when using a pooler, RLS or managed roles.

## Isolated PostgreSQL acceptance

PostgreSQL 17.12 uses the same pinned OCI manifest index in DEV and CI.
The index includes linux/arm64/v8 for Mac mini and linux/amd64 for GitHub x64. The test
container must be named `pams-test-postgresql`, have the test label
`org.pams.purpose=phase21-test`, and publish port 5432 on loopback. Pass the
local `pams_test` role and database URL to pytest through
`PAMS_TEST_POSTGRESQL_URL` in the test process. Keep credentials out of dotenv,
shell history and Git. The fixtures create and remove uniquely named
databases and test roles. The dedicated Linux job runs the PostgreSQL test
modules, migration tests and preflight tests and fails if any are skipped.
The Linux, Windows and macOS quality jobs still run the full suite with
conditional skips for the real PostgreSQL modules when no service is present.

```text
uv run --no-sync python -m pytest -s tests/test_postgresql_integration.py tests/test_postgresql_deployment.py tests/test_runtime_schema.py tests/test_deployment_preflight.py tests/test_database_migration.py
```

## Backup, restore and release rollback

The test uses a disposable source and a different empty destination. The
database names below are placeholders managed by the test fixture.

```bash
docker exec pams-test-postgresql pg_dump -U pams_test -Fc --no-owner --no-acl -d "$SOURCE_TEST_DB" > synthetic.dump
docker exec -i pams-test-postgresql pg_restore -U pams_test --no-owner --no-acl --exit-on-error --single-transaction -d "$EMPTY_TARGET_TEST_DB" < synthetic.dump
```

An **application backup restore** restores schema and logical application data
into an empty database. The test records dump and restore duration and archive size. It checks counts
across PAMS tables, Decimal values, ledger replay against holdings, financing,
quotes, both snapshot grains, annual P&L, and application valuation against
the restored copy. This archive excludes ownership and ACLs.

**Database role recreation** provisions the independent roles separately.
**Ownership and ACL restoration** assigns schema and object owners, applies
the approved ACLs and runs preflight using the separate Checker. The isolated
exercise does not establish a Supabase disaster recovery baseline. On failure, retain the
archive and diagnostics, investigate without changing the source, and use
another empty test database for a follow-up restore.

Application rollback selects the previous compatible code and environment.
Database restore is a separately approved recovery action, with verified
backup coverage, restoration testing, a maintenance plan and financial
reconciliation. A deployment agent must never automatically restore
Production following an application health check failure.

## Dashboard version information

The sidebar's **System Information** shows the running checkout SHA or the
first line of `release-git.txt` in an exported release. Database metadata
comes from the connection already validated at startup. The update check
uses the local Git installation and existing origin authentication. Results
are cached for 15 minutes. **Check for Updates** refreshes that result.

An exported release can use an existing trusted local Git checkout or bare
mirror set via `PAMS_UPDATE_GIT_REPOSITORY`. Use a checkout whose origin points
to the PAMS GitHub repository and whose object history includes the running
release. Without one, the remote status is Unavailable. A check may fetch
missing commit objects into that repository, with no ref, FETCH_HEAD, or
worktree update. Keep the reference repository separate from the running
release. Connection failure yields Offline. History that cannot prove an
ancestor relationship yields Version mismatch. An available update is
informational and requires separate deployment approval.

## Operator-invoked production updates

Run the tools from a trusted PAMS Git checkout. They are ordinary commands
with no background job. They require Python 3.12, Git, uv at the version
required by the target project, and an authenticated GitHub CLI for Update.
Use the GitHub account already used for the repository. No extra token is
required. Check and Status leave the active Launchers untouched. Check can
download missing Git objects into the reference repository without moving
branches or touching its worktree.

### Mac mini

```sh
./scripts/update-production.sh Status
./scripts/update-production.sh Check
./scripts/update-production.sh Update
./scripts/update-production.sh Rollback
```

Run as the account that owns the current LaunchAgents. If uv is outside PATH,
pass `--uv /absolute/path/to/uv`. If Python is outside PATH, set
`PAMS_TOOL_PYTHON` to the absolute Python 3.12 executable. The tool recognizes
the existing exported release, shared external dotenv loader and report
wrapper. It creates a new release under the existing private PAMS control
directory. Both LaunchAgent labels, the 8501 health endpoint, the 16:00
calendar interval, external configuration and log destinations are reused.
The tool refuses a switch or rollback during 15:30–17:00 Asia/Taipei or when
the report job is active. The previous verified release is kept. Before the
first tool-managed deployment, Rollback can use the existing Mac release
control directory's prior LaunchAgent backup if its layout is compatible.

### Windows

```powershell
.\scripts\update-production.ps1 Status
.\scripts\update-production.ps1 Check
.\scripts\update-production.ps1 Update
.\scripts\update-production.ps1 Rollback
```

The Windows adapter works with the existing deployment directory and its
`start-production.ps1` and `stop-production.ps1` commands. It needs a small
local `update-layout.json` contract under `C:\Projects\PAMS\deployment`.
Keep the existing ACL on that directory. The contract contains path metadata
only. For example:

```json
{"release_pointer":"current-release.txt","production_env":"C:/Projects/PAMS/deployment/production.env","port":8501,"pid_file":"production.pid","attestation":"runtime-attestation.json","start_script":"start-production.ps1","stop_script":"stop-production.ps1"}
```

The pointer file is a single UTF-8 line containing the absolute active
release directory. Use the one-time templates under
`scripts/windows-launcher/` to integrate an existing control directory. The
start script must read that pointer,
load the same external dotenv used for schema validation, and start
Streamlit with absolute release-venv Python and app.py paths on loopback
8501 by default. A separate port may be configured for isolated validation.
The updater binds health and process verification to that configured port,
the PID file, and the Runtime attestation so an unrelated listener cannot
pass validation. The existing stop script must be safe when the Dashboard is already
stopped, including after a failed activation. Existing start/stop/status
command invocations stay the same. The tool checks the live 8501 process
against the pointer and attestation before making any switch. On Windows it
invokes only those protected local scripts with process-scoped
`ExecutionPolicy Bypass`; it does not change machine or user policy. This contract must
first be verified on Windows with a synthetic deployment directory. The
installed Windows launchers were not inspected or modified from Mac DEV.
A launcher that embeds a fixed release path requires one-time integration
before this updater can operate. The tool does not alter global Python or
the original OneDrive repository.

### Update and recovery gates

Update verifies the current release, the latest main SHA, successful CI for
the exact SHA, and ancestry. It refuses database module, SQL, and recognized
initialization/DDL changes. A new Runtime is built with `uv sync --locked`
and validated against synthetic SQLite before any launcher is changed. The
candidate then checks schema 17 using the existing external PostgreSQL
configuration in a READ ONLY transaction. Normal changes to business rows
do not influence this check. No database restore is part of rollback.

The private `deployment-state.json` records current and previous releases,
timestamp, result and previous launcher or pointer contents. On activation
failure, the same launchers restore the previous configuration and verify
health and active SHA. Repeated manual rollback swaps the recorded pair.
If automatic recovery cannot be verified, retain
`deployment-recovery.json` and restore the saved launcher state with the
existing platform tools before retrying. A stale `.update.lock` after
process interruption requires confirming the updater is stopped and recovery
is complete before clearing the lock. Releases are retained without automatic
deletion. Do not expose the production control directory or its files.

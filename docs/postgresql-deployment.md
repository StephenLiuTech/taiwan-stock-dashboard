# PostgreSQL deployment checks and recovery

## Role contract

Provision four separate roles under a separately approved database change.
Use the same role matrix as the deployment check. See
[database/preflight.py](../database/preflight.py). The following grants cover
normal runtime flows. Controlled financial repair, ledger import, and
historical correction need separate authorization and scoped DML.

The complete Schema 17 permission matrix below is the source for deployment
review. Runtime privileges are assigned per object and matched by role-specific
RLS policies.

Daily Report's DELETE grants support the existing date-scoped quote and snapshot
replacement. Annual P&L remains insert-only in normal operation. The roles use
no application sequences. The Checker reads PostgreSQL catalog metadata and nine named tables for financial reconciliation. Runtime roles may connect to the target database and use the PAMS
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
The production read-only audit confirmed PostgreSQL 17.6. Hosted custom-role
behavior remains unverified. Schema version 17 is the application format.

## Preflight

Every runtime startup uses the lightweight schema ledger check. Deployment
preflight adds targeted tables, critical column types, primary and unique
keys, foreign keys, the broker-order partial unique index, the report status
constraint, effective runtime privileges, and the expected PostgreSQL RLS configuration. SQLite uses read-only metadata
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


## Phase 22.7A Supabase RLS validation

### Schema 17 permission matrix

The matrix documents the existing preflight contract exercised by the isolated
tests. Every runtime requires CONNECT and schema USAGE and receives neither
TRUNCATE, grant options, application sequence privileges nor application
function EXECUTE. Each listed command needs its own role-specific RLS policy.
The policies use true predicates for the single portfolio. A dash means the
role has no table grant or policy. Migration can maintain all listed objects
as owner. An owner bypasses ordinary RLS and FORCE changes that behavior.

| Table | Dashboard | Daily Report | Checker | Runtime operation |
| --- | --- | --- | --- | --- |
| schema_version | S | S | S | Schema ledger validation |
| holdings | SIU | SIU | S | Trade and report holdings projection/upsert |
| transactions | SI | S | S | Record trades and replay ledger |
| margin_financing_positions | SIU | S | S | Trade-driven financing balance and holdings |
| liabilities | SIU | S | S | Financing and portfolio liability balances |
| liability_principal_events | SI | S | — | Append and replay principal changes |
| investment_cost_events | SI | SI | — | Actual interest and generated cost events |
| corporate_actions | SI | S | — | Record and replay splits and adjustments |
| lot_allocations | S | S | — | Read existing FIFO allocations |
| transaction_cost_pool_openings | S | S | — | Read cost pool opening state |
| price_quotes | S | SIUD | — | Quote read and date-scoped replacement |
| fx_rates | S | SIU | — | FX valuation and rate upsert |
| daily_snapshots | S | SID | S | Read and replace dated aggregate snapshot |
| position_snapshots | S | SID | S | Read and replace dated position snapshot |
| annual_pnl_snapshots | S | SI | S | Read and append annual snapshot |
| report_deliveries | — | SIU | S | Claim, record result, suppress duplicate delivery |
| watchlist | SIUD | S | — | Dashboard CLI maintenance and report watchlist |
| stock_net_equity_history | — | S | — | Report history context |
| dividend_events | S | SIU | — | Read and upsert sourced dividend events |
| dividends | — | — | — | Legacy dividend storage |
| broker_import_records | — | — | — | Separately authorized broker imports |

S = SELECT, I = INSERT, U = UPDATE, D = DELETE. See the SQL repository methods
in `repositories/sqlite.py`, reused by the PostgreSQL adapters, and use-case
wiring in `pams/composition.py`. The runtime Startup Validator and Deployment
Preflight are exercised with the same grants.

The Dashboard role also supports the authorized corporate-action and Watchlist
CLI commands. Watchlist update puts only supplied, non-null fields in SQL
`SET`. Both omission and `None` preserve the stored field. Decimal zero and
empty text are valid values, and boolean values are outside the typed
Watchlist contract. An update with no supplied values performs no write.
Controlled FIFO restatement, historical imports and finance corrections
still require separately approved roles and workflows.

The Checker can read the nine named tables in the matrix, without write
privileges. Use a READ ONLY transaction to verify transactions, positions,
margin principal, liabilities, snapshot consistency, annual P&L and delivery
state. Compare canonical ordered row fingerprints within a consistent
snapshot. Keep this credential separate from both application runtimes.

### Three deployment gates

1. **Structural validation.** Check schema version, required tables, fields,
   constraints and indexes using catalogs. Report drift and stop deployment.
2. **Effective permission and RLS configuration.** Use the Checker with
   named Dashboard, Report and Migration roles. PostgreSQL defaults to
   `--rls-mode enabled` (enabled without FORCE on all 21 tables). `forced`
   explicitly expects FORCE. `disabled` documents an approved non-RLS
   profile for standalone testing and must not be used for Supabase cutover.
   Review CONNECT, USAGE, direct/effective ACL, grant options, ownership,
   elevated attributes and membership. Require an explicit permissive
   policy for each table/command solely targeting its named role. Explicit
   USING and WITH CHECK clauses are required as appropriate. PUBLIC or
   combined targets do not fulfill this contract. Membership is rejected
   independently, so inherited policies cannot fulfill the requirement.
   This catalog gate validates configuration, not the truth or safety of
   arbitrary predicates and functions. Managed defaults, routine EXECUTE,
   and actual API exposure need separate validation.
3. **Runtime functional validation.** Run actual workflows and denied
   operations as the named roles in synthetic staging. Verify returned
   rows and persisted state, not just the absence of exceptions. Production
   preflight and financial reconciliation stay read-only. Do not use
   rollback-only writes as a substitute: sequences can advance, triggers
   can invoke external services, and effects through external connections
   can survive rollback. This phase performs no such production test.

### Observed host and local test boundaries

The formal read-only check in Phase 22.7A confirmed PostgreSQL 17.6 and
`public` over the previously established Supavisor Session Pooler port 5432.
The catalog reported search path `"$user", public, extensions` and backend
`pg_stat_ssl.ssl=false`. TLS was required by the client at the pooler;
backend transport beyond the pooler is unconfirmed.

The database and 21 application tables are owned by `postgres`.
The `public` schema is owned by `pg_database_owner`, and PUBLIC can use the
schema and create temporary objects in the database. The current runtime role
has CREATEDB, CREATEROLE, REPLICATION and BYPASSRLS, and memberships include
managed/platform roles. All 21 tables have explicit ACLs and RLS enabled, none
has FORCE enabled, and no PAMS policies were found. No public sequences were
found. Both `anon` and `authenticated` have effective SELECT, INSERT, UPDATE, DELETE and TRUNCATE on all 21.
`service_role` has the same ACLs and BYPASSRLS. PostgreSQL does not apply row
policies to TRUNCATE. This catalog finding does not establish that an API
caller can issue TRUNCATE. PostgreSQL ACL and RLS are both relevant to Data API
exposure. The catalog alone does not establish the configured PostgREST
exposed schemas, gateway reachability or effective API behavior.

The public schema had one SECURITY DEFINER routine, `rls_auto_enable`,
owned by `postgres` and with an explicit search path. PUBLIC, anon,
authenticated and service_role have effective EXECUTE. Review the event
trigger and hosted dependencies before proposing any change. Default ACLs
in public for objects created by postgres and supabase_admin grant anon,
authenticated and service_role access to tables, sequences and routines. Review the creating role as well as
current object ACLs. Preserve vendor-managed roles and objects.

Dedicated local PostgreSQL 17 tests exercise RLS default denial, owner bypass,
FORCE, administrative bypass, inherited policy applicability, role-specific
CRUD, and restricted SECURITY DEFINER EXECUTE. Credentials and email are
synthetic. Local tests do not cover custom Supabase login authentication,
Supavisor TLS and Session Mode behavior for those roles, prepared statement
reuse, or real managed defaults. Verify them on a separately approved
Supabase staging project with synthetic data before cutover.

### Phase 22.7B review and cutover gates

1. Capture a new verified application backup and ACL, ownership, policy and
   effective-privilege baseline. Inventory platform dependencies before
   drafting exact object-scoped changes with matching inverse statements.
2. Use a provisioning administrator for account and membership management.
   Prefer a dedicated NOLOGIN owner role if staging confirms Supabase allows
   ownership transfers without disrupting managed tooling. Give the Migration
   Admin explicit SET membership to that owner for maintenance, with no
   cluster administration. Runtime logins and Checker receive no memberships.
   If staging cannot support an ownership transfer, document the verified
   owner and use a separately authorized owner maintenance path.
3. Provision distinct logins and TLS secrets outside Git. On staging, apply
   CONNECT, USAGE and matrix grants per object, then the corresponding
   command-specific policies. Apply owner-specific Default ACL changes where
   needed. Leave managed roles, schemas and privileges untouched until the
   impact of each specific change is understood. A direct revoke from a
   runtime cannot neutralize PUBLIC TEMP. If effective TEMP cannot be removed
   without unacceptable hosted-service impact, stop and resolve the contract.
4. Verify named-role Session Pooler authentication, prepared statements,
   transaction and reconnect behavior, actual TLS, active role and search
   path, effective ACL/RLS, positive/negative workflows and PostgREST exposure.
   Confirm the official dashboard/CLI workflow boundaries and dedicated
   financial read path. Resolve routine EXECUTE and PUBLIC TEMP before Go.
5. Obtain independent approval for exact reviewed SQL and its inverse.
   Outside Taipei 15:30–17:00, with the report idle and one scheduler, apply
   narrowly scoped changes, run Checker Preflight and read-only reconciliation,
   then change Windows Dashboard, Mac Dashboard, and Mac Daily Report
   credentials in that order. Gate each step on health and scoped smoke tests.
   Preserve the old credential until ordinary report delivery is verified.
6. On failure, stop the affected activation and roll back its credential and
   service entry point using the saved configuration. Revert only the specific
   new grants/policies/ownership/default changes tracked in the approved
   migration, accounting for live service dependencies. Never disable RLS,
   apply broad revocations or automatically restore production data.

### Policy SQL pattern for review only

The test generator in `tests/test_postgresql_deployment.py` is the executable
isolated pattern for all 21 tables. The following illustrates the reviewed
shape only. Identifiers and grants must be finalized against staging.

```sql
-- Provision passwords separately via the approved secret-management channel.
CREATE ROLE pams_object_owner NOLOGIN NOSUPERUSER NOCREATEDB NOCREATEROLE NOREPLICATION NOBYPASSRLS;
CREATE ROLE pams_migration LOGIN NOINHERIT NOSUPERUSER NOCREATEDB NOCREATEROLE NOREPLICATION NOBYPASSRLS;
CREATE ROLE pams_dashboard LOGIN NOSUPERUSER NOCREATEDB NOCREATEROLE NOREPLICATION NOBYPASSRLS;
CREATE ROLE pams_report LOGIN NOSUPERUSER NOCREATEDB NOCREATEROLE NOREPLICATION NOBYPASSRLS;
CREATE ROLE pams_checker LOGIN NOSUPERUSER NOCREATEDB NOCREATEROLE NOREPLICATION NOBYPASSRLS;
GRANT pams_object_owner TO pams_migration WITH INHERIT FALSE, SET TRUE;
GRANT SELECT, INSERT ON public.transactions TO pams_dashboard;
CREATE POLICY pams_dashboard_select ON public.transactions
    FOR SELECT TO pams_dashboard USING (true);
CREATE POLICY pams_dashboard_insert ON public.transactions
    FOR INSERT TO pams_dashboard WITH CHECK (true);
GRANT SELECT ON public.transactions TO pams_report;
CREATE POLICY pams_report_select ON public.transactions
    FOR SELECT TO pams_report USING (true);
```

For an UPDATE grant pair USING and WITH CHECK; for DELETE use USING. Add no
policy for omitted operations. An existing policy or grant must be inventoried
before applying or reverting named objects.


### PUBLIC privilege strategy

- Inventory effective PUBLIC CONNECT and schema USAGE and their consumers
  before changing either. A role-specific REVOKE cannot remove an inherited
  PUBLIC grant. Scope any reviewed adjustment to the PAMS database/schema;
  keep explicitly required access for managed services. Use named roles,
  prohibit runtime CREATE and ownership, and verify object ACL/RLS as
  independent controls.
- PUBLIC TEMP is a hard failure in the current contract. Test an explicit
  TEMP revoke in staging and verify all managed consumers. If the host
  requires PUBLIC TEMP and cannot be isolated, keep the gate blocked.
  An approved alternative would require a PAMS-specific isolation boundary
  or a separately reviewed threat model and contract change with hardened
  search paths, qualified SQL and no unsafe definer access. These controls
  do not remove temporary-object capability.
- Inventory default ACL by creating role and namespace and compare newly
  created object ACLs. Prefer selective per-object grants and controlled
  ownership. Do not assume changing defaults modifies existing objects.
- Separate PAMS-owned routines from managed routines and event triggers.
  Inspect `pg_event_trigger`, dependencies, routine owner and search path,
  effective EXECUTE and callable entry points, including `rls_auto_enable`.
  Do not revoke or rewrite managed routines until staging confirms platform
  behavior. Restrict PAMS-owned definer privileges by exact signature, with
  qualified object references, safe search paths and no unnecessary grants.
  Catalog EXECUTE alone does not show whether an event trigger function is
  RPC-callable. Leave its classification and provider impact open.

### Phase 22.7A.2 staging checklist

1. Obtain approval for an independent Supabase project, region, budget,
   access, lifecycle and secret handling. Record managed baseline. Use
   explicit Schema 17 initialization and generated data only.
2. Provision the four roles and candidate ownership model. Compare default
   ACLs before and after creating a test table, sequence and routine under
   each relevant creator. Inspect managed grants and legacy broad defaults.
3. Connect each custom login through the Session Pooler on 5432. Verify
   certificate and hostname, active role, search path, prepared execution
   across multiple transactions, disconnect/reconnect and fresh-session
   behavior. Run all three gates and verify actual PAMS and denied operations.
4. Confirm configured Data API exposed schemas. Use synthetic API credentials
   to test anon, authenticated and service_role separately for reads, writes
   and RPC reachability, including whether service-role bypass is limited to
   approved paths. Compare these results with the Python PostgreSQL path.
5. Snapshot privileges and policies, rehearse narrowly scoped inverse
   permission changes, and repeat health, financial and delivery-idempotency
   checks after rollback. Keep evidence of effective permissions and SQLSTATE.
   No production deployment until hosted compatibility and rollback pass.

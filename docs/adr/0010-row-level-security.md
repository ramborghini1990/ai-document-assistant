# ADR 0010: PostgreSQL row-level security per tenant

- Date: 2026-12-04
- Status: accepted

## Context
Tenant isolation on PostgreSQL rested on the `tenant_id = %s` filter of every statement (`app/storage/pg_*.py`): one
forgotten filter would read or change another tenant's rows. All 14 tables carry a mandatory `tenant_id`
(`app/storage/pg_schema.py`), so the database can enforce the same rule a second time. The Compose stack connected as
`POSTGRES_USER`, a superuser, to which no policy applies.

## Decision
- **One restricted role** for the application: neither superuser nor `BYPASSRLS`. It owns the tables and creates them at
  startup, with the single `DATABASE_URL`. `ensure_postgres_tables()` refuses any other role (`StorageError`, before any
  DDL), also when the role's attributes cannot be read.
- Every table has row-level security **enabled and forced** (`FORCE` makes it apply to the owner) and the policy
  `tenant_isolation`, for reads and writes:
  `tenant_id = NULLIF(current_setting('app.tenant_id', true), '')`. A transaction without a tenant sees no row.
- Every repository method and the chunk store work inside `pg_connection.tenant_session()`, which binds the tenant with
  `set_config('app.tenant_id', ..., true)`: the parameterised form of `SET LOCAL`, gone at commit or rollback, so a
  pooled connection carries nothing to its next borrower. The explicit `tenant_id = %s` filters stay.
- **One exception**, for `DeadlineRepository.count_active_other_tenants` (the alerts CLI warns about deadlines it does
  not send, ADR 0004, ADR 0007): the permissive policy `cross_tenant_count` lets a transaction *read* *active* deadlines
  while the local setting `app.count_all_tenants` is `on`. Only that method sets it, and only a number leaves it.
- The row-security statements are guarded `DO` blocks that change only what is missing, so a normal start takes no
  exclusive lock for them. A changed policy therefore needs a new name and a statement that drops the old one.
- **Migration** (ADR 0005) runs as the same role: each insert is bound to the tenant of its row and each comparison read
  is repeated for every tenant of the source.
- Docker Compose creates the role with `deploy/postgres/10-app-role.sh` (`POSTGRES_APP_USER`, `POSTGRES_APP_PASSWORD`);
  the application containers no longer receive the administrator's password.

## Consequences
- A forgotten filter, or a method that forgets to bind its tenant, fails closed: no rows, or a refused write.
- **Breaking:** a PostgreSQL install that connects as a superuser no longer starts. It needs the restricted role, the
  `vector` extension created by an administrator, and ownership of existing tables moved to that role (README.md).
- Migration: a tenant that exists only in the target is invisible to the comparison. An id it holds no longer shows in a
  dry run; applying then rolls back (`MigrationRolledBack`) because the key refuses the insert.
- `pg_dump` and other tools that read whole tables must run as the administrator.
- A new table needs `tenant_id`, an entry in `pg_schema._PROTECTED` and in the table list of the role script (tests
  derive both from the DDL) and a bound tenant in every method that touches it.
- Invariants: tenancy (CLAUDE.md §5) is now also enforced by the database; no public signature, repository Protocol,
  field status, document identity or embedding rule changes; no new dependency. SQLite and Chroma are unchanged.

### What this does not protect against
- Row-level security here guards against **application mistakes**. Whoever can run arbitrary SQL with the
  application's credentials can set `app.tenant_id` (or the count flag) to any value.
- The role owns the tables, so it could disable row security or drop a trigger. `TRUNCATE` and DDL are not subject to
  policies (`review_events` still refuses `TRUNCATE` by trigger).
- Unique and foreign-key checks ignore policies: a taken id is still refused, which tells the writer that it is taken.
- A superuser sees everything, by design.

## Alternatives considered
- Two roles (an owner for DDL, a runtime role with data rights only): closes the owner gaps, but needs a second
  credential, a separate provisioning step before every start and grants. Possible later without changing the policies.
- `FORCE ROW LEVEL SECURITY` alone: does nothing for a superuser, which is what Compose used.
- Dropping the cross-tenant count on PostgreSQL: changes the repository Protocol and loses the CLI warning.
- A `SECURITY DEFINER` count function: needs a `BYPASSRLS` role and an administrator step after the tables exist.
- A session-wide `SET app.tenant_id` per pooled connection: one forgotten reset would carry a tenant to the next caller.
- A warning instead of refusing a superuser: the policies would silently protect nothing.

## Verification
- Offline (`python check_health.py`): `tests/test_storage_pg_rls.py` (DDL, role guard, binding, the single use of the
  count flag), binding tests in `tests/test_storage_pg_wiring.py`, `test_storage_pg_vectors.py` and
  `test_storage_pg_migrate.py`, and `tests/test_deploy_files.py`. These do **not** prove PostgreSQL behaviour.
- Real server (opt-in, `TEST_DATABASE_URL`, image `pgvector/pgvector:pg16`; the role of that URL must be allowed to
  create roles): the contract suite runs as a throw-away restricted role, and `tests/storage_contract/test_live_rls.py`
  shows for every table that a transaction without a tenant, or with another one, sees, changes and inserts nothing.

# ADR 0007: tenant-scoped profile, conversations, recipients and alert log

- Date: 2026-12-04
- Status: accepted (decisions confirmed with the user)

## Context
`company_profile`, `conversations`, `messages`, `alert_recipients` and `alert_log` had no repository and no
`tenant_id` (ADR 0001 follow-ups). They stayed in SQLite even in PostgreSQL mode (ADR 0004), were not migrated
(ADR 0005), and the API refused every tenant but the default one on the routers that reach them (ADR 0002). Only the
default tenant's deadlines could be alerted. This breaks ADR-012: every table and repository call carries
`tenant_id`.

## Decision
The five tables move behind four tenant-scoped Protocols (`ProfileRepository`, `ConversationRepository`,
`RecipientRepository`, `AlertLogRepository`) with SQLite and PostgreSQL implementations, and into the migration. The
default-tenant gate (`require_default_tenant`, `DefaultTenantOnly`, `identity.is_default_tenant`) is removed.

- **Profile:** one row per tenant, keyed by `tenant_id`.
- **Conversations:** a conversation belongs to a tenant and a user; the service also requires the same user. A
  question and its answer are saved in one transaction. Message content is `BYTEA` in PostgreSQL (it may quote NUL).
  A conversation the tenant does not have is refused before any retrieval or model call.
- **Recipients:** unique per `(tenant_id, channel, address)`; removal is a soft delete; adding again keeps the id.
- **Alert log:** append-only by contract; `sent` is unique per tenant, deadline, due date, threshold, channel and
  recipient (`AlertAlreadySent`).
- **Dispatch (Principle 5):** the dispatcher has no default source: deadlines, recipients and an `AlertLedger` are
  passed in, all of one tenant. An unconfigured channel is still counted as simulated and never logs `sent`. A tenant
  without recipients never borrows another's.
- **CLI:** `python -m app.alerts.run [--tenant ID]` serves one tenant per run, the default one without the flag. It
  logs how many active deadlines of other tenants it did not read (a number only). Schedule one run per tenant.
- **PostgreSQL mode writes no SQLite file:** `ensure_schema()` no longer creates the legacy tables there.

## SQLite upgrade (`ensure_storage_tables()`, on the first start)
| Table | Change | Tenant of an old row |
|---|---|---|
| `company_profile` | rebuilt; old table kept as `company_profile_legacy` | default; a blank row or the old demo company (`effe.emme`) is not copied |
| `alert_recipients` | rebuilt; old table kept as `alert_recipients_legacy` | default; id, state and order kept |
| `conversations` | `tenant_id` (and `document_id` if missing) added | default |
| `messages` | `tenant_id` added | its conversation's; an orphan stays unassigned and invisible |
| `alert_log` | `tenant_id` added, sent index replaced by a per-tenant one | its deadline's; default when the deadline is gone |

A rebuild is a second approved exception to "additive only", after `document_pages` (ADR 0001 addendum): one
`BEGIN IMMEDIATE` transaction, and an unknown layout, an existing `*_legacy` table or a row that cannot be copied as
stored refuses it, so the start fails with that table unchanged. An existing tenant is never overwritten.

**Back up the SQLite file before the first start.** An earlier release cannot use the upgraded file (its profile and
recipient writes expect the old keys), so going back means restoring the backup.

## Migration (extends ADR 0005)
The five tables are copied after the earlier eight. A conversation counts as user activity. Further blockers: an
orphan message or one of another tenant than its conversation; a conversation without its user, or linked to another
tenant's document; a log row naming another tenant's deadline (a missing one is copied as stored); and a recipient or
`sent` entry already in the target under another id (`already_stored`). The `*_legacy` tables are not copied.

A PostgreSQL install that used the earlier release kept these five tables in SQLite; they are not read any more. No
such data existed when this was decided. The add-only migration would block there on any row changed since its first
run.

## Consequences
- Every tenant can use the profile, chat, reports and alerts, each on its own rows.
- `X-Tenant-ID` is an unauthenticated claim (ADR 0002). Removing the gate means any caller who can reach the API can
  now, under any tenant name, manage that tenant's recipients and send through the installation's SMTP and Twilio
  accounts. Keep the API on localhost or behind an authenticating gateway; SSO / RBAC is the fix.
- SMTP / Twilio settings and the channel status stay installation-wide.
- `company_profile_legacy` and `alert_recipients_legacy` have no `tenant_id` and are never read. They keep the old
  company data and addresses: removing a recipient does not change them. Dropping them is a later step.
- The SQLite `users` table is still not tenant-scoped. So SQLite `ConversationRepository.create` accepts a user id
  known to any tenant, while PostgreSQL requires the user in the tenant. The UI and API paths create or ensure the user
  in their own tenant first.
- Upgraded SQLite tables have a nullable `tenant_id` where the column was added; new ones are `NOT NULL`.
- `alert_log.sent_at` and `company_profile.updated_at` are now written as UTC ISO timestamps with an offset. Upgraded
  rows keep SQLite's `YYYY-MM-DD HH:MM:SS`, so each column holds both formats.
- A NUL character in a profile value is stored by SQLite and refused by PostgreSQL `TEXT` (the limitation of ADR 0004).
- Removed legacy helpers: the recipient and alert log functions of `app/alerts/store.py` (removal of a recipient by
  address has no replacement) and the profile and conversation functions of `app/database/database.py`.
- The migration log key `migration_users_without_documents_or_jobs` is now `migration_users_without_activity`.
- Chroma collections still do not carry the tenant (unchanged gap).
- `run_batch_extraction`, `merge_result`, field statuses and calculations are untouched. No new dependency.

## Verification
- Offline (part of `python check_health.py`): `tests/storage_contract/test_contract_{profiles,conversations,alerts,tenancy}.py`
  on SQLite, `tests/test_storage_global_upgrade.py`, the migration tests with a target double, service and API
  isolation tests.
- Live: on 2026-12-04 the contract suite, with the migration and pool tests, passed on SQLite and a throw-away
  `postgres:16` container, direct and pooled: 626 passed.
- Not verified: the upgrade and the migration on a real user database; a real send through SMTP or Twilio; a compose
  stack run.

## Alternatives considered
- Keeping the gate and scoping only the tables: other tenants would still have no alerts.
- New table names for SQLite instead of a rebuild: SQLite and PostgreSQL would differ.
- Alerting every tenant in one CLI run: it needs a cross-tenant listing, which the storage contract forbids.
- Giving old alert log rows to the default tenant only: a `sent` of another tenant's deadline would be sent again.

## Addendum (2026-12-04): vectors
The Chroma tenancy gap is closed for PostgreSQL installs by ADR 0008; it remains for SQLite installs.

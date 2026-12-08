# ADR 0012: Alert delivery outbox and the scheduled run for every tenant

- Date: 2026-12-08
- Status: accepted (plan and its three open questions confirmed with the user on 2026-12-08)

## Context
The dispatcher asked the alert log whether a message had been sent, sent it, then logged it (`app/alerts/dispatcher.py`
before this change). The UI button, the API route and the CLI could each do that at the same time:

- two runs sent the same message, and the second `sent` entry was refused and logged as `failed` (ADR 0011, limits);
- the log write sat inside the `try` of the send, so a store error after a successful send was recorded as a failed
  send and sent again;
- a run served one tenant, so unattended dispatch needed one scheduled command per tenant.

ADR-009 (`DECISIONS.md`) required an outbox and a distributed lock before alerts are dispatched by a worker.

## Decision

### One delivery row per message, claimed before it is sent
- Table `alert_outbox` (SQLite and PostgreSQL, forced row-level security): one row per tenant, deadline, due date,
  threshold, channel and recipient, unique on that key.
- States: `pending -> sending -> sent | failed | unknown` (`app/domain/alerts.py`).
- A real run first records every message it can send as `pending`, then **claims** the ones of a message
  (`sending`, a new token) and sends only what it got. A claim is one conditional `UPDATE` per key in one transaction,
  with the keys in one order: of two callers one gets a key. That row claim is the distributed lock; there is no Redis
  or advisory lock and no new dependency.
- `finish` writes the outcome and appends it to `alert_log` in one transaction. `alert_log` stays the history, and its
  unique `sent` index stays as a second guard; a key already logged `sent` (also before this change) is never claimed.
- A `failed` delivery is claimed again by the next run.
- The row holds no message text. A run claims only the keys of its own scan, so an old row never sends a deadline or a
  recipient that has been removed.
- A dry run and an unconfigured channel write nothing (AGENTS.md Principle 5).

### A claim that never reports back is `unknown`, and is not sent again
The process may die, or the store may fail, between the send and the record. SMTP and Twilio give us no idempotency
key, so nobody can tell whether the message left. After `ALERT_CLAIM_TIMEOUT_SECONDS` (900) the next claim of that key
turns it into `unknown`, logs it, and writes a warning without the address; every later real run warns with the count
and the readiness check says so in Italian. A real outcome that arrives late still replaces `unknown`.

### The run for every tenant
- `TenantDirectory.tenants_with_active_deadlines()` returns tenant ids and nothing else. It is the second use of the
  read-only exception of ADR 0010 (`cross_tenant_count`: active deadlines, `SELECT` only), and the only answer that
  names tenants. Only `alerts.dispatch_all_tenants` calls it, and a test pins the callers.
- `dispatch_all_tenants` runs the existing one-tenant dispatch for each, with that tenant's deadlines, recipients and
  outbox. A tenant whose run raises is reported and the others still run.
- `python -m app.alerts.run --all-tenants` (exit 1 when a tenant failed) and the Celery task `worker.dispatch_alerts`,
  which carries no arguments and is not a job.
- A `beat` service in Docker Compose sends that task once a day at `ALERT_DISPATCH_TIME` (`HH:MM`, UTC). Unset, it
  schedules nothing. A blank or malformed value stops the start. A message not taken within 12 hours expires.

## Consequences
- Manual and scheduled runs can overlap. What another run holds counts as `skipped`; no stats key was added.
- The readiness check no longer counts claimed or `unknown` deliveries as pending.
- An outcome that cannot be stored is reported ("esito dell'invio non registrato") and the other recipients are still
  served.
- The SQLite to PostgreSQL migration (ADR 0005) copies `alert_outbox`: dropping it would send `unknown` messages again.
- Invariants: calculations, schemas, field statuses and the public signatures of CLAUDE.md §5 are unchanged; every
  outbox method takes `tenant_id` and runs in `tenant_session`; the tenant directory is the stated exception.
- **Upgrade:** restart every process that can send (UI, API, scheduled command) together. A process of the previous
  release sends without claiming. What it logged as `sent` is still respected.

## Limits that remain
- **Not exactly once.** An error raised after the provider accepted a message is recorded as `failed` and the message
  is sent again.
- An `unknown` delivery needs a person: there is no command to queue it again. A later threshold is a new key and still
  alerts, but "overdue" is the last one, so a lost overdue notice stays unsent.
- A deadline or recipient removed while a run is sending can still receive that run's message.
- Rows of deadlines that no longer apply stay `pending` or `failed`; they are never sent.
- The claim timeout compares application clocks: hosts that send need synchronised time. Skew changes when `unknown`
  is declared, never causes a second send.
- One task walks the tenants in turn and shares the `jobs` queue with ingestion and extraction: a slow mail server or a
  long job delays the alerts.
- Without Celery (single node) nothing is scheduled by the application: use the host's scheduler with `--all-tenants`.
- The `beat` health check only says that the process is running.

## Alternatives considered
- Retry an abandoned claim after the timeout: nothing is missed silently, but a message can arrive twice.
- A Redis lock around the dispatch: absent in SQLite installs, and it does not record what was sent.
- A PostgreSQL advisory lock per tenant: held during network calls, no SQLite counterpart, and it forgets on a crash.
- Store the message text in the outbox and send from there: an old row could send a removed deadline.
- A configured tenant list instead of discovery: a forgotten tenant would silently get no alerts.
- The host's scheduler only: no new service, but the container stack would still not send by itself.

## Verification
- Offline (part of `python check_health.py`): `tests/storage_contract/test_contract_outbox.py` and
  `test_contract_tenants.py`, `tests/services/test_service_alert_outbox.py` (forced interleavings) and
  `test_service_alert_scheduler.py`, `tests/worker/test_worker_alerts.py`, `tests/test_deploy_files.py`.
- Live, 2026-12-08, on a throw-away `pgvector/pgvector:pg16` server: `tests/storage_contract`, 978 passed (outbox,
  row-level security, migration and concurrency included). The waiting-claim test was then tightened and
  `test_live_concurrency.py` run again: 13 passed.
- The race tests were checked against a claim deliberately broken into read-then-write. Two fail on it: parallel claims
  of queued alerts, and the waiting claim. The other two do not: parallel claims of alerts that have no row yet, and the
  overlapping dispatch runs. Treat those two as smoke tests, not as proof of the condition on the claiming `UPDATE`.
- `beat` in a container built from this tree, with no network: it runs with `ALERT_DISPATCH_TIME` unset (empty
  schedule) and with `06:00` (one daily entry, UTC), and refuses to start on a blank or invalid value. The Compose stack
  as a whole was not started, and no real email or SMS was sent.

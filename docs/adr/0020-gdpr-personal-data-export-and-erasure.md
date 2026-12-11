# ADR 0020: Personal data export and erasure (tenant-scoped, audit-safe)

- Date: 2026-12-11
- Status: accepted (2026-12-11; implemented and committed; refinements of the invariant review in the addendum below)

## Context
`docs/pilot-setup.md` §8 item 2 said it plainly: "there is no way to answer an erasure or export request for a person, and no retention
rule". The user approved the plan on 2026-12-11 with three decisions: the audit trail stays immutable and an erased reviewer is masked
on read; `Permission.PRIVACY_MANAGE` (admin only) and two `/v1/privacy` routes; `ERASURE_KEY` is required, has no default and lives
outside the database, the backups and git.

What the platform stores about a person (audited column by column; `app/domain/privacy.py` `INVENTORY` is the machine-checked copy):

| Data | Where | Mutable | Treatment |
|---|---|---|---|
| User id (an identity-provider subject, `SUBJECT_PATTERN`, may be an email) | `users.id`, `documents.user_id`, `conversations.user_id`, `jobs.requested_by` | yes | alias, or delete |
| Chat questions and answers | `messages.content` / `content_utf8` | yes | deleted with the conversation |
| Alert address | `alert_recipients.address` | yes | row deleted |
| Alert address in history | `alert_log.recipient`, `alert_outbox.recipient`, `error`, `last_error` | yes | alias; a delivery not yet made is deleted |
| Reviewer and edited values | `review_events.reviewer_id`, `old_json`, `new_json`, `reason`, `record_key` | **no** (SQLite triggers; PostgreSQL row and truncate triggers) | retained, masked when read |
| Who asked for an erasure | `erasure_ledger.requested_by` | **no** (same triggers) | retained |
| Names inside documents | `document_pages`, `document_chunks`, `extraction_records`, `deadlines.description` (built from `label_fields`, e.g. `nominativo_dipendente`) | yes | leave with the document (removal); reported by a text search; never matched to a person |
| Names in configuration | `company_profile.rsga_name`, `technical_director`, `documents.filename`, `deadlines.source_document` | yes | reported by a text search only |

Two facts shape the design. `SUBJECT_PATTERN` admits `@`, so a reviewer id can be an email address. And `review_events` is the ISO 14001
audit trail: its triggers refuse every `UPDATE`, `DELETE` and `TRUNCATE`, and that is not to be weakened (`app/storage/CLAUDE.md`).

## Decision

### 1. A subject is named exactly, and nothing is matched by guess
- `user`: an identity-provider subject string, in one tenant. `recipient`: a channel and an address. `text`: a string to look for in
  the documents the caller names. Only the first two can be erased. A string found in free text (a name in a page, a record or a
  chat answer) is **reported** (`search_candidates`: source, document id, a location such as `page 3` or `schema/record/field`, and
  a count; never the text) and removed only by removing the document. Matching free text to a person is the operator's judgement.
- A text search has an explicit scope (`document_ids`; an empty list is nothing, never everything), a minimum of three characters, and
  compares case-insensitively as an exact substring. It also reports the company profile.

### 2. Export
`PrivacyRepository.user_footprint` / `recipient_footprint` return the rows of the subject by source table (documents with their
display names, conversations and messages, review events they wrote, jobs, ledger entries they requested; or the recipient row, its
alert log and its deliveries). Claim tokens are never exported. An export changes nothing. A subject the tenant has no rows for is
`NotFound` (another tenant's rows do not count).

### 3. Erasure: pseudonymize what is mutable, in one transaction
`erase_user`: delete the user's conversations and messages; replace the user by the alias on their documents and jobs (the alias is
registered as a user so the foreign key holds); drop the `users` row when nothing refers to it (PostgreSQL: the tenant's row; SQLite's
legacy `users` table has no tenant, so only when no row of any tenant refers to it); append the ledger entry. `erase_recipient`: delete
the recipient and its `pending` or `failed` deliveries (they must never be sent), replace the address by the alias in the alert log
and in the other deliveries, replace it inside `error` and `last_error` texts, append the ledger entry. Both lock in the documented
order (documents first, ADR 0011), run under the tenant's row-level security (ADR 0010) and are all or nothing.

**Refused, never forced** (`ErasureBlocked`, HTTP 409): a job of the user is `queued` or `running` (a job runs as the requester stored in
its row, ADR 0003), or an alert to the recipient is `sending`. Nothing is changed.

### 4. The alias is keyed
`subject_alias` = `erased:` + 32 hex of `HMAC-SHA256(ERASURE_KEY, JSON[tenant, kind, subject, nonce])`. The tenant is part of it, so one
subject in two tenants has two unrelated aliases. A user's alias is deterministic (the audit trail can be masked); a recipient's
carries the ledger id as nonce, so erasing an address that was added again never collides with the unique alert keys. The key is
`ERASURE_KEY` (at least 32 bytes), read on every call, with no default and no generation; unset, blank or short is
`ErasureNotConfigured` (HTTP 503) and nothing is changed. With the key and a candidate address anyone can recompute its alias:
keep the key out of the database, the backups and git.

### 5. The audit trail is never written; an erased reviewer is masked when read
`review.list_audit_events` (the only reader of `review_events` outside the repositories) passes its result through
`privacy.mask_reviewers`: an event written up to the erasure by an erased user shows the alias as `reviewer_id`. A person who comes
back is not masked retroactively (the event time is compared with the erasure time). With no erasure in the tenant no key is needed.
With one and no key the read **fails** with `ErasureNotConfigured` instead of showing an erased id.

### 6. The ledger
`erasure_ledger` is append-only (triggers like `review_events`), tenant-scoped, under forced row-level security, and migrated by
`python -m app.storage.migrate`. A row holds the kind, the alias, who asked, when and counts per table (`retained_review_events`
included). It never holds the erased value. When an administrator erases themselves, `requested_by` is their alias.

### 7. Surface
`POST /v1/privacy/export` and `POST /v1/privacy/erasure`, both `Permission.PRIVACY_MANAGE` (admin only; no other role changed). POST
with the subject in the body, because an email in a URL ends up in access logs. Requests are strict: `kind` is `user`, `recipient`
or `text` (erasure: not `text`), a recipient has its channel and nothing else has, a text has its documents and a length. The erasure
answers with a receipt: the alias, the ledger id, the counts, the codes of what stays (`review_events`, `backups`, `logs`,
`model_provider`) and a fixed Italian notice. The service layer logs the kind, the alias and the counts, never the subject.

### 8. Document removal also redacts deadline descriptions
`mark_removed` now replaces `deadlines.description` of the removed document's deadlines with `[rimosso]` in the same transaction. The
description was built from field values (for example an employee's name) and stayed in an inactive row. The deadline id and the alert
history are untouched.

## Consequences
- **Retention versus erasure.** The raw `reviewer_id`, the edited values and the reasons stay in `review_events`, in every backup and in
  `erasure_ledger.requested_by`. The API masks the reviewer; the database does not. That retention is justified as audit and compliance
  record keeping; **whether it falls under Art. 17(3) GDPR is for the controller's data protection officer to confirm, and this ADR does
  not decide it.** With an opaque `sub` (the Keycloak trial default) the stored value identifies nobody once the identity provider's
  account is deleted; with an email-like claim the address itself stays. Physical erasure would need an indirection written into new
  events (a random alias per user and a deletable mapping); it cannot reach rows already written without weakening the trigger, which
  is refused. Not built.
- **Residuals that an erasure does not touch** (also in the receipt): existing backups (they hold the erased data until they expire;
  there is still no retention rule or schedule, ADR 0019); existing log files (a dry-run alert logs addresses at INFO,
  `app/alerts/dispatcher.py`, found here and not changed); text already sent to the model provider; conversations of other users or
  pages and records that merely mention a person (document removal is the tool); `documents.filename` and `deadlines.source_document`
  of removed documents; `jobs.params_json`, `result_json` and `error_message` (classified as content); the identity provider's own
  account, which the controller must delete, otherwise the person can sign in again and starts new data under the same id.
- **After a restore from a backup, erasures made since that backup are back.** The controller keeps its own record of requests and
  repeats them; the ledger in the restored database only knows the erasures made before the backup was taken. A tenant-wide offboarding,
  a retention schedule and a per-tenant restore are not built.
- **The key is permanent.** A new key changes every alias: earlier erasures would no longer be masked and earlier aliases could not be
  recognised. Losing it makes every audit read of a tenant that has erased a user fail closed until it is restored.
- **A re-added address is sent alerts again** that were already sent before its erasure, because the log entries now hold the alias.
- A dispatch that loaded its recipients before an erasure can still enqueue one delivery to the erased address (the recipient row is
  gone, so the next run cannot). Run an erasure when no dispatch is running, or check the outbox afterwards.
- PostgreSQL also finds a user that has only a `users` row (no document, conversation, job or event); SQLite cannot, because its `users`
  table has no tenant.
- Invariants kept: `review_events` and `erasure_ledger` are append-only (a test scans the SQL of both repositories for any write other
  than the ledger insert); every method carries `tenant_id` and an unknown or foreign subject is "not found"; every PostgreSQL method
  runs in `tenant_session`; the table is in `_PROTECTED`; additive schema only; no model call; no new dependency (`hmac` is stdlib);
  `app/storage/` imports nothing new, the router makes one service call.
- A new column or table fails `tests/test_privacy_inventory.py` until it is classified in `app/domain/privacy.py`.

## Addendum 2026-12-11: findings of the invariant review (all low severity)
1. **`NotFound` names no subject.** `erase_user` raised `user '<id>' not found`, and the API returns `str(exc)`, so a subject
   that may be an email address was echoed to the caller (and into a log line on a server error). Both backends now raise the
   fixed `user not found`, as `erase_recipient` already did. An unknown subject and a subject of another tenant give the same
   answer. The messages of `documents.add` and `conversations.create` (`user '<id>' does not exist`) are unchanged: they are
   reached with the caller's own identity, not with a subject named by an administrator.
2. **A user row with no other activity.** PostgreSQL scopes `users` by tenant, so a bare row is a subject: it is exported, and
   erasing it deletes the tenant's row (`users: 1`) and leaves the same id in another tenant. SQLite's legacy `users` table has
   no tenant, so a bare row belongs to nobody: footprint empty, erasure `NotFound`, row untouched. This was already written
   under Consequences; it is now pinned by `test_a_user_row_without_any_other_activity_is_found_only_where_users_have_a_tenant`
   and `test_a_user_row_of_another_tenant_is_not_found_and_stays` (every backend).
3. **PostgreSQL lock gap.** `erase_user` locked only the user's documents. Under READ COMMITTED a writer could still slip in
   between its reads and its writes: a job created after the active-job check was queued and then renamed to the alias (it
   would run as the alias), and a conversation or document inserted after the sections were read made the final `DELETE FROM
   users` fail with a foreign key error. `jobs.requested_by` has no foreign key (a schema change was not wanted), so the row
   lock alone cannot hold job creations back. The fix, in the lock order **documents, advisory lock, `users` row, dependent
   rows** (ADR 0011 stays valid: no other writer takes either of the new locks while it holds a document):
   - `app/storage/pg_locks.py`: a transaction-scoped advisory lock keyed by the hash of `["user", tenant, user_id]`. `erase_user`
     takes it exclusively, `jobs.create` shared (job creations never wait for each other, only for an erasure of their user).
   - `erase_user` then takes the `users` row `FOR UPDATE` before it reads anything. Writers tied to the row by a foreign key
     (documents, conversations) wait on it.
   - `documents.add` and `conversations.create` check the user with `FOR KEY SHARE`: after waiting for an erasure that deleted
     the row they find no user and raise `NotFound`, instead of failing at the insert with a foreign key violation.
   A document added for the user between the first document lock and the user lock is not locked in id order, but nobody else can
   hold it (its writers need an id that is not committed yet), and the `UPDATE` that renames the documents sees it.
   After an erasure, a job created by the same person is an ordinary new request under their id (the person came back); the
   erasure does not reach it. A hash collision of two subjects only makes them wait for each other.
   **Proof:** `tests/storage_contract/test_live_concurrency.py` (opt-in, a real server): five tests that pause the erasure, or a
   job creation, while it holds its locks and watch the other side wait, plus a 15-round race. Each of the five locks was removed
   in turn and at least one test failed every time; SQL shape offline in `tests/test_storage_pg_privacy.py`. SQLite needs no lock
   (`BEGIN IMMEDIATE`).

## Alternatives considered
- Lock the whole `jobs` table, or the tenant, in `erase_user`: rejected, it stops every job creation of the tenant for one
  person's erasure.
- A foreign key from `jobs.requested_by` to `users`: rejected for now, it changes the schema and the migration, and the
  advisory lock gives the same guarantee.
- Update `reviewer_id` through a privileged function or a trigger bypass: rejected, it weakens the audit trail the whole table exists for.
- Mask in the repository (`list_events` returning aliases): rejected, repositories store and return; the service reads the ledger.
- A random alias per erasure for users: rejected, masking needs to recognise the subject from the stored id, which needs a function of it.
- An unkeyed hash of the subject: rejected, an email address can be guessed and hashed back.
- Erasing a person found in free text by name: rejected, it would guess.
- Deleting the audit rows of a removed document: rejected, same reason as the first.
- A CLI instead of an API: rejected by the user's choice; the API is admin-only and the same service is callable from a CLI later.

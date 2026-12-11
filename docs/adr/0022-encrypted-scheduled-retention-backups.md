# ADR 0022: Encrypted, scheduled, retention-managed backups with an optional off-host copy

- Date: 2026-12-11
- Status: accepted (2026-12-11; the user approved the plan and its five open questions on 2026-12-11; implemented, not yet committed)

## Context
ADR 0019 built backup and a rehearsed restore (`python -m app.storage.backup_cli`) and left four things open, ranked in
`docs/pilot-setup.md` §8 item 3: no schedule, no copy off the host, no retention, and archives in clear text ("left to the disk or
volume", ADR 0019 "Alternatives considered"). The user decided on 2026-12-11 to close all four. An archive holds every tenant's
personal data, so a stolen disk, a copied folder or an off-host bucket must not expose it, and an altered archive must not be restored.

Facts that shaped the design:
- `cryptography==50.0.1` is already a pinned runtime dependency (`requirements.txt`, via `PyJWT[crypto]`): no new dependency.
  `app/storage` may import only the stdlib (`tests/test_storage_tenancy.py`), so one module gets one scoped allowance.
- The application image has no PostgreSQL client and no docker CLI. The tool reaches PostgreSQL through `docker compose exec` run on
  the host (ADR 0019), so a scheduler *container* would need the Docker socket (root on the host) or a new image.
- `BACKUP_DATABASE_URL` already must stay out of `.env` because compose hands `.env` to every application container. The encryption
  key and the off-host credentials have the same constraint.

## Decision

### 1. Encryption at rest: a container around the unchanged `.tar.gz`
- The archive inside is exactly what ADR 0019 writes (`manifest.json` + files, `FORMAT_VERSION` 1). Encryption wraps it, so the
  checksum layer, the member rules and every existing test stay as they are.
- `BACKUP_ENCRYPTION_KEY` (a random string of at least 32 bytes, like `ERASURE_KEY`) or `BACKUP_ENCRYPTION_KEY_FILE` (a path to a
  file holding it). Setting both, a blank value, a short key, an unreadable file, or a key equal to `ERASURE_KEY` stops the call.
  Read on every call; never put in a message. **Never in `.env`** (the tool refuses to start if `.env` defines it, or an
  `RCLONE_*` / AWS credential), never in an archive, the database, a log line or an application container.
- Format (`app/storage/backup_crypto.py`, the only module that imports `cryptography`): a 48-byte header (magic `DPBKENC`, version,
  chunk size, a random 32-byte salt, a 4-byte key id) followed by 1 MiB chunks of AES-256-GCM. The key of an archive is
  HKDF-SHA256(master key, salt), so every archive has its own key. The nonce of a chunk is its counter plus a *last chunk* flag, and
  the header is authenticated (AAD) with every chunk (every header field is also bound by the key derivation, the chunk splitting or an
  explicit check, so the AAD is defence in depth that no test can tell apart: removing it was tried and no test failed): a flipped byte, a reordered or duplicated chunk, a truncation (even exactly at
  a chunk boundary), appended bytes and a changed header are all refused. The key id is a truncated HMAC of the key: it lets the tool
  say "another key" instead of "damaged", and reveals nothing usable.
- Writing streams the tar into the encrypting writer: the plaintext archive never touches the disk. Reading authenticates the whole
  stream into a scratch file first; nothing is parsed, listed or restored before every chunk has authenticated. Whether an archive is
  encrypted is decided by its magic bytes, never by its name (`<kind>-<stamp>.tar.gz.enc` is only the convention the retention
  scan and humans use).
- `verify` and `restore` take the key from the configuration. An encrypted archive without a key is a configuration error (exit 2);
  a wrong key or a tampered archive is refused (exit 1) before the target is touched. **While a key is configured a plain archive is
  refused** by `verify` and `restore` unless `--allow-unencrypted` is passed (it has checksums, which catch damage, but no
  authenticity: whoever can write the folder could alter an archive and its manifest together).
- `backup` encrypts whenever a key is configured and writes a plain archive, with a warning, when none is (as in ADR 0019).

### 2. Retention: `backup_cli prune` and `app/storage/backup_retention.py`
- `BACKUP_RETENTION_COUNT` (keep the newest N valid archives) and `BACKUP_RETENTION_DAYS` (keep every archive younger than N days).
  A blank, zero, negative or non-numeric value stops the call, it never becomes "keep everything" or "delete everything". With
  neither set nothing is pruned. With both, an archive is kept if either rule keeps it (the union: the safer reading).
- Deterministic: the order and the age come from the UTC stamp in the file name and the injected clock, never from mtime or
  directory order. Each kind (`sqlite`, `postgres`) is pruned on its own.
- **Only a verified archive is ever deleted.** Verified means decrypted (with the key) and every member checked against the manifest.
  An archive that fails (damaged, tampered, another key) is never deleted and never counted as valid; it is reported at WARNING.
  The newest valid archive is always kept, even when it is older than the window; if a kind has archives and none is valid, nothing
  is deleted and the command fails (exit 1). Only regular files named `<kind>-<stamp>.tar.gz[.enc]` are looked at: `.part` files,
  symbolic links, directories and other names are left alone. `--dry-run` lists what would go.
- Retention is also the expiry of erased personal data in backups (ADR 0020 leaves backups untouched): the window is now a number
  the operator can state to a data protection officer.

### 3. Scheduling: `backup_cli sqlite run` / `postgres run`, from the host's scheduler
- One command is the scheduler entry point: take the backup, **verify it** (a full decrypt and checksum pass), copy it off the
  host, prune, then write `<output-dir>/.last-success-<kind>` (UTC time, nothing else). A failed backup or a new archive that does not
  verify stops the run (the file is kept for inspection); the copy and the pruning are **independent** (each is attempted even when
  the other failed, so a remote that is down cannot let the disk fill, and a pruning that cannot delete cannot keep the new archive
  from leaving the host) and either failing fails the run. The marker is written only when every step passed, so a monitor can
  alarm on a marker that is too old. A lock file in the output folder
  refuses two overlapping runs (a crash leaves it: the next run says which file to remove, it never guesses). Exit codes are those of
  the tool: 0, 1 refused or failed, 2 could not start. `run` without a key is refused unless `--allow-unencrypted`.
- The scheduler is the **host's**: cron or a systemd timer on Linux, Task Scheduler (`schtasks`) on Windows, with the recipes in
  `README.md` and `docs/pilot-setup.md`. The secrets live in a root-only environment file or `BACKUP_ENCRYPTION_KEY_FILE`, outside the
  repository and outside `.env`.
- **No compose scheduler service and no Docker socket** (decided 2026-12-11): the image has no PostgreSQL client, and a container with
  the socket or the administrator's password is exactly what the `.env` rule exists to avoid. `docker-compose.yml` is unchanged and a
  test pins that no compose file defines a `BACKUP_*` or `RCLONE_*` variable.

### 4. Off-host copy: `rclone` (optional, external)
- `BACKUP_OFFSITE_REMOTE=<remote>:<path>` names a remote already configured in rclone (S3-compatible, SFTP, ...). The tool only ever
  runs `rclone copyto --immutable` (never overwrites) and `rclone lsjson` (to compare the size with the local file). It **never runs
  `delete`, `sync`, `purge` or `move` on the remote**: expiry there is the bucket's lifecycle rule, so a stolen write-only credential
  cannot erase the history. Only an encrypted archive is ever sent; a plain one is refused.
- Credentials live in rclone's own config file or `RCLONE_*` variables of the scheduler's shell, never in `.env`, an argument, a log
  line or the archive. The remote string is validated (no embedded credentials, no on-the-fly connection string, no URL). The
  caller's `BACKUP_ENCRYPTION_KEY`, `BACKUP_DATABASE_URL` and `PG*` are not passed to rclone.
- A failed copy fails the run and keeps the local archive. `rclone` is an external program like `pg_dump`, not a Python dependency.

## Consequences
- A pilot can have a daily encrypted backup that is verified, pruned and copied off the host, and an operator can tell when it stopped
  (`.last-success-*`).
- **A lost key means unrecoverable backups.** The key must also be stored offline (a password manager or a safe), apart from the host
  and apart from the archives; `docs/pilot-setup.md` says so.
- Key rotation is a follow-up: until it exists, rotating means new archives use the new key and an old archive needs the old key until
  it expires. `restore` takes one key, so an operator restoring an older archive sets the key it was made with (the message names the
  key id of the archive).
- Costs: retention verifies every archive it may delete (a full decrypt of each; usually one per run) and, when `BACKUP_RETENTION_COUNT`
  is set, every archive of the keep window; `restore` and `verify` need scratch space for one decrypted archive.
- A plain archive that already exists stays restorable (`--allow-unencrypted`) and prunable.
- Invariants: AGENTS.md Principle 4 (SQLite through `get_db_path()` and read-only; PostgreSQL through the administrator's client
  programs; `review_events` and `erasure_ledger` are copied verbatim and the round-trip tests prove their triggers survive a
  restore; no row is written or deleted by retention), Principle 5 (a restore still ends with the reminder about alerts; `run` never
  starts one), Principle 6 (tests only added; one allowance line in the layering guard). CLAUDE.md §5: no tenant id, count, URL or
  secret in a manifest or header; no new runtime dependency (`cryptography` was pinned; `rclone` is optional and external); no new
  endpoint or permission.
- Still open, stated plainly: key rotation and re-encryption (a follow-up); the key must be kept offline by the operator (lose it and
  no archive can be read); no per-tenant restore; the vector store of a SQLite install is only consistent with the application
  stopped (unchanged); the off-host copy was exercised against a fake `rclone` only, and rclone's `lsjson` on a single file path
  (the size check) was not seen working; remote retention depends on the bucket's lifecycle rule being set; the run lock is not
  self-healing after a crash; an unverifiable archive left in the folder is reported at WARNING on every prune, never deleted;
  nothing alerts when `.last-success-<kind>` goes stale (the operator wires that); the archives of a pilot's own volume and host
  scheduler were not rehearsed.

## Alternatives considered
- Encrypting with the disk or volume (ADR 0019's choice): does not protect a copied archive, an off-host copy or a backup folder
  read by another account, and gives no tamper detection.
- `gpg` or `age` as external programs: another binary for every restore, and key handling that is harder to keep out of `.env`.
- Fernet (`cryptography`): reads the whole archive into memory; archives with a Chroma folder or a large dump can be gigabytes.
- One AES-GCM call over the whole archive: the same memory problem, and a 2^32-message limit per key is avoided anyway by a key per archive.
- A compose scheduler service: needs the Docker socket or a new image with the administrator's password (see §3).
- `boto3` for the off-host copy: a new runtime dependency (CLAUDE.md §5) and credentials inside our process; `rclone` covers S3-compatible
  targets and more with no new Python dependency.
- Pruning the remote from the tool: the credential would need delete rights, which defeats an append-only bucket.
- Retention by file modification time: a restore from the off-host copy or a `cp` would change it; the stamp in the name is stable.
- Counting unverified archives toward the retention count: an invalid newest archive would silently shrink the number of good backups.

## What was run
All on 2026-12-11, on the final tree; `assistant.db` was not touched (the suite uses `isolated_database`).
- Gate: `python check_health.py` exit 0: 3595 tests collected, 8 `e2e` deselected, all offline tests passed (was 3400 in CLAUDE.md: +195),
  mypy strict clean on 134 source files (was 130: the four new modules). The invariant review (`invariant-reviewer`) passed; its five low
  findings were fixed (the backup tool looked at the developer's real `.env` in tests; `**/*.key` was missing from `.dockerignore`;
  `TEST_*` reached rclone's environment; a key given as a variable was not stripped like one from a file).
- Mutation check of the container: replacing the last-chunk flag by a constant made the truncation-at-a-chunk-boundary and the
  unfinished-writer tests fail, as they should. Removing the header from the associated data changed no test (see §1).
- Live PostgreSQL, a scratch `pgvector/pgvector:pg16` container, `TEST_DATABASE_URL` and `TEST_PG_DOCKER_CONTAINER` (the client programs
  ran inside the container): `tests/storage_contract/test_live_backup_restore.py` gave 8 passed, the 5 of ADR 0019 and 3 new: an
  encrypted round trip (back up, drop the database, restore, every row of both tenants, the vectors, forced row-level security, and
  `UPDATE`/`DELETE` on `review_events` and `erasure_ledger` still refused by their triggers; the archive holds neither the dump
  header nor the seeded text), a wrong key and a tampered archive leaving the live database exactly as it was, and `postgres run` twice
  (the older archive pruned, the marker written, the newest archive restored into a copy with the row-level-security check passing).
  The rest of the live contract suite was not rerun: nothing outside the backup tool changed.
- **Not run:** a real `rclone` or remote (the container image was not pulled; rclone is not installed on the test host): the off-host
  copy was tested against a fake only; a real host scheduler (cron, a systemd timer, Task Scheduler) and the pilot's own volume; Windows
  ACLs on the wrapper and the key file; a restore with the key retyped from an offline copy.

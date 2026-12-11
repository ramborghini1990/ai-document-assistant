# ADR 0019: TLS reverse proxy, backup and restore, and API rate limiting for the pilot

- Date: 2026-12-10
- Status: accepted (2026-12-10; implemented, not yet committed). Encryption of archives, schedule, retention and off-host copy: superseded in part by ADR 0022.

## Context
`docs/pilot-setup.md` §8 ranked what a pilot with real users still lacked: no TLS (1), no backups with a rehearsed restore (3) and no
rate limiting (5). The stack spoke plain HTTP on localhost only (`docker-compose.yml`, ADR 0006), a restore had never been run, and the
API only capped the size of an upload (`api/limits.py`). The user approved, on 2026-12-10: one pinned Caddy 2 service in an optional
overlay, backups written for their owner only with encryption left to the disk, and limits of 600 requests a minute per address and
300 per caller, on by default.

## Decision

### 1. TLS: an optional overlay, `docker-compose.tls.yml`
- `docker-compose.yml` is unchanged (still six services, still `127.0.0.1` by default; its tests are untouched). The overlay adds one
  service, `proxy` (`caddy:2.10.2-alpine`), and one `command` for `api`. `deploy/proxy/Caddyfile` routes `/v1/*`, `/health` and
  `/health/*` to the API and everything else to the UI (Streamlit's WebSocket needs no setting). `/docs` and `/openapi.json` are not
  forwarded.
- **The proxy has its own bind address** (`PROXY_BIND_ADDRESS`, default `127.0.0.1`). Exposing the platform means setting that and
  leaving `BIND_ADDRESS` alone, so the plain API and UI ports never leave localhost. A test pins this against the merged files.
- **Client identity is forwarded safely.** The proxy replaces `X-Forwarded-For` (it does not append to what the client sent). The API
  runs `uvicorn --proxy-headers --forwarded-allow-ips <the proxy's address>`: the overlay fixes the compose subnet and gives the proxy a
  fixed address, so exactly one peer is trusted (never `*`, never a range). Nothing in our code reads a forwarded header.
- TLS is `internal` (Caddy's own CA) by default for trials; the operator's certificate and key (`PROXY_TLS=/certs/tls.crt
  /certs/tls.key`, in the git-ignored `deploy/proxy/certs/`) or ACME (`PROXY_TLS=<e-mail>`) for a pilot. `Strict-Transport-Security`
  defaults to `max-age=0` so a trial on `localhost` pins nothing; the operator sets a year once the certificate is real.
- The proxy runs read-only, with all capabilities dropped but `NET_BIND_SERVICE` and `DAC_READ_SEARCH`, and receives no `env_file`.

### 2. Backup and restore: `python -m app.storage.backup_cli` (`backup.py`, `pg_backup.py`)
- **One archive format** for both stores: `.tar.gz` with `manifest.json` (format version, kind, UTC time, sha256 and size of every
  file, store-specific versions) and the files it lists. No tenant id, count, URL or password in it. Written `0600` in a `0700` folder;
  never overwrites an archive; appears under its name only when complete. Encryption is left to the disk or volume.
- **SQLite and Chroma:** the database is copied with SQLite's online backup API from a read-only connection (consistent while the API
  writes). Chroma's folder is read in place and the backup is refused if any file was added, removed or changed meanwhile (a torn
  copy of the vector store would look like a good backup). Restore verifies the whole archive in a scratch folder (member names, types,
  checksums, format, kind) before it touches the target; a target that exists needs `--force` and is then moved aside, never deleted;
  stale `-wal`/`-shm` files go aside with it; the swap is rolled back if a step fails.
- **PostgreSQL:** `pg_dump --format=custom`, `pg_restore --single-transaction --exit-on-error` and `psql`, run as the **administrator**
  (`BACKUP_DATABASE_URL`), never as the application role: row-level security (ADR 0010) hides rows from that role, so its dump would be
  partial and look complete. The tool refuses any role that is neither superuser nor `BYPASSRLS`, and never passes
  `--enable-row-security`. The connection travels in `PG*` variables (never on a command line; the caller's own `PG*` are not
  inherited), and the programs run on the host or inside the `postgres` container (`--docker-service`, `--docker-container`), where the
  versions match. A restore goes into an empty or newly created database (`--create-target`, for rehearsals) or replaces the objects
  of the dump (`--replace`), and ends with `verify_row_security`: row-level security enabled **and forced** on every table of
  `pg_schema.PROTECTED_TABLES`, both policies, the `vector` extension, and no table owned by a role that bypasses the policies. A restore
  that fails this says not to start the application. `pg_restore`'s messages can quote rows and are logged at DEBUG only.
- **`BACKUP_DATABASE_URL` must not be in `.env`:** compose passes every setting of `.env` to the application containers, and the URL
  holds the administrator's password. The tool refuses to start if `.env` defines it; the README says to export it in the shell.
- Whole installation only. There is no per-tenant backup or restore and no API endpoint for either (it would need a new permission).
- After a restore, `beat` and the worker stay stopped until `app.alerts.run --all-tenants --dry-run` has been read: alerts sent after the
  backup are not in the restored log and would be sent again (AGENTS.md Principle 5).

### 3. Rate limiting: `api/ratelimit.py`
- Two token-bucket limits, configurable and on by default: per client address (`API_RATE_LIMIT_PER_IP_PER_MINUTE`, 600) in a pure ASGI
  middleware that is outermost, so it runs before authentication and before an upload body is read; and per caller
  (`API_RATE_LIMIT_PER_CALLER_PER_MINUTE`, 300), keyed by the verified tenant and user, as a route dependency listed after
  `get_principal`. `API_RATE_LIMIT_ENABLED=false` is the only way off; a blank, zero or non-numeric value stops the start.
- A refusal is `429` with the usual envelope (`code: rate_limited`, `details: {scope, retry_after_seconds}`) and `Retry-After`;
  `ApiError` gained an optional `headers` keyword for it. `/health` and `/health/ready` are exempt (the container healthcheck).
- The address is `scope["client"]` and nothing else; an IPv6 client counts as its /64. The table of buckets is bounded (idle buckets
  first, then the least recently used), so rotating addresses cannot grow it.
- Limits sit beside RBAC and tenancy: no permission, role or route changed, and a refused request is still a 403 or 404 as before.

## Consequences
- The pilot can be served over HTTPS without touching the base stack; the per-IP limit and the logs see the real client address behind
  the proxy (shown with a real proxy, below).
- A backup can be taken and a restore rehearsed in a new database, with the proof that row-level security survived. Restores of an
  older snapshot need the alert precaution above.
- **Residual risks, stated plainly:** counters are in memory of one API process (several processes or replicas multiply the limits);
  the Streamlit UI is not rate limited and there is no per-tenant budget for the model; on Docker Desktop every client looks like the NAT
  gateway, so the per-IP limit is shared there (a Linux host sees real addresses); archives hold personal data unencrypted; a backup of
  the vector store of a SQLite install is only consistent with the application stopped (the tool detects a change and refuses, but
  cannot make the writers stop); no schedule, retention or off-host copy exists; a real CA certificate, ACME and the OIDC redirect on an
  `https://` host were not run.
- Invariants: AGENTS.md Principle 4 (SQLite only through `get_db_path()` and read-only; PostgreSQL's second route, the client programs,
  is the administrator's and is recorded here and in `app/storage/CLAUDE.md`), Principle 5 (alerts), Principle 6 (new tests only; the
  deploy tests are not edited); CLAUDE.md §5 tenancy (the manifest returns no cross-tenant fact), identity (the caller key is the verified
  principal) and "no new dependency" (none added; the proxy service was approved).

## Alternatives considered
- nginx or Traefik for the proxy: nginx has `limit_req` for the UI but needs hand-written TLS and WebSocket settings; Caddy's defaults were enough and rate limiting lives in the API.
- A library such as `slowapi`, or Redis-backed counters: a new dependency (and the API importing Redis) for a single-process stack; revisit with several API processes.
- Reading `X-Forwarded-For` ourselves: our code would decide whom to trust; uvicorn's tested mechanism with one trusted peer is smaller.
- `--forwarded-allow-ips '*'`: anything that reaches the API port could spoof its address and escape the limit.
- Backing up as the application role: a partial dump that looks complete.
- A file-level copy of `postgres_data`: needs the database stopped, is tied to the server version, and is not restorable into another database for a rehearsal.
- Plain-SQL dumps and `psql` for restore: no single transaction with selective `--clean`, no check of the archive before it runs.
- `pg_dump --enable-row-security` as a restricted role: dumps only what the policies show.
- A backup endpoint in the API: a new permission (ask first) and the administrator's credentials in the application.
- Encrypting archives in the tool (AES-GCM with the pinned `cryptography`): adds key management and the risk of an unrecoverable backup; left to disk encryption by decision.

## What was run
All on 2026-12-10, on the final tree, with `ASSISTANT_DB_PATH` pointing at a scratch file (`assistant.db` was not touched).
- Gate: `python check_health.py` exit 0: 3067 passed, 8 `e2e` deselected (was 2923; +144), mypy strict clean on 120 source files (was 116).
  A first gate run failed one test, the existing guard `test_pg_statements_use_percent_s_and_never_interpolate_values`: `pg_backup.py`
  interpolated table names into SQL. The code was changed (catalog queries filtered in Python), the guard was not.
- Live contract suite on a scratch `pgvector/pgvector:pg16` server (`TEST_DATABASE_URL`): `python -m pytest tests/storage_contract -q`
  gave 1127 passed in one pass, including the five tests of `test_live_backup_restore.py`: in-place round trip (two tenants, row
  snapshots, chunk count, vector search, forced RLS and the append-only trigger), rehearsal restore into a new database, `--replace`,
  a failed restore leaving the database as it was (with a dependent view), and refusal of the application role.
- Stack: a real compose project (`docker-compose.yml` + `docker-compose.tls.yml`, scratch directory, test credentials only) reached
  healthy for `postgres`, `redis`, `api`, `ui` and `proxy`. HTTPS worked with Caddy's local CA; `/health` gave 200 and `/v1` without a
  token 401. With the per-IP limit at 5, a spoofed `X-Forwarded-For` gave the same 401 x5 then 429 both direct to the API and through
  the proxy; the 429 body and `Retry-After` were as specified and `/health/ready` stayed 200.
- Not run: a real CA certificate or ACME, the OIDC redirect on an `https://` host, a Linux host (real client addresses), several API
  processes.

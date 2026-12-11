# Pilot setup: sign-in, stack, smoke test

For whoever installs the platform for a pilot. What is **proven** and what is **not** is stated at each step; the last
section lists what a pilot with real users still lacks, by risk.

Decisions behind this: `docs/adr/0009-authentication-rbac.md` (API tokens), `0013-ui-authentication-and-rbac.md` (UI sign-in),
`0018-pilot-identity-provider-trial.md` (the Keycloak trial). Day-to-day Docker settings: `README.md`, "Run with Docker Compose".

## 1. How sign-in works (read this first)

The platform **does not store users or passwords**. An identity provider (IdP) signs people in and issues an access token;
the API and the UI only verify it. Whoever runs the IdP decides who exists, which company (tenant) they belong to and which
role they have. Nothing in this repository creates users.

| The token must carry | Setting | Trial value (Keycloak) |
| :--- | :--- | :--- |
| `iss` = the IdP's exact issuer URL | `AUTH_ISSUER` | `https://localhost:8443/realms/pilot` |
| `aud` containing the API's identifier | `AUTH_AUDIENCE` | `document-platform-api` |
| a signature checkable with the IdP's keys (RS256 or ES256) | `AUTH_JWKS_URL` (or `AUTH_PUBLIC_KEY_FILE`) | `https://keycloak:8443/realms/pilot/protocol/openid-connect/certs` |
| the company: one claim per user, or one fixed value | `AUTH_TENANT_CLAIM` (`tenant_id`) or `AUTH_STATIC_TENANT_ID` | claim `tenant_id` |
| who the person is (audit trail) | `AUTH_USER_CLAIM` (`sub`) | `sub` |
| role(s): `admin`, `rsga`, `auditor`, `viewer`, exact spelling | `AUTH_ROLE_CLAIM` (`role`; a dotted path works) | `realm_access.roles` |

Roles and what each may do: README, "API authentication and roles". A token with no recognised role, no tenant or the wrong
audience is refused (403/401), never defaulted.

Two ways to sign in at the UI, both on the same page: **the button** (OIDC redirect, needs `.streamlit/secrets.toml`) and
**pasting an access token**. The button is what users should get.

## 2. Option A: trial with a real Keycloak (proven)

A Keycloak server is added to the stack from a second compose file. It is a real OpenID Connect provider, not a mock, but it
runs in development mode with an in-memory database and a self-signed certificate: **a way to prove the flow and to demo,
not a production identity system.** For the pilot itself use your company's IdP (section 3), or a Keycloak you operate
properly.

Prerequisites: Docker Desktop, Python with this repository's `requirements.txt` installed (the setup script uses
`cryptography` and `certifi`), and `GEMINI_API_KEY` in `.env`.

```bash
# 1. In .env: POSTGRES_PASSWORD, POSTGRES_APP_PASSWORD, GEMINI_API_KEY (README table). No AUTH_* needed: the override sets them.
# 2. Once: certificate, realm, client secret, test users and their passwords, all generated on this machine
python deploy/keycloak/setup.py --keycloak-port 8443 --ui-port 8501
# 3. Start with the SAME ports
docker compose -f docker-compose.yml -f docker-compose.keycloak.yml up -d --build --wait
```

> **Windows:** start Compose from a path with an **upper-case drive letter** (`cd D:\project`, or
> `docker compose --project-directory D:/project -f D:/project/docker-compose.yml ...`). From `d:\project` the build fails
> with `additional privileges requested: pass "--allow=fs.read=Dockerfile"` (observed: the same files build with `D:/` and fail with `d:/`;
> the cause inside Compose's bake step was not investigated further). Do not "fix" it by switching the check off.

Then open `http://localhost:8501`, press **Accedi con il provider aziendale**, accept the browser's warning for the
self-signed certificate of Keycloak (once), and sign in. Users and passwords are in
`deploy/keycloak/generated/pilot.json` (git-ignored, never commit):

| User | Role | Company (tenant) |
| :--- | :--- | :--- |
| `pilot-admin` | `admin` | `pilot` |
| `pilot-viewer` | `viewer` | `pilot` |
| `other-admin` | `admin` | `other` (to check that companies cannot see each other) |

Keycloak's own console: `https://localhost:8443`, administrator `admin`, password in
`deploy/keycloak/generated/keycloak.env`. Users made there need the realm role and the attribute `tenant_id`.

Why the files look the way they do: the browser reaches Keycloak at `https://localhost:8443`, the containers at
`https://keycloak:8443`. The token's `iss` is the browser's address (`KC_HOSTNAME`); the containers fetch keys from their own
(`AUTH_JWKS_URL`), and trust the self-signed certificate through `SSL_CERT_FILE` (public roots plus ours: that variable
replaces a process's roots, and the model API needs its own). The verifier accepts `http://` only for localhost, hence TLS.

## 3. Option B: your company's identity provider (settings proven only with Keycloak)

What to do at the provider, whichever it is:

1. **Register the API** and note its identifier: that is `AUTH_AUDIENCE`. Access tokens must contain it in `aud`.
2. **Register a web application** (authorization code flow) for the UI:
   redirect URL `https://<ui-host>/oauth2callback` (the same string as `redirect_uri` below; `http://` is accepted by
   providers for `localhost` only), and note the client id and secret.
3. **Add claims to the access token**: the company (`tenant_id`, or use `AUTH_STATIC_TENANT_ID` for a single company), and
   the role(s) with the exact names `admin`, `rsga`, `auditor`, `viewer`.
4. Note the **issuer** (exactly as it appears in `iss`, mind a trailing slash and a `/v2.0`), the **JWKS URL** (`jwks_uri`
   in the provider's `/.well-known/openid-configuration`) and the **discovery URL**.
5. Create two test users in two companies, one `admin` and one `viewer`, and run the smoke test (section 5).

Block for `.env` (the same names `.env.example` should carry; I could not edit that file, see "Open points"):

```ini
# --- Sign-in (ADR 0009, 0013): how the API and the UI verify tokens. Required with PostgreSQL (the Docker stack).
AUTH_MODE=jwt
AUTH_ISSUER=https://idp.example.com/realms/acme          # exact `iss` of the access tokens
AUTH_AUDIENCE=document-platform-api                      # the value that must be in `aud`
AUTH_JWKS_URL=https://idp.example.com/realms/acme/protocol/openid-connect/certs   # https only; or AUTH_PUBLIC_KEY_FILE, not both
# AUTH_ALGORITHMS=RS256                                  # RS256/384/512, ES256/384
AUTH_TENANT_CLAIM=tenant_id                              # or: AUTH_STATIC_TENANT_ID=acme (one company); not both
# AUTH_USER_CLAIM=sub                                    # unique, never reassigned: the audit identity
AUTH_ROLE_CLAIM=roles                                    # claim with admin / rsga / auditor / viewer; dotted path allowed
# AUTH_LEEWAY_SECONDS=30
# AUTH_UI_ID_TOKEN_AUDIENCE=<client id>                  # ONLY if the provider's access tokens are opaque (not JWTs)
```

A variable that is set but blank is an error: delete the line instead of leaving it empty.

`.streamlit/secrets.toml` for the sign-in button (git-ignored; mount it into the `ui` container with a
`docker-compose.override.yml`, README "Run with Docker Compose"):

```toml
[auth]
redirect_uri = "https://<ui-host>/oauth2callback"
cookie_secret = "<long random string>"
client_id = "<client id of the web application>"
client_secret = "<its secret>"
server_metadata_url = "https://idp.example.com/realms/acme/.well-known/openid-configuration"
expose_tokens = ["access", "id"]
```

Provider notes. **None of these was run; only Keycloak was.** Check each against the provider's documentation:

- **Microsoft Entra ID:** the access-token `aud` is `api://<client id>` (or the client id) and depends on the app registration's
  token version; the issuer of v2 tokens is `https://login.microsoftonline.com/<tenant>/v2.0`; app roles arrive in `roles`;
  `tid` (a GUID) can serve as `AUTH_TENANT_CLAIM` when one directory holds several companies. Expose an API scope and request it.
- **Auth0:** create an API: its identifier is `AUTH_AUDIENCE`, and the application must request that `audience`; custom
  claims (tenant, roles) must be added by an Action and must be namespaced URLs, so set `AUTH_TENANT_CLAIM` and `AUTH_ROLE_CLAIM` to those.
  The issuer ends with `/`.
- **Okta:** a custom authorization server (not the org server) gives JWT access tokens with a configurable audience and claims.
- **Google Workspace:** access tokens are opaque: use `AUTH_UI_ID_TOKEN_AUDIENCE` and put the claims in the ID token, which
  Google does not let you extend. Expect to need a broker (Keycloak, Auth0) in front.

Sessions end when the access token expires; there is no refresh (ADR 0013). Set its lifetime to a working day for a pilot
(the trial realm uses 15 minutes, to keep that behaviour visible).

## 4. Docker: what was run and what it showed

Run on 2026-12-10 from a clean state (no volume of this project) with `docker compose -f docker-compose.yml -f docker-compose.keycloak.yml up -d --build --wait`:
`postgres`, `redis`, `keycloak`, `api`, `worker`, `beat` and `ui` all reached `healthy` on the first attempt; the logs held no
error. Migrations are the schema set-up at start-up (`ensure_*`, no separate step). The one fault was the build error above, an
environment issue (drive-letter case), not a defect of the files.

## 5. Smoke test

`tests/e2e/` holds two tests marked `e2e`. The default `pytest` run deselects them (`pytest.ini`), so the offline gate never needs a stack.

```bash
# the API path: sign in at the provider, upload, ingestion job, extraction job, extracted value, question and cited answer,
# another company's user sees nothing, deletion. Needs GEMINI_API_KEY in the stack.
E2E_API_URL=http://127.0.0.1:8000 python -m pytest tests/e2e/test_pilot_smoke.py -m e2e -p no:cacheprovider -s

# the browser path (pip install playwright first; not a dependency of the repository): button, provider login, upload,
# analysis, chat, sign out
E2E_UI_URL=http://localhost:8501 E2E_API_URL=http://127.0.0.1:8000 python -m pytest tests/e2e/test_ui_sign_in.py -m e2e -p no:cacheprovider -s
```

For a provider other than the trial, set `E2E_TOKEN_URL`, `E2E_CLIENT_ID`, `E2E_USERNAME`, `E2E_PASSWORD`, `E2E_OTHER_USERNAME`,
`E2E_OTHER_PASSWORD` (a user of another company) and `E2E_CA_FILE` for a private CA (top of `test_pilot_smoke.py`). The token
comes from the password grant, so the client used for it must allow that grant: enable it for a test client only.
Both tests delete what they upload.

## 6. Troubleshooting

| Sign | Cause |
| :--- | :--- |
| `additional privileges requested: pass "--allow=fs.read=Dockerfile"` | Lower-case drive letter in the working directory (section 2) |
| UI: "Autenticazione non configurata correttamente" | Missing or contradictory `AUTH_*` (both a key file and a JWKS URL, both a tenant claim and a static tenant, a blank value), or `AUTH_MODE=headers` with PostgreSQL |
| `api` never healthy, `ui` and `worker` do not start | The same, in the API; read `docker compose logs api` |
| 401 `not_authenticated` | Bad signature, expired, wrong `iss` (trailing slash, host) or `aud` missing |
| 403 `access_denied` | No tenant claim, no recognised role, or the role lacks the permission |
| 503 `auth_unavailable` | The container cannot fetch the JWKS: wrong URL, DNS, or a certificate the container does not trust |
| Button missing on the sign-in page | No `[auth]` in `secrets.toml` (it is not part of the image) |
| Provider: "invalid redirect URI" | `redirect_uri` differs, character for character, from the one registered |
| After login the UI shows the sign-in page again | Token rejected: see the UI's message; usually `aud` or the role/tenant claim |

## 6b. Hardening added in ADR 0019: TLS proxy, backup and restore, rate limiting

Procedures and every variable: `README.md`, "TLS reverse proxy", "Backup and restore" and "Rate limiting". Paste this into
`.env.example` (I cannot edit that file), as comments: all of it is optional.

```ini
# --- TLS reverse proxy (docker-compose.tls.yml, ADR 0019). Start with: -f docker-compose.yml -f docker-compose.tls.yml
# PUBLIC_HOST=platform.example.com           # required by that overlay: the name users type and the certificate names
# PROXY_TLS=internal                         # internal | /certs/tls.crt /certs/tls.key | an e-mail address (ACME)
# PROXY_HSTS=max-age=0                       # max-age=31536000 once the certificate is a real one
# PROXY_MAX_BODY=210MB
# PROXY_BIND_ADDRESS=127.0.0.1               # the host address to serve other machines on; leave BIND_ADDRESS alone
# PROXY_HTTPS_PORT=443
# PROXY_HTTP_PORT=80
# PROXY_SUBNET=172.30.77.0/24                # change PROXY_SUBNET and PROXY_IPV4 together
# PROXY_IPV4=172.30.77.10

# --- Rate limiting of the API (ADR 0019). On by default; these are the defaults.
# API_RATE_LIMIT_ENABLED=true
# API_RATE_LIMIT_PER_IP_PER_MINUTE=600
# API_RATE_LIMIT_PER_CALLER_PER_MINUTE=300

# --- Personal data erasure (ADR 0020). REQUIRED for POST /v1/privacy/erasure and, once a user was erased, for the audit trail
# --- read. At least 32 characters, random, never changed afterwards, never in git or in a backup (see section 6c).
# ERASURE_KEY=<a long random string>

# --- Model quota per tenant and calendar month (ADR 0021). Unset means unlimited (usage is still counted); 0 allows nothing.
# --- A blank or malformed value stops the call, it never becomes "unlimited". Restart the API and the workers to change one.
# MODEL_QUOTA_EXTRACTION_MONTHLY=500         # (document, schema) extractions
# MODEL_QUOTA_EMBEDDING_MONTHLY=2000         # embedding requests while documents are uploaded
# MODEL_QUOTA_ANSWER_MONTHLY=3000            # chat answers
# MODEL_QUOTA_TENANT_OVERRIDES={"acme": {"answer": 10000, "extraction": null}}   # per tenant id; null lifts the limit

# --- Backups: do NOT set BACKUP_DATABASE_URL, BACKUP_ENCRYPTION_KEY or any RCLONE_* / AWS_* credential in this file. Compose
# --- hands every setting of .env to the application containers, and these hold the administrator's password, the key of the
# --- archives and the off-host credentials. Set them in the shell (or the root-only file) of the scheduler that runs
# --- `python -m app.storage.backup_cli ...` (the tool refuses to start if .env defines them; see section 6e and ADR 0022):
# ---   export BACKUP_DATABASE_URL='postgresql://app:<POSTGRES_PASSWORD, url-encoded>@postgres:5432/app'
# ---   BACKUP_ENCRYPTION_KEY_FILE=/etc/doc-backup/backup.key      # a path is harmless here; the key itself never is
# ---   BACKUP_RETENTION_COUNT=14   BACKUP_RETENTION_DAYS=35      # not secrets: they may live here, or with the scheduler
# ---   BACKUP_OFFSITE_REMOTE=pilot-s3:document-platform/archives  # an rclone remote name; its credentials are never here
```

## 6c. Personal data export and erasure (ADR 0020)

Admin only (`privacy.manage`). Both calls are `POST` with the subject in the body.

1. **Set `ERASURE_KEY`** (block above) before the first erasure: `python -c "import secrets; print(secrets.token_urlsafe(48))"`.
   Keep it in a secret store or the git-ignored `.env`, **not** in the database, a backup or the repository, and never change it: a new
   key changes every alias, so earlier erasures stop being masked. Lose it and the audit trail of a tenant that has erased a user
   cannot be read (fails closed) until the key is restored.
2. **Export** what the tenant stores about a person: `{"kind": "user", "subject": "<the id in the token>"}`, or
   `{"kind": "recipient", "channel": "email", "subject": "name@example.org"}`, or, to find where a name occurs in documents,
   `{"kind": "text", "subject": "Mario Rossi", "document_ids": ["<id>", "..."]}` (places only, never the text; an empty list searches nothing).
3. **Erase** with the same body without `text`. It answers `409 erasure_blocked` while a job of the user is queued or running or an alert
   to the recipient is being sent: try again later. Run it when no alert dispatch is running.
4. **Read the receipt.** It lists the counts and what stays on purpose: `review_events` (immutable audit trail, shown with the alias, not
   deleted), `backups` (they expire by `BACKUP_RETENTION_*`, section 6e), `logs` and `model_provider`. Whether keeping the audit trail is lawful for your case is for your data protection
   officer to confirm. Also delete the person's account at the identity provider, or they can sign in again.
5. **A name inside a document** is not matched to a person by the system. Export the candidates, decide, and remove the document
   (`DELETE /v1/documents/{id}`: pages, chunks, records and deadlines go; the deadline text becomes `[rimosso]`).
6. **After a restore** of a backup, repeat the erasures made since that backup was taken, from your own request log.

## 6d. Model quota per tenant (ADR 0021)

A tenant can use a monthly number of model operations per kind (block in 6b). Over the limit, the call is refused **before** the model
is called: the API answers `429 quota_exceeded` (a job fails with the same code, the UI shows the message). A failed operation is given
back; a retry or a key rotation inside one operation counts once. Not counted: OCR of scanned pages (the first follow-up of the ADR) and
tokens. Usage is in the table `model_usage` (`tenant_id`, `period` such as `2026-12`, `kind`, `used`); to see it, query that table as the
administrator. A tenant that has used its allowance gets it back on the first day of the next month; to give it more now, raise its
override and restart.

## 6e. Scheduled, encrypted, retention-managed backups (ADR 0022)

What it gives: one command, run by **the host's scheduler**, that takes a backup, proves it can be read back, copies it off the host and
deletes archives that expired. Procedures and every variable: `README.md`, "Encrypted, scheduled backups". This section is the setup.

**1. Make the key, and keep it in two places.**
`python -c "import secrets; print(secrets.token_urlsafe(48))"` (at least 32 bytes; it must differ from `ERASURE_KEY`).
- *On the host*, in a file only the backup account can read (`/etc/doc-backup/backup.key`, mode `0600`, owned by that account; on Windows a
  folder whose ACL grants only that account), named by `BACKUP_ENCRYPTION_KEY_FILE`. Not in the repository (`*.key` is git-ignored as a
  net, not as a place), not in `.env`, not in a container.
- **Offline, too: put a copy in a password manager or a safe, apart from the host and from the archives.** The key is the only way to
  read a backup. If the host is lost with the key on it and no other copy exists, every archive, also the ones copied off the host, is
  unreadable for good, and nothing in the tool can recover it. Test that copy once: restore a rehearsal (below) with the key
  retyped from it, not read from the file.
- Rotating the key is not built (follow-up of ADR 0022): a new key encrypts new archives, and an old archive needs the key it was made
  with until it expires (a wrong key is refused with the key id of the archive, so you can tell which one is needed).

**2. Give the scheduler its settings, outside `.env`.** A root-only file `/etc/doc-backup/backup.env` (Linux) or the environment of the
scheduled task (Windows), mode `0600`:

```ini
BACKUP_DATABASE_URL=postgresql://app:<POSTGRES_PASSWORD, url-encoded>@postgres:5432/app
BACKUP_ENCRYPTION_KEY_FILE=/etc/doc-backup/backup.key
BACKUP_RETENTION_COUNT=14
BACKUP_RETENTION_DAYS=35
# optional off-host copy (needs rclone installed; the remote is made once with `rclone config`, as the same account):
BACKUP_OFFSITE_REMOTE=pilot-s3:document-platform/archives
RCLONE_CONFIG=/etc/doc-backup/rclone.conf
```

The shell's variables win over `.env`, so the project's own `.env` never needs them.

**3. Linux: cron or a systemd timer.** A wrapper `/usr/local/sbin/doc-backup` (`chmod 700`), run by an account that may run `docker`:

```sh
#!/bin/sh
set -eu
set -a; . /etc/doc-backup/backup.env; set +a
cd /opt/document-platform                       # the checkout, with its virtual environment's python first on PATH
exec python -m app.storage.backup_cli postgres run --output-dir /var/backups/document-platform \
     --docker-service postgres --compose-file docker-compose.yml
```

Cron (`/etc/cron.d/doc-backup`): `30 2 * * * backup /usr/local/sbin/doc-backup >> /var/log/doc-backup.log 2>&1`. Or a timer:

```ini
# /etc/systemd/system/doc-backup.service
[Service]
Type=oneshot
User=backup
ExecStart=/usr/local/sbin/doc-backup
# /etc/systemd/system/doc-backup.timer
[Timer]
OnCalendar=*-*-* 02:30:00
Persistent=true
[Install]
WantedBy=timers.target
```

`systemctl enable --now doc-backup.timer`; a failed run is a failed unit (`systemctl --failed`, or `OnFailure=` to your alert).

**4. Windows: Task Scheduler.** A wrapper `C:\ProgramData\doc-backup\run-backup.cmd` that sets the variables of step 2 (`set NAME=value`, the key
as `BACKUP_ENCRYPTION_KEY_FILE=C:\ProgramData\doc-backup\backup.key`) and runs the same command from the checkout with its
`venv\Scripts\python.exe`. The wrapper holds the administrator's password, so lock the folder first:
`icacls C:\ProgramData\doc-backup /inheritance:r /grant:r "<backup account>:(OI)(CI)F"`. Then, as an account that can run `docker`:
`schtasks /Create /TN "DocPlatform backup" /TR "C:\ProgramData\doc-backup\run-backup.cmd" /SC DAILY /ST 02:30 /RU <account> /RP *`.
`schtasks /Query /TN "DocPlatform backup" /V /FO LIST` shows the last result (non-zero is a failure).

**5. Know when it stopped.** `run` exits 0 only if every step passed, and writes `<output-dir>/.last-success-postgres` then. Alarm when
that file is older than the schedule plus a margin: `find /var/backups/document-platform -name .last-success-postgres -mmin -1560 |
grep -q . || echo "backup is late"` (Linux, 26 hours), or `(Get-Item D:\backups\.last-success-postgres).LastWriteTime` (Windows). A run
that died leaves `.backup-run.lock`: the next run refuses and names it; remove it only when no run is active.

**6. The off-host copy.** `rclone` copies only encrypted archives and never deletes on the remote. So: give its credential write
access only (an S3 policy with `PutObject` and `ListBucket`, no `DeleteObject`), and expire the copies with the bucket's own lifecycle
rule (for example 35 days, at least `BACKUP_RETENTION_DAYS`); object lock or versioning protects them from a stolen credential too.

**7. Rehearse, then rehearse again after any change.** Copy the newest archive to another machine, set the key from the offline copy and
`python -m app.storage.backup_cli postgres restore <archive> --target-database restore_test --create-target`. It must end with the
row-level-security check passing (README, "Backup and restore"). A backup that was never restored is a hope.

Not supported on purpose: a scheduler container in the compose stack (the image has no PostgreSQL client; a container able to run the
backup would need the Docker socket or the administrator's password).

## 7. Open points of this change

- `.env.example` of ADR 0022: the backup block of 6b (comments only, no secret) was not added: my permissions deny reading and editing that
  file. Paste it.
- `.env.example` of ADR 0021: the `MODEL_QUOTA_*` block of 6b was pasted by the user (I cannot read that file and did not check it).
- `.env.example` was not updated: my permissions deny reading and editing it. Paste the block of section 3 into it.
- Not run: any provider other than Keycloak; a redirect URL on a real host name over TLS; alert delivery with a real SMTP or
  Twilio account; more than one browser session at once; a restart of the stack with data in it (earlier milestones did it).

## 8. Not ready for real users yet (ranked by risk; items 1, 2, 3 and 5 are partly built, see each)

1. **TLS: built, partly proven (ADR 0019).** `docker-compose.tls.yml` puts a Caddy proxy in front of the UI and the API. Run on
   2026-12-10 on Docker Desktop with `tls internal`: HTTPS with the security headers, `/v1` and `/health` to the API and everything
   else to the UI, http redirected, a client's `X-Forwarded-For` replaced by the proxy and accepted by the API from the proxy only.
   **Not run:** a certificate from a real CA on a real host name, ACME, the OIDC redirect on an `https://` host, WebSocket behaviour of
   the UI through the proxy during a real session, certificate renewal, `PROXY_HSTS` set to a year. On Docker Desktop every client
   looks like the NAT gateway; the client address is real on a Linux host.
2. **Personal data and the model provider: export and erasure built (ADR 0020), policy open.** Export and erasure of a user or an alert
   recipient exist (section 6c; offline tests, SQLite proven, PostgreSQL proven only by statement tests unless the live contract suite
   was run). **Still open:** a data-processing agreement with the model provider and a decision on where the data may go (document text
   leaves for Google's model API; the on-prem model is Phase 3); the number you set in `BACKUP_RETENTION_*` (backups keep erased data until they
   expire: state that period to your data protection officer); the data protection officer's confirmation that keeping `review_events` is lawful; erasure of a name found in free text
   (reported, never matched); existing logs (a dry-run alert logs addresses); a tenant offboarding; the identity provider's own account.
3. **Backups: encrypted, scheduled, pruned, copied off the host: built (ADR 0019, ADR 0022); the setup is yours (section 6e).**
   `python -m app.storage.backup_cli` backs up and restores both stores; the PostgreSQL round trip (back up, drop the database, restore,
   same rows for two tenants, row-level security and the append-only triggers intact) passed against `pgvector/pgvector:pg16`, also with
   encrypted archives and with a tampered one refused. `run` is the scheduler entry point (backup, verify, off-host copy, retention,
   success marker). **Still open:** a rehearsal on the pilot's own data volume and host scheduler; the copy off the host was run only
   against a fake `rclone` (no real remote, and rclone's `lsjson` on a single file was not seen working); key rotation and re-encryption
   of old archives; the key must be kept offline by you (lose it and no backup can be read); remote expiry depends on the bucket's
   lifecycle rule being set; the run lock is not self-healing after a crash; the vector store of a SQLite install is copied only while
   the application is stopped; no alert if the marker goes stale (you wire that, step 5).
4. **Session ends when the access token does.** No refresh: with a 5 to 15 minute token lifetime users are sent back to the sign-in
   page in the middle of work (whether an unsaved review survives the second sign-in was not tested). Raise the lifetime for the pilot or add refresh handling.
5. **Rate limiting: per address and per person, built; quotas open (ADR 0019).** The API answers 429 over 600 requests a minute from
   one address or 300 from one signed-in person (configurable). **Still open:** a per-tenant budget for the model (nothing stops a tenant
   from using the whole Gemini quota), limits for the Streamlit UI, counters shared by several API processes, and, on Docker Desktop,
   telling clients apart (see 1).
6. **Little observability.** Logs go to the container's default driver with no size limit (the disk fills eventually), there is
   no aggregation, no request id, and nobody is told when a container turns unhealthy or a job fails.
7. **Error pages.** Streamlit's own exception display is not configured (`client.showErrorDetails` is not set in `.streamlit/config.toml`; check what
   Streamlit's default shows to a user before the pilot); there is no maintenance page when a service is down.
8. **Alerts never sent for real.** Delivery by SMTP and Twilio has not run with real accounts (unconfigured clients are
   "simulated"); a delivery in state `unknown` has no command to requeue it.
9. **Secrets and operations.** Passwords live in a plain `.env`; no rotation procedure; one host, no high availability; upgrades
   rely on start-up schema code with no versioned migrations or rollback.
10. **Load unknown.** Concurrency was tested with 2 jobs; the hybrid lexical scan's latency on a large archive and the UI's load of
    a whole tenant's documents (ADR 0013) were never measured.

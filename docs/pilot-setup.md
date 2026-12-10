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

# --- Backups: do NOT set BACKUP_DATABASE_URL in this file. Compose hands every setting of .env to the application
# --- containers, and this URL holds the administrator's password. Export it in the shell that runs
# --- `python -m app.storage.backup_cli postgres ...` (the tool refuses to start if .env defines it):
# ---   export BACKUP_DATABASE_URL='postgresql://app:<POSTGRES_PASSWORD, url-encoded>@postgres:5432/app'
```

## 7. Open points of this change

- `.env.example` was not updated: my permissions deny reading and editing it. Paste the block of section 3 into it.
- Not run: any provider other than Keycloak; a redirect URL on a real host name over TLS; alert delivery with a real SMTP or
  Twilio account; more than one browser session at once; a restart of the stack with data in it (earlier milestones did it).

## 8. Not ready for real users yet (ranked by risk; items 1, 3 and 5 are partly built, see each)

1. **TLS: built, partly proven (ADR 0019).** `docker-compose.tls.yml` puts a Caddy proxy in front of the UI and the API. Run on
   2026-12-10 on Docker Desktop with `tls internal`: HTTPS with the security headers, `/v1` and `/health` to the API and everything
   else to the UI, http redirected, a client's `X-Forwarded-For` replaced by the proxy and accepted by the API from the proxy only.
   **Not run:** a certificate from a real CA on a real host name, ACME, the OIDC redirect on an `https://` host, WebSocket behaviour of
   the UI through the proxy during a real session, certificate renewal, `PROXY_HSTS` set to a year. On Docker Desktop every client
   looks like the NAT gateway; the client address is real on a Linux host.
2. **Personal data and the model provider.** Document text leaves for Google's model API; the pilot needs a data-processing
   agreement and a decision on where the data may go (the on-prem model is Phase 3). Deletion covers a document (chunks, pages and
   extracted records, deadlines) but not conversations or chat messages, and the review trail is append-only by design: there is
   no way to answer an erasure or export request for a person, and no retention rule. Needs a policy first, then code.
3. **Backups: built and rehearsed, not scheduled (ADR 0019).** `python -m app.storage.backup_cli` backs up and restores both stores;
   the PostgreSQL round trip (back up, drop the database, restore, same rows for two tenants, row-level security and the append-only
   trigger intact) passed against `pgvector/pgvector:pg16`. **Still open:** a schedule (cron or the host's task scheduler), copies off
   the host, encryption of the archives (left to the disk), retention, a rehearsal on the pilot's own data volume, and the vector
   store of a SQLite install being copied only while the application is stopped.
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

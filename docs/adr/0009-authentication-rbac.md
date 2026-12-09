# ADR 0009: bearer token authentication and role-based access for `/v1`

- Date: 2026-12-04
- Status: accepted (decisions confirmed with the user on 2026-12-04)

## Context
`X-Tenant-ID` and `X-Reviewer-ID` were unauthenticated claims (ADR 0002): anyone who could reach the API could act as
any tenant and any reviewer. ADR 0007 opened alerts, profile, chat and reports to every tenant, so such a caller could
also manage another tenant's recipients and send through the installation's SMTP and Twilio accounts. Every write needs
a trustworthy audit identity, and not every user of a company may do everything.

## Decision
The API is an OAuth 2.0 / OIDC **resource server**: it verifies access tokens issued by an identity provider, takes
tenant, identity and roles from their claims, and checks a role matrix on every `/v1` operation. It issues no tokens,
has no login flow and stores no users, passwords or roles.

- **Two modes, fail closed.** `AUTH_MODE=jwt` is the default, also when unset. `AUTH_MODE=headers` is an explicit
  opt-in for tests and a single-machine SQLite install: the ADR 0002 headers are trusted and the caller is an `admin`.
  Header mode is **refused when `DATABASE_URL` is set**. Missing, blank or contradictory settings stop the start before
  the database is touched; without the startup hook the first request fails instead.
- **Verification** (`app/auth/verifier.py`, the only importer of `jwt`): RS256/384/512 or ES256/384 only (no `none`,
  no shared secret, so a public key cannot be replayed as an HMAC key), the configured subset in `AUTH_ALGORITHMS`;
  `exp`, `iss`, `aud` and `sub` required; exact issuer; audience must contain `AUTH_AUDIENCE`; `nbf` honoured;
  `AUTH_LEEWAY_SECONDS` (30, at most 300).
- **Keys** from exactly one of `AUTH_JWKS_URL` or `AUTH_PUBLIC_KEY_FILE` (PEM, for offline installs). A JWKS URL is
  `https://` (`http://` on localhost only), fetched with a timeout, a size cap and no redirects, on first use. Keys are
  cached 5 minutes; an unknown `kid` triggers an early refetch at most every 30 seconds; with a JWKS URL a token
  without `kid` is rejected (a key file has one key and ignores `kid`). When the keys cannot be fetched the answer is 503, and expired cached keys are not used. There is no OIDC
  discovery: the URL is configured.
- **Claims** (`app/domain/auth.py`): the tenant from `AUTH_TENANT_CLAIM` (`tenant_id`), or the fixed
  `AUTH_STATIC_TENANT_ID` for a single-company provider that issues none (mutually exclusive). **`user_id` and
  `reviewer_id` are one claim**, `AUTH_USER_CLAIM` (`sub`): a job stores one requester and runs as both (ADR 0003).
  Roles from `AUTH_ROLE_CLAIM` (`role`): a string or a list; a claim name that is not present literally is read as a
  dotted path (`realm_access.roles`). Several recognised roles give the union; other strings grant nothing. Nothing is
  coerced: a missing or malformed tenant, identity or role is a 403 and never falls back to a default.
- **Identity headers are refused in jwt mode** (400 `identity_header_not_allowed`), so no caller believes a header
  chose where it wrote.
- **Enforcement.** Every `/v1` router authenticates (`api/main.py`), and every route declares its permission
  (`allow(...)` in `api/deps.py`; the alert dispatch uses `allow_dispatch`, whose permission follows `dry_run`), checked before the service context writes anything. A test lists every operation
  from the OpenAPI schema. `/health*`, `/docs` and `/openapi.json` are public.

| Permission | Operations | admin | rsga | auditor | viewer |
| :--- | :--- | :-: | :-: | :-: | :-: |
| `read` | catalog, documents, deadlines, KPIs, jobs, profile, routing plan, review grid | x | x | x | x |
| `reports.export` | module and platform exports | x | x | x | x |
| `audit.read` | audit events | x | x | x | |
| `chat.use` | conversations and questions | x | x | x | |
| `alerts.read` | channel status, recipients, readiness, dry-run dispatch | x | x | x | |
| `documents.write` | upload, ingestion job | x | x | | |
| `documents.delete` | document removal | x | x | | |
| `extraction.run` | manual and pipeline extraction (also as jobs), deadline sync | x | x | | |
| `review.write` | review save | x | x | | |
| `recipients.manage` | add, remove and clear recipients | x | x | | |
| `alerts.send` | dispatch with `dry_run=false` | x | x | | |
| `deadlines.clear` | clear the deadline registry | x | | | |
| `profile.write` | company profile update | x | | | |

- **Errors:** 401 `not_authenticated` (with `WWW-Authenticate: Bearer`), 403 `access_denied`, 503 `auth_unavailable`.
  Neither a response nor a log line contains a token or a claim value.
- **Dependencies (approved):** `PyJWT[crypto]` and `cryptography`, pinned.

## Consequences
- The API can be exposed behind TLS without a trusted gateway inventing identities. TLS itself is still not provided.
- The audit trail, document owners, job requesters and conversations carry a verified identity.
- **Breaking:** `uvicorn api.main:app` no longer starts without `AUTH_*` settings or `AUTH_MODE=headers`. The Docker
  Compose stack uses PostgreSQL, so its API needs jwt settings; until it is healthy, `ui` and `worker` do not start.
- Switching an existing install on: rows stay where they are. They are visible when the token's tenant equals the one
  they were stored under, and a conversation only when the identity claim equals the former `X-Reviewer-ID`.
- The identity claim must be unique and never reassigned by the provider. With a claim other than `sub` (an email,
  say), that is the provider's promise; `email_verified` is not checked.
- Known limits: the framework reads a multipart body before dependencies run, so an unauthenticated upload is received
  up to `API_MAX_UPLOAD_BYTES` before its 401. A role is checked when a job is submitted; revoking it does not cancel
  queued jobs. A token stays valid until it expires (no revocation list). Reading a job may mark a stale one failed,
  also for a `viewer`. The JWKS is fetched under a lock, so while a slow fetch runs (at most 5 seconds per network
  operation, at most one attempt per 30 seconds when failing) other requests wait to authenticate. The SMTP and Twilio
  accounts and the channel status stay installation-wide.
- **Not covered:** the Streamlit UI and the command line tools have no authentication (the UI is published on localhost
  only), and PostgreSQL Row-Level Security is a separate step.
- Invariants: tenancy (CLAUDE.md §5) gets its source from a verified claim; `document_id`, field statuses, calculations
  and the listed public signatures are untouched; no schema or table changes; Principle 5 is unchanged (a live send
  now also needs `alerts.send`).

## Alternatives considered
- Hand-written token verification: signature code is not worth owning.
- HS256 shared secret: every holder of the verification key could mint tokens.
- Trusting headers set by an authenticating gateway: stays possible in header mode on SQLite, but nothing verifies it.
- Header mode with PostgreSQL behind a warning: rejected, a server deployment must fail closed.
- Roles in `schemas/*.json`: they are platform security policy, not domain configuration.
- Separate user and reviewer claims: needs a second identity column in the jobs tables and the migration.
- Role checks inside the services: the UI and the alerts CLI have no caller identity to check yet.

## Addendum (2026-12-04): row-level security
The separate step named above is done: ADR 0010.

## Addendum (2026-12-08): the web UI
The UI now signs in with the same tokens and role matrix: ADR 0013. The command line tools still do not.

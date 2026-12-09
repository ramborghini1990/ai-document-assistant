# ADR 0013: sign-in and roles in the web UI

- Date: 2026-12-08
- Status: accepted (dependencies, token choice and scope confirmed with the user on 2026-12-08)

## Context
ADR 0009 authenticates `/v1` only. The Streamlit module calls the services directly, ran under the default tenant with a
random `user_id` per browser session as audit identity, and let anyone who reached the port upload, delete, send alerts
and reset the vector index. A multi-company install needs the web user to be the same caller as the API user.

## Decision
The UI verifies the same tokens as the API, with the same `AUTH_*` settings and the same role matrix
(`app/domain/auth.py`), and renders only what the caller's role may do. It still issues no token and stores no user,
password or role.

- **Two modes, as in ADR 0009.** `AUTH_MODE=jwt` (default): nothing but the sign-in page is rendered, and the database is
  not opened, until a token is verified. `AUTH_MODE=headers`: no sign-in, the session is an `admin` of the default tenant
  with an anonymous user id, and the sidebar says that nothing is authenticated. It stays refused with `DATABASE_URL`.
  A wrong or missing setting shows an error and touches nothing.
- **Two ways to present a token** (`app/ui/sign_in.py`):
  1. **OIDC sign-in** with Streamlit's `st.login()` (Authlib and httpx, the only new dependencies), configured in
     `.streamlit/secrets.toml`, for providers such as Keycloak or Auth0.
  2. **Pasting an access token**, always available, for installs without a redirect-capable provider.
- **Which token.** The access token, checked like an API call (issuer, `AUTH_AUDIENCE`, expiry, signature, claims). A
  provider that issues opaque access tokens needs `AUTH_UI_ID_TOKEN_AUDIENCE` (the client id): only then, and only when
  the access token is not a JWT at all, the ID token is verified instead. A JWT access token that is refused is never
  replaced by the ID token. A pasted ID token is refused.
- **Every run verifies again.** Streamlit does not check token expiry, so the UI does, on each rerun and again in the
  callback that runs before the script (the vector index reset).
- **One browser session, one identity.** When tenant, user or roles change, all session state is dropped: workspace,
  review grids, chat and prepared downloads never pass from one caller to another.
- **Context.** `ServiceContext.for_principal` (used by the API too) takes `tenant_id`, `user_id` and `reviewer_id` from
  the verified claims. The audit trail now names the person, not a session.
- **Enforcement is in the presentation layer**, as it is in the API router: services still do not check roles. An action
  the role does not have is not rendered; profile fields are disabled; the review grid is a read-only table.

| In the UI | Permission | admin | rsga | auditor | viewer |
| :--- | :--- | :-: | :-: | :-: | :-: |
| Documents, review grid, deadlines, report downloads | `read`, `reports.export` | x | x | x | x |
| Chat page | `chat.use` | x | x | x | |
| Channel status, recipients, dry-run | `alerts.read` | x | x | x | |
| Upload, delete, vector index reset | `documents.write` / `.delete` | x | x | | |
| Extraction, routing choice, deadline sync | `extraction.run` | x | x | | |
| Save a review, manage recipients, send alerts | `review.write`, `recipients.manage`, `alerts.send` | x | x | | |
| Save the company profile, clear the deadline registry | `profile.write`, `deadlines.clear` | x | | | |
| Reload the schemas (one registry for all tenants) | role `admin` | x | | | |

- **Read-only roles see the tenant's archive.** For a writer the workspace is what the session uploaded; `auditor` and
  `viewer` cannot upload, so they would see nothing. Their workspace is every live document of their tenant. Building a
  report with such a role runs no extraction and writes no deadline. The one thing a page view stores for any role is the
  KPI observation of ADR 0014.

## Consequences
- The UI can be offered to several companies on the PostgreSQL stack: it acts in the tenant of the token only.
- **Breaking:** `streamlit run` needs the `AUTH_*` settings, or `AUTH_MODE=headers` on a SQLite install.
- **Behaviour changes:** `rsga` can no longer save the company profile, and only `admin` reloads schemas.
- A session ends when its access token expires (there is no refresh); the user signs out and in again. A revoked token
  works until it expires. Streamlit's own OIDC cookie lasts 30 days but admits nobody without a valid token.
- A pasted token is held in the server's memory for the session. Neither the UI nor the API has TLS: do not expose them
  without it.
- The redirect flow was not exercised against a real provider: the tests replace Streamlit's OIDC session
  (`sign_in.oidc_configured`, `sign_in.provider_tokens`). Test it once with the provider before relying on it.
- A new UI action needs its permission check; nothing enumerates widgets the way a test enumerates API routes.
- Loading the tenant archive reads every live document of the tenant on each run; a large archive needs paging.
- The command line tools are still unauthenticated. SQLite installs still share one Chroma collection (ADR 0008).

## Alternatives considered
- UI calls `/v1` with the user's token: a rewrite of the UI, and the API has no endpoint for several of its actions.
- An authenticating reverse proxy in front of Streamlit: one more service, and roles would still not reach the page.
- Own login form with users and password hashes: the platform stores no credentials (ADR 0009).
- Always using the ID token: its audience is the client, not this application's API; it stays an explicit fallback.
- Disabled buttons for everything a role lacks: noisier, and `disabled` is a display hint, not a check.

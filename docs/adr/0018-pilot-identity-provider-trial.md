# ADR 0018: a trial identity provider (Keycloak) and an end-to-end smoke test for the pilot

- Date: 2026-12-10
- Status: accepted (the extra service was approved by the user on 2026-12-10)

## Context
ADR 0009 and 0013 verify tokens and never issue them, so a pilot needs an identity provider the platform has never been
tried against: the OIDC redirect of the UI was only covered by tests that replace Streamlit's OIDC session. There was no way
to prove, on one machine, that sign-in, upload, extraction and a cited answer work for a real user with a real token.

## Decision
- **An optional second compose file, `docker-compose.keycloak.yml`,** adds one service, `keycloak` (pinned image), and sets
  the `AUTH_*` values of `api` and `ui` to match it. The main `docker-compose.yml` is unchanged and still has six services.
  It is for trials and demos (development mode, in-memory database, self-signed certificate), not for production.
- **Everything secret is generated on the installing machine** by `deploy/keycloak/setup.py` into the git-ignored
  `deploy/keycloak/generated/`: certificate, realm (clients, claim mappers, users with random passwords), the UI's
  `secrets.toml`, the administrator's password and a CA bundle. Nothing secret or default is committed.
- **TLS is needed even inside the compose network**, because the JWKS URL must be `https://` unless the host is localhost
  (ADR 0009). The containers trust the certificate through `SSL_CERT_FILE`, a bundle of the public roots plus the trial
  certificate (the variable replaces a process's roots and the model API needs its own).
- **Two addresses, one issuer.** `iss` is the browser's address (`KC_HOSTNAME`); containers use `keycloak:8443`
  (`KC_HOSTNAME_BACKCHANNEL_DYNAMIC`). The platform's verifier is unchanged.
- **The smoke test** lives in `tests/e2e/`, marked `e2e`, and `pytest.ini` deselects that marker by default
  (`-m "not e2e"`), so the offline gate needs no stack and its count does not change. `test_pilot_smoke.py` works with any
  provider through the password grant; `test_ui_sign_in.py` drives the browser and needs Playwright, which is not added to
  `requirements-dev.txt` (a new dependency needs the user's go).

## Consequences
- The OIDC redirect of ADR 0013 was exercised for the first time, with Keycloak 26.4: it worked without changes to
  `app/` or `api/`. The checks that remain open are other providers (Entra ID, Auth0, Okta), TLS on a real host name and
  token refresh.
- The password grant is enabled on a separate trial client (`document-platform-smoke`) only; the UI's client has the
  authorization code flow alone.
- A user made in the trial realm needs the realm role and a `tenant_id` attribute; the realm enables unmanaged user
  attributes for that.
- Windows: Compose's build step fails from a path with a lower-case drive letter (see `docs/pilot-setup.md`).

## Alternatives considered
- A mock provider or a locally signed token: does not exercise the redirect, the discovery or the JWKS fetch.
- Relaxing the loopback-only rule for `http://` JWKS URLs: weakens ADR 0009 for every deployment to simplify one trial.
- A fixed realm key and `AUTH_PUBLIC_KEY_FILE`: avoids TLS but never exercises the JWKS path that real providers use.
- Playwright in `requirements-dev.txt`: not without approval; the browser test fails with an install hint instead.

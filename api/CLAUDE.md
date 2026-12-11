# api — local rules

Loaded when Claude reads or edits files in this folder. The API is a thin adapter over `app/services/` (ADR 0002):
transport, validation of the request shape and DTO conversion, nothing else. Long work goes through jobs (ADR 0003).

- Imports from `app`: `app.services.*` and `app.logging_config` only (a test scans them). Never a repository
  (`ctx.repos`), the vector index, a model, `sqlite3`, `pandas`, `streamlit` or another `app.*` package. If a router
  needs something the services do not expose, add a small service function with a test in `tests/services/`.
- A router is: dependency (`Ctx` / `ActorCtx`), one service call, a DTO. No loop over records, no date arithmetic, no
  calculation, no business rule, no `if` on a domain value. Guard clauses on the request itself are fine.
- Identity (ADR 0009): `get_principal` resolves the caller from a verified bearer token (`AUTH_MODE=jwt`, default) or,
  by explicit opt-in on SQLite, from `X-Tenant-ID` (absent = default tenant, malformed = 400, never a fallback) and
  `X-Reviewer-ID` (no default). Never read identity anywhere else. Use `ActorCtx` for any write that needs an audit
  identity. Every endpoint passes the context to its service, so it works on that tenant's rows (ADR 0007).
- Permissions: every `/v1` route declares `dependencies=[allow(Permission.X)]` (the one exception is alert dispatch:
  `allow_dispatch`, whose permission follows `dry_run`); the matrix lives in
  `app/domain/auth.py` and `tests/api/test_api_permissions.py` lists every operation. A new endpoint needs its row. A
  new permission or role changes the matrix: ask first.
- Scope: every call on documents takes an explicit non-empty `document_ids` (`ScopedRequest`); call
  `ingestion.require_live_documents` first when "nothing live" must be a 404. Never default to all documents.
- Errors: raise a service error or `ApiError`; the handlers in `errors.py` build the envelope. A new service error
  needs a row in `SERVICE_ERRORS` (a test fails otherwise). Never map a bare `ValueError`. Never put an exception
  message of an unexpected error in a response.
- Model quota (ADR 0021): `QuotaExceeded` is `429 quota_exceeded` in `SERVICE_ERRORS` (no `Retry-After`: the allowance returns next month). The API never reads or checks a quota itself.
- Jobs (`routers/jobs.py`): a submit answers `202` + `Location`, uses `ActorCtx` (the reviewer is the job's requester) and
  makes one `app.services.jobs.submit_*` call; `GET /v1/jobs/{id}` is the polling endpoint (another tenant's job is a 404,
  a failed job is still a 200 with `error`). The API never imports `worker` or `celery`: the queue is the `JobQueue` port
  in the context. A new job kind needs a `JobKind`, a service branch, a DTO literal (pinned by a test) and a 202 test.
  An upload endpoint must also be listed in the `UploadSizeLimitMiddleware` paths (`main.py`) and call `checked_upload_name`.
- Review: `PUT /v1/review` carries the `version` of the grid it edited; never remove that check (positions are not stable).
  Upload size is capped twice (`limits.py`: middleware before parsing, exact check in the endpoint).
- Rate limits (ADR 0019, `ratelimit.py`): `RateLimitMiddleware` (per client address, outermost, before the body is read) and the
  `limit_caller` dependency (per verified tenant and user, listed after `get_principal` in `main.py`). The address is
  `scope["client"]` only, never a forwarded header (uvicorn rewrites it, and only for the proxy's own address, in
  `docker-compose.tls.yml`). The caller key is the `Principal`, never a header. `/health*` is exempt. A refusal is `429`
  `rate_limited` with `details.scope` and `Retry-After`, built from `ApiError(..., headers=...)`. Settings are read when the app
  starts (`API_RATE_LIMIT_*`, a bad value stops the start); state lives in `app.state.rate_limiter`, never in a module global.
  Limits never change a permission or a tenant decision, and a new route needs nothing for them (the include-time dependency
  covers it). Counters are per process: do not start the API with several workers.
- DTOs (`schemas.py`): requests `extra="forbid"`, no coercion; responses from `model_validate(service_result)`. The
  field status literal must equal `FieldStatus` (a test pins it): a new status is an architecture change, ask first.
- Endpoints are plain `def` (blocking services run in the threadpool; work that takes minutes is a job). No `st.*`, no globals; the process-wide context is
  built lazily in `create_app`.
- Tests: `tests/api/` (header mode by fixture; `jwt_mode` for tokens) with `TestClient`, the fakes of `tests/fakes_support.py`, real SQLite on `isolated_database`.
  Every new endpoint needs a cross-tenant isolation test and a negative test for each "never
  guess" rule it has.
- Personal data (ADR 0020, `routers/privacy.py`): `POST /v1/privacy/export` and `/erasure`, both `Permission.PRIVACY_MANAGE` (admin only) and
  `ActorCtx`, POST with the subject in the body (an email in a URL reaches the access log). The DTOs are strict and never guess: a
  recipient has its channel and no other kind has one, a text search has its `document_ids` (empty = nothing) and at least
  `MIN_SEARCH_CHARS` characters (pinned equal to the service's), and `text` is never an erasure kind. `ErasureBlocked` is 409 and
  `ErasureNotConfigured` 503, each in `SERVICE_ERRORS`. The erasure response is the receipt, with the codes and the notice of what stays.

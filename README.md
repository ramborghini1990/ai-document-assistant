# AI Document Intelligence & Enterprise Reporting Platform
### Production-Grade Multimodal RAG & ISO 14001 Compliance Audit System

An enterprise-ready Document Intelligence platform built with Python, Google Gemini, ChromaDB and SQLite (or PostgreSQL with `pgvector`). The system processes complex heterogeneous corporate documentation (spreadsheets, digital PDFs, scanned files, Word documents, and images), provides grounded cross-document Q&A with page provenance, executes schema-driven compliance extraction with zero hallucination, and generates scoped audit-ready Excel and Word deliverables.

---

## Executive Summary & Architecture Highlights

Traditional LLM document pipelines suffer from unverified hallucinations, lost page citations, and brittle document ingestion. This platform resolves these issues through a deterministic, framework-free architecture:

* **Zero-Hallucination Principle:** The LLM is restricted strictly to text extraction and field normalization. All mathematical calculations (ratios, sums, differences, products), expiries, and aggregations are computed deterministically in pure Python. Unfound data points explicitly evaluate to `null` (`MISSING`).
* **Framework-Free Core:** Direct integration with official SDKs (`google-genai`, `chromadb`, `sqlite3`), avoiding heavy abstraction overheads from LangChain or LlamaIndex.
* **Guaranteed Provenance:** Source documents and page numbers are preserved through chunking, vector indexing, retrieval, UI review, and final report generation.
* **Strict Module Scoping:** Generated deliverables (Excel workbooks and Word reports) isolate data to the selected standard/module, eliminating cross-domain schema contamination.

---

## System Architecture

```text
                               +-----------------------------+
                               |     Streamlit Web UI        |
                               |  (Multi-Tenant Workspace)   |
                               +--------------+--------------+
                                              |
                   +--------------------------+--------------------------+
                   |                                                     |
                   v                                                     v
       [ Ingestion Pipeline ]                                [ Workspace Tabs ]
                   |                                                     |
  +--------------------------------+                  +------------------+------------------+
  |  Multi-Format Document Loaders |                  |                  |                  |
  |  - PDF (pypdf + PyMuPDF Vision)|                  v                  v                  v
  |  - Excel (Smart Header Parsing)|             [ RAG Chat ]      [ Extraction ]    [ Alerts Engine ]
  |  - Word (.docx) & Images (OCR) |                  |                  |                  |
  +----------------+---------------+                  |                  |                  |
                   |                                  v                  |                  v
                   v                           [ Semantic Search ]       |          [ SQLite DB Store ]
         [ Recursive Chunker ]                        |                  |          - Deadlines (UUID5)
                   |                                  v                  |          - Alert Dispatcher
                   v                          (ChromaDB Vectors)         |          - Smtp/Twilio Client
        (Gemini Embeddings API)                       |                  |
                   |                                  v                  v
                   v                           +--------------+  +------------------+
         (ChromaDB Persistent)                 | Gemini Flash |  | Human-in-the-Loop|
                   |                           | (Grounding)  |  | Review Grid (UI) |
                   +-------------------------->+--------------+  +--------+---------+
                                                                          |
                                                                          v
                                                                 [ Scoped Exporters ]
                                                                 - Excel (.xlsx)
                                                                 - Word (.docx)
```

---

## Key Enterprise Capabilities

### 1. Robust Multimodal & Spreadsheet Ingestion
* **Hybrid PDF Parsing:** Direct text extraction via `pypdf`, falling back automatically to PyMuPDF rendering (150 DPI) and Gemini Vision for scanned documentation.
* **Spreadsheet Preservation:** Excel sheets are parsed via intelligent header detection (`_parse_excel_sheet`), mapping rows with `.iloc` to unique key-value pairs to prevent ambiguous pandas Series errors and preserving sheet-page indexes.
* **Word & Image OCR:** Extraction of `.docx` paragraphs/tables and verbatim Vision transcription for PNG/JPG/WEBP.

### 2. Specialized Operational Standards & Schemas
Domain logic resides entirely in external JSON files (`schemas/*.json`):
* **ISO 14001 SGA (`iso_14001.json`):** Compliance schedules (`scadenziario`), fleet and fuel consumption (`vehicle_fuel`), utility metrics (`utility_consumption`), worker safety certifications (`personnel_training`), and environmental permits (`regulatory_authorization`).
* **Energy Utilities (`energy_utility.json`):** Electricity bills, consumption metrics, POD codes, and power ratings.
* **HR & Safety Training (`hr_training.json`):** Employee certifications, validity periods, and mandatory refresher courses.
* **Machinery Maintenance (`machinery_maintenance.json`):** Asset servicing records, maintenance intervals, and technician sign-offs.
* **Fleet Management (`fleet_fuel_expenses.json`):** Operational mileage, fuel volume, cost per liter, and deterministic $L/100\text{km}$ consumption ratios.
* **General Documents (`general_documents.json`):** Protocol numbers, issuing bodies, and statutory contractual expiry tracking.

### 3. Human-in-the-Loop Review Roundtrip
* Extracted entities feed directly into an interactive grid (`st.data_editor`).
* Manual corrections elevate field statuses to `EDITED`, instantly triggering deterministic recalculations in Python before exporting.

### 4. Scoped Multi-Tenant Reporting
* **Platform Multi-Sheet Excel Deliverables:** Color-coded KPI dashboard, master document register, prioritized deadline radar, and schema analytical sheets with Excel conditional formatting.
* **Formal Word Reports:** Styled `.docx` reports containing audit methodology statements, structured tables, and dynamic sign-off blocks populated from the company profile.

### 5. Automated Deadline Alerts Engine
* Extracts compliance deadlines into deterministic UUID5 identifiers.
* Pure-logic threshold classification (e.g., 30, 15, 7 days remaining or overdue).
* Notification dispatching via SMTP Email (SSL/TLS) and Twilio SMS. Every message is claimed in a delivery outbox before it is sent, so runs that overlap do not send it twice.
* A daily run for every tenant (command line, or the `beat` service of the container stack).

---

## Tech Stack

| Component | Technology | Description |
| :--- | :--- | :--- |
| **Runtime & Language** | Python 3.12 | Core execution environment |
| **Frontend UI** | Streamlit | Responsive multi-tenant workspace with CSS theme injections |
| **LLM & Vision** | Google Gemini 3.6 Flash | Multimodal text generation, Vision OCR, and JSON schema extraction |
| **Vector Embeddings** | Gemini Embedding 001 | Semantic embeddings (the model's default size, 3072 dimensions) |
| **Vector Store** | ChromaDB, or PostgreSQL `pgvector` | Cosine similarity. By default a persistent local Chroma store (or a Chroma server with `CHROMA_SERVER_URL`); with `DATABASE_URL`, tenant-scoped chunks in PostgreSQL (`pgvector`) |
| **Relational Database** | SQLite (`sqlite3`), optional PostgreSQL (`psycopg`) | SQLite by default (WAL mode). With `DATABASE_URL`, all relational data (documents, results, audit trail, deadlines, jobs, users, company profile, chat, alert recipients and log) moves to PostgreSQL |
| **Document Parsers** | `pypdf`, `pymupdf`, `python-docx`, `pandas`, `openpyxl`, `Pillow` | Robust multimodal and spreadsheet ingestors |
| **Charts** | `matplotlib` | Monthly/yearly consumption and cost charts (PNG) embedded in the Excel and Word reports |
| **Test Framework** | Pytest | Automated test suite with dynamic temp-database isolation (3259/3259 passing) |

---

## Project Structure

```text
ai-document-assistant/
├── .streamlit/
│   └── config.toml             # Custom dark glassmorphism theme settings
├── api/                        # FastAPI adapter over app/services (/v1 REST, authentication, DTOs)
├── worker/                     # Celery transport for background jobs
├── Dockerfile                  # One image for the UI, the API and the worker
├── docker-compose.yml          # The six-service stack (ADR 0006, 0008, 0012)
├── app/
│   ├── ai/
│   │   ├── gemini.py           # Google GenAI SDK client, key rotation & retry backoff
│   │   └── prompts.py          # Grounded RAG prompts with page citation instructions
│   ├── alerts/
│   │   ├── deadlines.py        # Deterministic UUID5 deadline extractor
│   │   ├── dispatcher.py       # Notification aggregator (Email digest & SMS)
│   │   ├── notifiers.py        # Standard SMTP (SSL/TLS) and Twilio clients
│   │   ├── run.py              # CLI entrypoint for daily scheduled scanning
│   │   ├── scanner.py          # Pure-logic threshold classification & overdue detection
│   │   └── store.py            # Legacy SQLite deadline functions
│   ├── auth/
│   │   └── verifier.py         # Bearer token verification: static public key or JWKS (ADR 0009)
│   ├── database/
│   │   └── database.py         # Legacy SQLite base tables (users, documents)
│   ├── extraction/
│   │   ├── calculators.py      # Whitelist deterministic calculations (ratio, sum, diff, product)
│   │   ├── extractor.py        # Batch JSON extraction engine with provenance tracking
│   │   ├── normalizer.py       # Multilingual date (IT/EN), number, and plate normalizers
│   │   ├── pipeline.py         # Batch routing, non-blocking extraction & result merging
│   │   ├── registry.py         # Schema registry loader with hot-reload and cache invalidation
│   │   ├── review.py           # DataFrame <-> Record bidirectional roundtrip engine
│   │   └── schemas.py          # Backward-compatible shim for legacy imports
│   ├── rag/
│   │   ├── chunker.py          # Sliding-window text chunker preserving page numbers
│   │   ├── embeddings.py       # Batch vector generation with key rotation
│   │   ├── loader.py           # Unified document parser (PDF, Word, Excel, Images)
│   │   ├── retriever.py        # Semantic search filtered by active session documents
│   │   └── vectorstore.py      # Persistent ChromaDB client and document lifecycle handlers
│   ├── reporting/
│   │   ├── common.py           # Scope resolvers, column planners, and legacy mappings
│   │   ├── excel_exporter.py   # Multi-sheet audit Excel generator (openpyxl)
│   │   ├── platform_excel_exporter.py # 4-sheet universal executive platform workbook
│   │   ├── analytics.py        # Deterministic monthly/yearly aggregation + like-for-like YoY (pure)
│   │   ├── charts.py           # Corporate bar charts (matplotlib -> PNG bytes)
│   │   └── word_exporter.py    # Formal signed Word report generator (python-docx)
│   ├── ui/
│   │   ├── streamlit_app.py    # Main UI application layout, tabs, and event handlers
│   │   └── theme.py            # Glassmorphism styling and KPI metric renderers
│   ├── config.py               # Centralized configuration with dynamic env fallbacks
│   └── main.py                 # Application root entrypoint
├── schemas/                    # Externalized schema definitions (JSON)
│   ├── energy_utility.json
│   ├── fleet_fuel_expenses.json
│   ├── general_documents.json
│   ├── hr_training.json
│   ├── iso_14001.json
│   └── machinery_maintenance.json
├── tests/                      # Automated Pytest suite
│   ├── conftest.py             # Database isolation fixtures
│   ├── test_alerts.py
│   ├── test_config.py
│   ├── test_database.py
│   ├── test_pipeline.py
│   ├── test_platform_excel.py
│   ├── test_registry.py
│   ├── test_reports.py
│   └── test_review.py
├── .env.example                # Example environment variables
├── AGENTS.md                   # AI engineering constitution & architectural invariants
├── check_health.py             # Health check & compliance validation suite
├── pytest.ini                  # Pytest configuration settings
├── requirements.txt            # Project dependencies
└── PROJECT_STATE.md            # Living architectural milestone tracking
```

---

## Getting Started

### Prerequisites
* Python 3.12+
* Google Gemini API Key (obtainable via Google AI Studio)

### Installation
1. Clone the repository:
   ```bash
   git clone https://github.com/your-username/ai-document-assistant.git
   cd ai-document-assistant
   ```

2. Create and activate a virtual environment:
   ```bash
   python -m venv venv
   # On Windows (PowerShell):
   .\venv\Scripts\Activate.ps1
   # On macOS/Linux:
   source venv/bin/activate
   ```

3. Install dependencies:
   ```bash
   pip install -r requirements.txt
   ```

4. Configure environment variables:
   Copy `.env.example` to `.env` and supply your Gemini API key:
   ```bash
   cp .env.example .env
   ```

   Edit `.env`:
   ```ini
   GEMINI_API_KEY=AIzaSy...your_actual_key_here
   GEMINI_MODEL=gemini-3.6-flash
   GEMINI_EMBEDDING_MODEL=gemini-embedding-001
   ```

---

## Running the Application

### 1. Launch the Streamlit Web Workspace
Execute using either command:
```bash
python -m streamlit run app/ui/streamlit_app.py
```
or:
```bash
python -m streamlit run app/main.py
```
Open your browser at `http://localhost:8501`.

The UI signs users in (`docs/adr/0013-ui-authentication-and-rbac.md`) and uses the `AUTH_*` settings of the API (table
under "API authentication and roles"). **It does not open without them**; on a single machine with SQLite set
`AUTH_MODE=headers` in `.env` (no sign-in, every permission).

With `AUTH_MODE=jwt` a user can always paste an access token. For a sign-in button, create `.streamlit/secrets.toml`
(git-ignored, never commit it) for your OIDC provider, for example Keycloak or Auth0:

```toml
[auth]
redirect_uri = "http://localhost:8501/oauth2callback"   # register the same URL at the provider
cookie_secret = "<long random string>"
client_id = "<client id>"
client_secret = "<client secret>"
server_metadata_url = "https://idp.example/realms/acme/.well-known/openid-configuration"
expose_tokens = ["access", "id"]
```

The access token must carry `AUTH_AUDIENCE` in `aud`, plus the tenant and role claims; configure the provider to add
them (some providers also need the API named in the request, see their documentation on `audience`). If your provider
issues opaque access tokens, set `AUTH_UI_ID_TOKEN_AUDIENCE` to the client id and put the claims in the ID token. A
session ends when the token expires. Roles decide what each page offers; `auditor` and `viewer` see every document of
their company and change nothing.

The three deadline cards on **Avvisi** show the change since the last observation of the previous month, once one exists
(`docs/adr/0014-kpi-monthly-snapshots.md`).

### 2. Run Daily Scheduled Deadline Scanner (CLI)
To run the automated alert scanner directly from the command line:
```bash
# Dry-run simulation (prints digest without sending):
python -m app.alerts.run --dry-run

# Run against a specific target date:
python -m app.alerts.run --today 2026-10-15

# Every tenant that has an active deadline (exit code 1 if one of them failed):
python -m app.alerts.run --all-tenants
```

### 3. Run the REST API (Phase 2)
Choose how callers are identified first: **the API does not start without it** (see "API authentication" below). On a
single machine with SQLite, the explicit opt-in is:
```bash
# in .env: AUTH_MODE=headers
python -m uvicorn api.main:app --host 127.0.0.1 --port 8000
```
Interactive docs at `http://127.0.0.1:8000/docs`; endpoints live under `/v1`, liveness at `/health`.
`API_MAX_UPLOAD_BYTES` caps an upload (default 25 MiB). Requests per minute are limited too (`API_RATE_LIMIT_*`, "Rate limiting" below).

#### API authentication and roles
Details and known limits: `docs/adr/0009-authentication-rbac.md`.

**`AUTH_MODE=jwt`** (the default, also when unset): every `/v1` call needs `Authorization: Bearer <access token>` from
your identity provider. The API verifies the token and takes tenant, identity and roles from its claims; sending
`X-Tenant-ID` or `X-Reviewer-ID` is refused. It issues no tokens and has no login page.

| Variable | Default | Meaning |
| :--- | :--- | :--- |
| `AUTH_MODE` | `jwt` | `jwt` or `headers` |
| `AUTH_ISSUER` | none, **required** | Exact `iss` of the tokens |
| `AUTH_AUDIENCE` | none, **required** | The `aud` value that names this API |
| `AUTH_JWKS_URL` | none | The provider's key set (`https://`; `http://` for localhost only). Set this **or** the next one |
| `AUTH_PUBLIC_KEY_FILE` | none | A PEM public key file, for installs that cannot reach the provider |
| `AUTH_ALGORITHMS` | `RS256` | Comma-separated, from `RS256`, `RS384`, `RS512`, `ES256`, `ES384` |
| `AUTH_TENANT_CLAIM` | `tenant_id` | Claim that names the tenant. A token without it is refused |
| `AUTH_STATIC_TENANT_ID` | none | Single company whose provider issues no tenant claim: every caller belongs to this tenant. Not together with `AUTH_TENANT_CLAIM` |
| `AUTH_USER_CLAIM` | `sub` | Claim that identifies the caller: user and audit reviewer. It must be unique and never reassigned |
| `AUTH_ROLE_CLAIM` | `role` | A role or a list of roles; a dotted path such as `realm_access.roles` works |
| `AUTH_LEEWAY_SECONDS` | `30` | Tolerated clock difference (0-300) |

A variable that is set but blank is an error: remove the line instead. Tenant ids are 1-64 characters from
`A-Z a-z 0-9 . _ -`. Rows stored earlier are visible only to tokens of the tenant they were stored under (without a
tenant header that is `DEFAULT_TENANT_ID`, `default` unless changed).

**Roles** (`admin`, `rsga`, `auditor`, `viewer`; exact spelling). A token needs at least one; several add up.

| May | admin | rsga | auditor | viewer |
| :--- | :-: | :-: | :-: | :-: |
| Read catalog, documents, deadlines, dashboard, jobs, profile, routing plan, review grid; export reports | yes | yes | yes | yes |
| Read the audit trail, use document chat, read alert channels / recipients / readiness, dry-run a dispatch | yes | yes | yes | no |
| Upload and delete documents, run extraction and deadline sync, save reviews, manage recipients, send alerts | yes | yes | no | no |
| Change the company profile, clear the deadline registry | yes | no | no | no |

Answers: `401` no valid token, `403` the token or role does not allow it, `503` the verification keys are unreachable.
`/health`, `/health/ready`, `/docs` and `/openapi.json` need no token.

**`AUTH_MODE=headers`** (tests and single-machine SQLite installs; refused when `DATABASE_URL` is set): nothing is
verified. `X-Tenant-ID` (optional, defaults to `DEFAULT_TENANT_ID`) and `X-Reviewer-ID` (required for writes) are
taken as sent and the caller has every permission. Bind to localhost, or run behind a gateway that authenticates
callers and sets both headers.

#### Rate limiting
`docs/adr/0019-pilot-security-backup-rate-limiting.md`. Two limits protect the API, both on by default:

| Variable | Default | Meaning |
| :--- | :--- | :--- |
| `API_RATE_LIMIT_ENABLED` | `true` | `false` switches both limits off; any other value but `true` is an error |
| `API_RATE_LIMIT_PER_IP_PER_MINUTE` | `600` | Requests a minute from one client address, counted before the token is checked: it also stops a flood of bad tokens or large uploads |
| `API_RATE_LIMIT_PER_CALLER_PER_MINUTE` | `300` | Requests a minute from one signed-in person (tenant and user of the token, never a header the client sets) |

A request over a limit is answered `429` with `{"error": {"code": "rate_limited", "details": {"scope": "ip" | "caller",
"retry_after_seconds": N}}}` and a `Retry-After` header. Each limit is a bucket that holds up to a minute's allowance and
refills continuously. A blank, zero or non-numeric value stops the API at start. `/health` and `/health/ready` are never
limited (the container healthcheck uses them).

What it does **not** do: the counters live in one API process and restart with it (do not run several API processes or
replicas without a limit at the proxy); an IPv6 client counts as its /64; the Streamlit UI is not covered; and nothing
limits what a tenant spends on the model (a per-tenant budget is still open). The address used is the connection's: behind
the TLS proxy of the next section uvicorn takes it from the proxy, and only from the proxy. Without that proxy, every
client behind a shared gateway looks like one address.

#### Optional: PostgreSQL backend
Set `DATABASE_URL=postgresql://user:password@host:5432/database` (PostgreSQL 14+) for the app, the API and the
workers; unset means SQLite. Tables are created at startup. **Selecting PostgreSQL copies nothing by itself**: before switching an
existing install, run `python -m app.storage.migrate --dry-run`, then without the flag, following the cut-over
procedure in `docs/adr/0005-sqlite-postgres-migration.md`; otherwise the alerts of the deadlines it already holds
stop. See `docs/adr/0004-postgres-storage.md` and, for the opt-in contract tests against a real server,
`docs/adr/0008-pgvector-index.md`.

**The app must connect as a restricted role** (`docs/adr/0010-row-level-security.md`): PostgreSQL row-level security
keeps the tenants apart, and it does not apply to a superuser or to a role with `BYPASSRLS`, so the start is refused for
both. The role owns the tables and creates them at startup. **The server needs the `pgvector` extension** (the image
`pgvector/pgvector:pg16` has it), which only an administrator can create. Once, as the administrator, in the database:

```sql
CREATE EXTENSION vector;
CREATE ROLE document_app LOGIN NOSUPERUSER NOCREATEDB NOCREATEROLE NOREPLICATION NOBYPASSRLS PASSWORD '...';
GRANT USAGE, CREATE ON SCHEMA public TO document_app;
```

If the tables already exist and belong to the administrator, hand each of them and the function
`review_events_append_only()` to that role (`ALTER TABLE ... OWNER TO`, `ALTER FUNCTION ... OWNER TO`).
**Back up with the administrator**: `pg_dump` as the application role fails on the protected tables.

With `DATABASE_URL` the document vectors are stored in PostgreSQL, per tenant (`docs/adr/0008-pgvector-index.md`);
`CHROMA_SERVER_URL` and the `chroma_data/` folder are then ignored. **Existing documents have no vectors there yet**
(migrated from SQLite, or indexed by an earlier release in Chroma): a question that includes one is refused with a "not
indexed" message. Until a re-indexing command exists, remove such a document and upload it again.

#### Tenants, alerts and upgrading an existing SQLite file
Documents, deadlines, the company profile, chat, alert recipients and the alert log belong to a tenant
(`docs/adr/0007-tenant-scoped-global-stores.md`). The daily alert run is
`python -m app.alerts.run [--dry-run] [--tenant ID | --all-tenants]`: one tenant (`DEFAULT_TENANT_ID` without a flag), or
every tenant that has an active deadline. The SMTP and Twilio accounts are shared by the installation.

**Alert delivery** (`docs/adr/0012-alert-outbox-and-scheduler.md`). A message is claimed before it is sent, so the UI,
the API and scheduled runs may overlap. A failed send is tried again by the next run. If a process stops between sending
and recording, nobody can know whether the message left: after `ALERT_CLAIM_TIMEOUT_SECONDS` (default `900`) it is marked
`unknown`, a warning is logged and it is **not** sent again; check with the recipients. When upgrading, restart every
process that can send at the same time.

**Back up the SQLite file before the first start of this release.** It assigns the existing profile, conversations,
recipients and alert log to tenants and keeps the replaced tables as `company_profile_legacy` and
`alert_recipients_legacy`. An earlier release cannot use the upgraded file.

The UI, the API and the worker keep a connection pool (per process, `docs/adr/0006-connection-pool-and-containers.md`):

| Variable | Default | Meaning |
| :--- | :--- | :--- |
| `DB_POOL_MIN_SIZE` | `1` | Connections kept open (may be `0`) |
| `DB_POOL_MAX_SIZE` | `10` | Upper limit; keep the sum over all processes below the server's `max_connections` |
| `DB_POOL_TIMEOUT_SECONDS` | `10` | Longest wait for a free connection, and for the pool to start |

A bad value or an unreachable server stops the start. The pool is never used in SQLite mode or by the command line tools.

#### Personal data export and erasure
`docs/adr/0020-gdpr-personal-data-export-and-erasure.md`. Two routes, admin only (`privacy.manage`), both `POST` with the subject in the
body: `/v1/privacy/export` (a user, an alert recipient, or the places where a text occurs in the documents you list) and
`/v1/privacy/erasure` (a user or a recipient; never a text). An erasure deletes the user's conversations and messages, replaces the user
by a keyed alias on their documents and jobs, deletes the recipient and the deliveries not yet made, replaces the address in the alert log,
and appends an immutable `erasure_ledger` entry. **The review audit trail is never changed**: an erased reviewer is shown as the alias
when it is read. The receipt names what stays (`review_events`, `backups`, `logs`, `model_provider`).

| Variable | Default | Meaning |
| :--- | :--- | :--- |
| `ERASURE_KEY` | none (required) | At least 32 bytes of a random string. Without it an erasure is `503 erasure_not_configured`. Keep it out of the database, the backups and git, and never change it (it fixes every alias). With it, once a user was erased, the audit trail cannot be read until it is set again |

Details, the body of each request and the steps after a restore: `docs/pilot-setup.md` §6c.

### 4. Run with Docker Compose
Six services on one host: `ui` (Streamlit), `api` (FastAPI), `worker` (Celery, two jobs at a time), `beat` (the daily
alert schedule), `postgres` (16 with `pgvector`: data and vectors) and `redis` (7).

```bash
# in .env: set POSTGRES_PASSWORD, POSTGRES_APP_PASSWORD, the AUTH_* settings of the API, and GEMINI_API_KEY for upload,
# extraction and chat
docker compose up -d --build
docker compose ps          # wait until every service is "healthy"
```

The UI is at `http://127.0.0.1:8501`, the API at `http://127.0.0.1:8000/v1` (docs at `/docs`).
The API and the UI verify tokens; **neither has TLS of its own**. Both are published on localhost only; to serve anyone else, add
the TLS proxy ("TLS reverse proxy", below) and never publish these two ports beyond localhost. PostgreSQL and Redis are reachable only
inside the compose network.

The stack uses PostgreSQL, so `AUTH_MODE=headers` is refused: set `AUTH_ISSUER`, `AUTH_AUDIENCE` and a key source in
`.env` (table under "API authentication and roles"). Without them the `api` service does not become healthy and `ui`
and `worker` do not start. For a key file, mount it with a `docker-compose.override.yml` next to the compose file and
set `AUTH_PUBLIC_KEY_FILE=/etc/platform/auth_public.pem`. The same file mounts the UI's `secrets.toml` if you use the
sign-in button (it is not part of the image):

```yaml
services:
  api:
    volumes:
      - ./auth_public.pem:/etc/platform/auth_public.pem:ro
  ui:
    volumes:
      - ./auth_public.pem:/etc/platform/auth_public.pem:ro
      - ./.streamlit/secrets.toml:/app/.streamlit/secrets.toml:ro
```

Set in `.env` (compose reads it, and passes every other application setting in it to `ui`, `api`, `worker` and
`beat`):

| Variable | Default | Meaning |
| :--- | :--- | :--- |
| `POSTGRES_PASSWORD` | none, **required** | Password of the database administrator. Set it before the first start: changing it later does not change an existing database. It is not passed to the application |
| `POSTGRES_APP_PASSWORD` | none, **required** | Password of the role the application connects as. Use a different one. To change it later, run the role script again (below) |
| `POSTGRES_APP_USER` | `document_app` | That role (letters, digits, `_`); must differ from `POSTGRES_USER` |
| `GEMINI_API_KEY` | none | Needed for every model call |
| `AUTH_ISSUER`, `AUTH_AUDIENCE`, `AUTH_JWKS_URL` or `AUTH_PUBLIC_KEY_FILE` | none, **required** | How the API and the UI verify tokens; the other `AUTH_*` settings are optional |
| `POSTGRES_USER` / `POSTGRES_DB` | `app` / `app` | Database administrator and database name (letters, digits, `_`) |
| `BIND_ADDRESS` | `127.0.0.1` | Host address the UI and API ports are published on |
| `UI_PORT` / `API_PORT` | `8501` / `8000` | Published host ports |
| `DB_POOL_MIN_SIZE`, `DB_POOL_MAX_SIZE`, `DB_POOL_TIMEOUT_SECONDS` | see above | Connection pool of each process |
| `CELERY_WORKER_CONCURRENCY` | `2` | Jobs the `worker` runs at once (see below) |
| `ALERT_DISPATCH_TIME` | none | `HH:MM` in **UTC**: when the alerts of every tenant are sent each day. Unset: nothing is scheduled |
| `ALERT_CLAIM_TIMEOUT_SECONDS` | `900` | When a send with no recorded outcome is marked `unknown` |

Set by `docker-compose.yml` for the containers (a value in `.env` does not override these):

| Variable | Value in the stack |
| :--- | :--- |
| `DATABASE_URL` | `postgresql://<application role>@postgres:5432/<database>` (no password in the URL) |
| `PGPASSWORD` | `POSTGRES_APP_PASSWORD`, read by the PostgreSQL client library |
| `ASSISTANT_DB_PATH` | `/data/assistant.db` (not written while `DATABASE_URL` is set) |
| `JOB_STAGING_DIR` | `/data/job_staging` (uploads waiting for the worker) |
| `JOB_BACKEND` | `celery` |
| `CELERY_BROKER_URL` | `redis://redis:6379/0` |

**Worker concurrency** (`docs/adr/0011-concurrency-and-multi-worker.md`). `CELERY_WORKER_CONCURRENCY` is `2` by default
with `DATABASE_URL` and `1` without it; above `1` without PostgreSQL the worker refuses to start. Before raising it,
check two limits: each job may make up to 3 model calls at once, so the Gemini quota is reached sooner (and a document
that waits longer than `JOB_STALE_SECONDS` is reported as lost); and each job process has its own connection pool of up
to `DB_POOL_MAX_SIZE` connections. Restart the `worker` after a change.

**Two database roles** (`docs/adr/0010-row-level-security.md`). `POSTGRES_USER` administers the server and bypasses
row-level security; `ui`, `api`, `worker` and `beat` connect as `POSTGRES_APP_USER`, which cannot. The script
`deploy/postgres/10-app-role.sh` creates that role when the database volume is first initialised. **A volume from an
earlier release does not run it by itself**: back up the volumes, set `POSTGRES_APP_PASSWORD`, then run it once. It
also hands the existing tables to the new role.

```bash
docker compose stop ui api worker
docker compose up -d --wait postgres
docker compose exec postgres sh /docker-entrypoint-initdb.d/10-app-role.sh
docker compose up -d
```

A logical backup (`pg_dump`) must run as `POSTGRES_USER`: "Backup and restore" below does exactly that.

**Pilot, sign-in and smoke test.** `docs/pilot-setup.md` explains how to connect your identity provider, how to try the whole
flow with a real Keycloak (`docker-compose.keycloak.yml`, `deploy/keycloak/setup.py`; ADR 0018), the end-to-end test in
`tests/e2e/` (`-m e2e`, never in the gate) and what a pilot with real users still lacks. **On Windows start Compose from a
path with an upper-case drive letter** (`D:\...`): from `d:\...` the build fails with `additional privileges requested`.

**Data** lives in the named volumes `app_data`, `postgres_data` and `redis_data`; it survives
`docker compose down`. `docker compose down -v` **deletes it**. Back up the database as described under "Backup and restore"; `app_data` and `redis_data` hold only
uploads waiting for a job, the alert scheduler's state and the job queue, which are not restored.
A new stack starts empty: moving an existing local install into it is not covered yet.

**Upgrading a stack that ran Chroma:** back up the volumes, then `docker compose up -d --build --remove-orphans`. The
database volume is reused and the major version stays 16, but `pgvector/pgvector:pg16` is built on an older Debian than
`postgres:16`, so PostgreSQL logs a *collation version mismatch*. Rebuild the indexes with the application stopped:

```bash
docker compose stop ui api worker
docker compose exec postgres psql -U app -d app -c "REINDEX DATABASE app" -c "ALTER DATABASE app REFRESH COLLATION VERSION"
docker compose up -d
```

(Use your `POSTGRES_USER` / `POSTGRES_DB` if you changed them.) The old `chroma_data` volume is no longer used and is
left in place; the documents indexed there need to be uploaded again.

**Alerts** are sent by the stack only when `ALERT_DISPATCH_TIME` is set in `.env` (with the `SMTP_*` / `TWILIO_*`
settings): `beat` then hands the run for every tenant to the `worker` once a day, at that UTC time. Restart `beat` after a
change. A run the worker does not take within 12 hours is dropped. To see what would be sent, without sending:
```bash
docker compose run --rm api python -m app.alerts.run --all-tenants --dry-run
```

#### TLS reverse proxy (optional)
`docker-compose.tls.yml` adds one service, `proxy` ([Caddy](https://caddyserver.com) 2, pinned), in front of `ui` and `api`
(`docs/adr/0019-pilot-security-backup-rate-limiting.md`; `docker-compose.yml` is unchanged). Users open `https://<PUBLIC_HOST>/`
for the UI and `https://<PUBLIC_HOST>/v1/...` for the API; `/docs` and `/openapi.json` are not forwarded. The proxy replaces
`X-Forwarded-For` with the real client address, and the `api` accepts that header from the proxy's own address only (uvicorn
`--forwarded-allow-ips`, never `*`), which is what makes the per-IP rate limit and the logs see the client.

```bash
# in .env: PUBLIC_HOST=platform.example.com   (PROXY_* below are optional)
docker compose -f docker-compose.yml -f docker-compose.tls.yml up -d --build
# with the trial identity provider as well:  -f docker-compose.yml -f docker-compose.keycloak.yml -f docker-compose.tls.yml
```

| Variable | Default | Meaning |
| :--- | :--- | :--- |
| `PUBLIC_HOST` | none, **required** | The name users type, and that the certificate must name |
| `PROXY_TLS` | `internal` | `internal`: Caddy's own certificate authority (browsers warn once; for trials). `/certs/tls.crt /certs/tls.key`: your certificate and key, put in `deploy/proxy/certs/` (git-ignored; the key must be readable in the container). An e-mail address: a public certificate by ACME (needs ports 80 and 443 reachable from the Internet) |
| `PROXY_HSTS` | `max-age=0` | Value of `Strict-Transport-Security`. Set `max-age=31536000` once the certificate is a real one: on `localhost` an HSTS pin would also force https on the plain ports |
| `PROXY_MAX_BODY` | `210MB` | Largest request body (the UI accepts 200 MB, the API 25 MiB per upload) |
| `PROXY_BIND_ADDRESS` | `127.0.0.1` | Host address the proxy is published on. To serve other machines set the host's address **here** and leave `BIND_ADDRESS` alone: only the TLS port is then reachable |
| `PROXY_HTTPS_PORT` / `PROXY_HTTP_PORT` | `443` / `80` | Published host ports (the redirect from http assumes 443) |
| `PROXY_SUBNET` / `PROXY_IPV4` | `172.30.77.0/24` / `172.30.77.10` | The compose network and the proxy's fixed address in it. Change both together, to an unused range |

On **Docker Desktop** (Windows, macOS) every client looks like the NAT gateway, so the per-IP rate limit is shared by all users; on a Linux host the client address is the real one. When the TLS port is not 443, the redirect from http drops the port.

After the switch, register `https://<PUBLIC_HOST>/oauth2callback` as the redirect URL at the identity provider and in
`secrets.toml` (`redirect_uri`), and set `AUTH_*` as before. The proxy gets no secret of `.env`. It is a TLS terminator, not a firewall:
it does not authenticate (the API and the UI do) and it does not limit requests (the API does, per address and per person).

#### Backup and restore
`docs/adr/0019-pilot-security-backup-rate-limiting.md`. One command line for both stores,
`python -m app.storage.backup_cli`. An archive (`.tar.gz`) holds a manifest with a checksum of every file and nothing else: no
`.env`, no Keycloak files, no tenant list. **It holds personal data**: it is written for its owner only (`0600` in a `0700`
folder), and with `BACKUP_ENCRYPTION_KEY` set it is also encrypted and authenticated (see "Encrypted, scheduled backups" below,
ADR 0022; without a key it is written in clear text, with a warning). Keep copies off the host. A restore is of the whole
installation (every tenant); there is no per-tenant restore.

**PostgreSQL (the Docker stack).** The tools run as the *administrator* (`POSTGRES_USER`), never as the application role, because
row-level security hides rows from that role and its dump would be partial yet look complete (`backup` refuses such a role).
Give the administrator's URL in the **shell**, not in `.env`: compose passes every setting of `.env` to the application
containers, and this URL holds the administrator's password.

```bash
export BACKUP_DATABASE_URL='postgresql://app:<POSTGRES_PASSWORD, url-encoded>@postgres:5432/app'   # POSTGRES_USER / _DB
# the programs run inside the container (no client tools needed on the host, versions match); the host name is not used there
python -m app.storage.backup_cli postgres backup --docker-service postgres
python -m app.storage.backup_cli postgres verify backups/postgres-<UTC stamp>.tar.gz
```

Rehearse a restore **in a new database** before you need one, and check row-level security there:

```bash
python -m app.storage.backup_cli postgres restore backups/postgres-<stamp>.tar.gz --docker-service postgres \
    --target-database restore_test --create-target          # ends with the row-level security check
```

To restore for real: stop `ui`, `api`, `worker` and `beat`; restore into the database with `--replace` (it overwrites the objects of
the dump, in one transaction that stops at the first error); start the services. The restore ends with
`verify_row_security`: row-level security enabled **and forced** on every table, both policies, the `vector` extension, and no
table owned by a role that bypasses the policies. `postgres verify-rls [--database NAME]` runs that check alone, at any time.
If it fails, **do not start the application on that database**. A dump restores only into the same or a newer PostgreSQL
major version, with the application roles (`document_app`, created by `deploy/postgres/10-app-role.sh`) already present.

**After any restore**, keep `beat` and the worker stopped and `ALERT_DISPATCH_TIME` unset until you have run
`docker compose run --rm api python -m app.alerts.run --all-tenants --dry-run`: an alert sent after the backup is not in the restored
log and would be sent again. Queued uploads (`app_data`) are not part of the backup; their jobs fail by the stale-job check.

| Variable | Where | Meaning |
| :--- | :--- | :--- |
| `BACKUP_DATABASE_URL` | the shell that runs the tool, **never `.env`** (the tool refuses to start if `.env` defines it) | `postgresql://administrator:password@host:port/database`. With `--docker-service` only the user, password and database name are used |
| `--docker-service NAME`, `--compose-file F` | command line | Run `pg_dump`, `pg_restore` and `psql` with `docker compose [-f F ...] exec -T NAME` (the password is forwarded by name, never written on a command line) |

**SQLite and Chroma (a local install).** Stop the app, the API and the workers first (Chroma's folder is copied as it is, and the
backup is refused if a file changes meanwhile). The database is copied with SQLite's online backup, so it is consistent even
while something reads it.

```bash
python -m app.storage.backup_cli sqlite backup                        # ASSISTANT_DB_PATH and chroma_data/ -> backups/sqlite-<stamp>.tar.gz
python -m app.storage.backup_cli sqlite backup --no-chroma            # database only (vectors elsewhere, or none yet)
python -m app.storage.backup_cli sqlite verify backups/sqlite-<stamp>.tar.gz
# rehearse somewhere else first:
python -m app.storage.backup_cli sqlite restore backups/sqlite-<stamp>.tar.gz --target restored.db --chroma-dir restored_chroma
# for real: --target is ASSISTANT_DB_PATH by default; an existing file is refused unless --force, and then it is moved to
# <name>.before-restore-<stamp>, never deleted
python -m app.storage.backup_cli sqlite restore backups/sqlite-<stamp>.tar.gz --chroma-dir chroma_data --force
```

The tool never guesses what to copy: with `DATABASE_URL` set it refuses the SQLite commands unless the file is named
(`--source`), and with `CHROMA_SERVER_URL` set it refuses unless `--no-chroma` (back up that server's own volume). Exit codes:
`0` done, `1` refused or failed (nothing was changed), `2` it could not start (configuration, missing source).

#### Encrypted, scheduled backups (retention and an off-host copy)
`docs/adr/0022-encrypted-scheduled-retention-backups.md`; the step-by-step setup, with the key and the scheduler, is
`docs/pilot-setup.md` §6e. In short:

- **Encryption.** With `BACKUP_ENCRYPTION_KEY` (or `BACKUP_ENCRYPTION_KEY_FILE`) set, `backup` writes `<kind>-<stamp>.tar.gz.enc`: the
  same archive sealed in authenticated AES-256-GCM chunks with a key of its own per archive. `verify` and `restore` need the same key
  and authenticate **the whole file before anything is read or restored**: a flipped byte, a cut or extended file, a reordered chunk
  or a wrong key is refused (exit 1, nothing changed). An encrypted archive without a key exits 2. While a key is set a plain archive
  is refused too, unless you pass `--allow-unencrypted` (it has checksums but cannot be authenticated).
- **The key is a secret of the operator, not of the stack.** At least 32 bytes of a random string
  (`python -c "import secrets; print(secrets.token_urlsafe(48))"`), different from `ERASURE_KEY`. Keep it in the shell or root-only
  file of the scheduler (`BACKUP_ENCRYPTION_KEY_FILE` names a file), **never in `.env`** (compose hands `.env` to the application
  containers; the tool refuses to start if it, or an `RCLONE_*` / AWS credential, is there), never in the database, an archive or git,
  **and keep a copy offline** (a password manager or a safe, apart from the host): **without the key every backup is unreadable**.
- **Commands.**

```bash
python -m app.storage.backup_cli postgres run --output-dir /var/backups/document-platform --docker-service postgres   # or: sqlite run
python -m app.storage.backup_cli prune --output-dir /var/backups/document-platform [--dry-run]
python -m app.storage.backup_cli postgres verify /var/backups/document-platform/postgres-<stamp>.tar.gz.enc
```

  `run` is what a scheduler calls: **backup, verify the new archive, copy it off the host, prune old archives, then write
  `<output-dir>/.last-success-<kind>`** (a UTC time; written only when every step passed, so a monitor can alarm on an old one). If
  the backup or its verification fails nothing else is done and the new file is kept for inspection; the copy and the pruning are
  independent, so a remote that is down cannot stop old archives from being pruned. `run` needs a key unless `--allow-unencrypted`.
  A lock file (`.backup-run.lock`) refuses two runs at once; a run that died leaves it and the next one tells you to remove it.
- **Retention.** `BACKUP_RETENTION_COUNT` keeps the newest N valid archives, `BACKUP_RETENTION_DAYS` keeps every archive younger than
  N days; an archive is kept if either says so, and **the newest valid archive is always kept**. Only archives that were decrypted
  and checked in full are ever deleted: a damaged, tampered or wrongly keyed file is reported and left alone, and if a kind has
  archives but none verifies nothing is deleted and `prune` exits 1. Order and age come from the stamp in the file name, per kind.
  Without either setting nothing is pruned (`prune` then exits 2). A blank, zero or non-numeric value stops the command. This is also
  how long an erased person's data can survive in backups (ADR 0020).
- **Off-host copy.** `BACKUP_OFFSITE_REMOTE=<remote>:<path>` names a remote that `rclone` (an optional external program) already
  knows; its credentials live in rclone's config or `RCLONE_*` variables of the scheduler's shell. Only encrypted archives are sent,
  with `rclone copyto --immutable`, and the size on the remote is checked with `lsjson`. The tool **never deletes on the remote**
  (no `delete`, `sync`, `purge` or `move`): expire old copies with the bucket's lifecycle rule, and give the credential write access only.
- **Scheduling is the host's** (cron, a systemd timer, Windows Task Scheduler; recipes in `docs/pilot-setup.md` §6e). There is no
  compose scheduler service, because the application image has no PostgreSQL client and a container that could run the backup
  would need the Docker socket or the administrator's password.
- **A SQLite install with Chroma** is only consistent with the application stopped: `run` refuses (exit 1) if the vector store changes
  while it is copied, so schedule it for a quiet hour with the app stopped, or use `--no-chroma`.

| Variable | Where | Meaning |
| :--- | :--- | :--- |
| `BACKUP_ENCRYPTION_KEY` / `BACKUP_ENCRYPTION_KEY_FILE` | the scheduler's shell or a root-only file, **never `.env`** | The key (at least 32 bytes) or the path of a file holding it; not both. Unset: archives are written in clear text |
| `BACKUP_RETENTION_COUNT`, `BACKUP_RETENTION_DAYS` | the scheduler's shell | Whole numbers from 1 (count up to 10000, days up to 36500). Unset: nothing is pruned |
| `BACKUP_OFFSITE_REMOTE` | the scheduler's shell | `<remote>:<path>` of an rclone remote (at least two characters before the colon; no credentials, URL or connection string). Unset: no off-host copy |

### 5. Run System Healthcheck
Verify registry schemas, SQLite tables, and the complete test suite:
```bash
python check_health.py
```

---

## Running Automated Tests

All core logic, schema registries, deterministic calculators, database models, scoped exporters, batch pipelines, and alert systems are verified offline via Pytest:

```bash
python -m pytest -q -p no:cacheprovider
```

Sample output (abridged; the full run takes several minutes):
```text
============================= test session starts =============================
platform win32 -- Python 3.12.0, pytest-9.1.1, pluggy-1.6.0
rootdir: D:\ai-document-assistant
configfile: pytest.ini
testpaths: tests
...
tests\worker\test_worker_pool.py ....                                    [100%]

=============== 3259 passed, 8 deselected ================
```

The authoritative gate is `python check_health.py` (exit code 0): schema registry, database initialisation, this suite and `mypy --strict`. Tests that need a real PostgreSQL server are opt-in (`TEST_DATABASE_URL`, see `docs/adr/0008-pgvector-index.md`).

---

## Known Limitations & Roadmap

### Current Limitations
* **Single Shared Chroma Collection (SQLite installs):** Vector chunks reside in one persistent Chroma collection filtered at query time by the session's document ids, without a tenant. PostgreSQL installs keep tenant-scoped vectors (`pgvector`).
* **No re-indexing command:** documents without vectors in `pgvector` must be uploaded again. The same applies to chunks indexed before ADR 0015: they carry no position and are not merged into one source until the document is uploaded again.
* **Command line tools are unauthenticated:** The API and the UI verify tokens and roles; the command line tools do not. Header mode (`AUTH_MODE=headers`) verifies nothing.
* **OIDC sign-in is untested against a real provider:** the redirect flow of the UI has not been tried with one (pasting an access token works).
* **No requeue for `unknown` alert deliveries:** a delivery left in `unknown` needs a person to check with the recipients; there is no command to send it again (`docs/adr/0012-alert-outbox-and-scheduler.md`).
* **Hybrid retrieval latency is unmeasured:** the lexical leg scans the text of the question's scope; its cost on a large scope has not been measured (`docs/adr/0017-hybrid-retrieval-engine.md`).
* **Streamlit UI runs extraction in its own process:** the background jobs (Celery) are reached through the API; the UI does not submit them.

### Done in Phase 2
FastAPI `/v1` with bearer-token roles, background jobs, PostgreSQL with row-level security and `pgvector`, Docker Compose, concurrent workers, the alert outbox and scheduler, UI sign-in, the monthly KPI trend, adaptive embedding batches with large-document RAG, hierarchical child records for permit conditions, hybrid retrieval (BM25 + dense, RRF), an optional TLS reverse proxy, backup and restore, API rate limits, and personal data export and erasure. The decisions are in `docs/adr/` (`0001`–`0020`).

### Planned
* **Internal compliance & regulatory database:** company authorizations, past audits and statutory texts (D.Lgs. 81/08, D.Lgs. 152/06, DM 02/09/2021) as local ground truth.
* **Telemetry:** Prometheus metrics. Directory integration (LDAP) is expected to go through the OIDC provider, not to be built here.
* **Phase 3, fully on-premises models:** local LLM, vision/OCR and embeddings behind a provider layer (`app/ai/providers/`, which does not exist yet), with no document leaving the perimeter.

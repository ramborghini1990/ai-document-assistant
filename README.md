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
| **Test Framework** | Pytest | Automated test suite with dynamic temp-database isolation (2344/2344 passing) |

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
`API_MAX_UPLOAD_BYTES` caps an upload (default 25 MiB).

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
The API and the UI verify tokens; **neither has TLS**. Both are published on localhost only; do not expose them without
TLS. PostgreSQL and Redis are reachable only inside the compose network.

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

A logical backup (`pg_dump`) must run as `POSTGRES_USER`.

**Data** lives in the named volumes `app_data`, `postgres_data` and `redis_data`; it survives
`docker compose down`. `docker compose down -v` **deletes it**. Back up all three together with the stack stopped.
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

### 5. Run System Healthcheck
Verify registry schemas, SQLite tables, and the complete test suite:
```bash
python check_health.py
```

---

## Running Automated Tests

All core logic, schema registries, deterministic calculators, database models, scoped exporters, batch pipelines, and alert systems are verified offline via Pytest:

```bash
pytest -v -p no:cacheprovider
```

Sample output:
```text
============================= test session starts =============================
platform win32
rootdir: D:\ai-document-assistant
configfile: pytest.ini
testpaths: tests
plugins: anyio-4.15.1
collected 45 items

tests/test_alerts.py::test_alert_engine_full PASSED                      [  2%]
tests/test_alerts.py::test_scan_deadlines_max_overdue_days PASSED        [  4%]
tests/test_alerts.py::test_dispatch_alerts_configured_mock PASSED        [  6%]
tests/test_alerts.py::test_deactivate_all_deadlines_clears_registry PASSED [  8%]
tests/test_alerts.py::test_recipient_deactivation_and_reactivation PASSED [ 11%]
tests/test_config.py::test_default_config_values PASSED                  [ 13%]
tests/test_config.py::test_dynamic_db_path PASSED                        [ 15%]
tests/test_config.py::test_chunker_uses_config PASSED                    [ 17%]
tests/test_database.py::test_database_lifecycle PASSED                   [ 20%]
tests/test_database.py::test_company_profile PASSED                      [ 22%]
tests/test_document_chat_context.py::test_build_document_structured_context_extracted_and_calculated PASSED [ 24%]
tests/test_document_chat_context.py::test_build_document_structured_context_with_live_calculation PASSED [ 26%]
tests/test_document_chat_context.py::test_build_document_structured_context_empty_and_edge_cases PASSED [ 28%]
tests/test_document_chat_context.py::test_build_document_structured_context_multiple_records PASSED [ 31%]
tests/test_document_chat_context.py::test_build_rag_prompt_with_structured_context_and_provenance_rules PASSED [ 33%]
tests/test_document_chat_context.py::test_build_chat_structured_context_filters_active_documents_and_collects_guidelines PASSED [ 35%]
tests/test_document_chat_context.py::test_build_chat_structured_context_edge_cases PASSED [ 37%]
tests/test_pipeline.py::test_routing_is_deterministic_and_overridable_by_tiebreak PASSED [ 40%]
tests/test_pipeline.py::test_batch_run_merge_idempotence_and_eviction PASSED [ 42%]
tests/test_pipeline.py::test_stale_deadline_deactivated_when_record_changes PASSED [ 44%]
tests/test_pipeline.py::test_unconfigured_notifier_is_not_logged_as_sent PASSED [ 46%]
tests/test_pipeline.py::test_exporter_explains_unanalyzed_documents PASSED [ 48%]
tests/test_platform_excel.py::test_platform_excel_4_sheets_structure PASSED [ 51%]
tests/test_platform_excel.py::test_platform_excel_regulatory_authorization_sheet_title_and_columns PASSED [ 53%]
tests/test_registry.py::test_schema_registry_loading PASSED              [ 55%]
tests/test_registry.py::test_legacy_shim PASSED                          [ 57%]
tests/test_registry.py::test_deterministic_calculators PASSED            [ 60%]
tests/test_registry.py::test_compute_expiry_date_and_leap_year PASSED    [ 62%]
tests/test_registry.py::test_date_and_field_normalizers PASSED           [ 64%]
tests/test_registry.py::test_regulatory_authorization_layout_and_fields PASSED [ 66%]
tests/test_registry.py::test_derived_dates_schema_validation PASSED      [ 68%]
tests/test_registry.py::test_personnel_training_derived_dates_integration PASSED [ 71%]
tests/test_registry.py::test_chat_guidelines_schema_validation PASSED    [ 73%]
tests/test_reports.py::test_scoped_reporting_isolation PASSED            [ 75%]
tests/test_reports.py::test_word_report_regulatory_authorization_sections_and_empty_safety PASSED [ 77%]
tests/test_review.py::test_review_roundtrip PASSED                       [ 80%]
tests/test_training_expiry.py::test_training_expiry_rules_and_leap_year PASSED [ 82%]
tests/test_training_expiry.py::test_training_expiry_preserves_extracted_and_edited PASSED [ 84%]
tests/test_training_expiry.py::test_training_expiry_integration_with_deadline_alerts PASSED [ 86%]
tests/test_training_expiry.py::test_training_expiry_edge_cases_and_warnings PASSED [ 88%]
tests/test_training_expiry.py::test_hr_training_certificate_schema_derived_dates PASSED [ 91%]
tests/test_ui_theme.py::test_metric_cards_render_values_tone_and_escape_html PASSED [ 93%]
tests/test_ui_theme.py::test_metric_delta_is_rendered_only_when_a_real_figure_is_supplied PASSED [ 95%]
tests/test_ui_theme.py::test_injected_css_has_no_unresolved_placeholders PASSED [ 97%]
tests/test_ui_theme.py::test_page_header_shows_official_slogan_and_escapes_tenant PASSED [100%]

============================= 45 passed in 3.40s ==============================
```

---

## Known Limitations & Future Roadmap (V2)

### Current Architecture Limitations (MVP Scope)
* **Single Shared Chroma Collection (SQLite installs):** Vector chunks reside in one persistent Chroma collection filtered at query time by the session's document ids, without a tenant. PostgreSQL installs keep tenant-scoped vectors (`pgvector`).
* **No re-indexing yet:** documents without vectors in `pgvector` must be uploaded again.
* **Command line tools are unauthenticated:** The API and the UI verify tokens and roles; the command line tools do not. Header mode (`AUTH_MODE=headers`) verifies nothing.
* **Embedding Batch Size:** Large documents (>100 pages) require external chunk batching during embedding to avoid single-call payload limits.

### Planned V2 Enhancements
* **FastAPI Backend Migration:** Decouple Streamlit to consume an asynchronous FastAPI REST/WebSocket backend.
* **Chunk Batching & Context Pagination:** Implement adaptive sub-batching during embedding and multi-page chunk merging for documents exceeding 300 pages.
#!/bin/sh
# The database role the application connects as (ADR 0010): neither superuser nor BYPASSRLS, so that row-level security
# applies to it. It owns the tables and creates them at startup.
#
# The postgres image runs this once, when the database volume is first initialised. It can be run again by hand, which
# is how an existing volume is upgraded and how the password is changed (README.md, "Run with Docker Compose"):
#   docker compose exec postgres sh /docker-entrypoint-initdb.d/10-app-role.sh
#
# The body is a subshell: the image sources a script that is not executable, and `set -u` must not outlive it.
(
    set -eu
    : "${POSTGRES_APP_USER:?POSTGRES_APP_USER is required}"
    : "${POSTGRES_APP_PASSWORD:?POSTGRES_APP_PASSWORD is required}"
    if [ "$POSTGRES_APP_USER" = "$POSTGRES_USER" ]; then
        echo "POSTGRES_APP_USER must differ from POSTGRES_USER: the administrator bypasses row-level security" >&2
        exit 1
    fi
    psql -v ON_ERROR_STOP=1 --single-transaction --username "$POSTGRES_USER" --dbname "$POSTGRES_DB" <<'SQL'
\getenv app_user POSTGRES_APP_USER
\getenv app_password POSTGRES_APP_PASSWORD
-- the extension is not "trusted": only the administrator can create it
CREATE EXTENSION IF NOT EXISTS vector;
SELECT format('CREATE ROLE %I', :'app_user') WHERE NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = :'app_user')
\gexec
ALTER ROLE :"app_user" WITH LOGIN NOSUPERUSER NOCREATEDB NOCREATEROLE NOREPLICATION NOBYPASSRLS PASSWORD :'app_password';
GRANT USAGE, CREATE ON SCHEMA public TO :"app_user";
-- an existing volume: the application's tables and function, created by the administrator for an earlier release, change
-- owner. Nothing else in the schema is touched.
SELECT format('ALTER TABLE public.%I OWNER TO %I', tablename, :'app_user') FROM pg_tables
 WHERE schemaname = 'public' AND tableowner <> :'app_user' AND tablename IN (
   'users', 'documents', 'document_pages', 'extraction_results', 'extraction_records', 'review_events', 'deadlines',
   'jobs', 'company_profile', 'conversations', 'messages', 'alert_recipients', 'alert_log', 'alert_outbox',
   'kpi_snapshots', 'document_chunks', 'erasure_ledger', 'model_usage')
\gexec
SELECT format('ALTER FUNCTION public.%I() OWNER TO %I', proname, :'app_user') FROM pg_proc
 WHERE pronamespace = 'public'::regnamespace AND proname IN ('review_events_append_only', 'erasure_ledger_append_only')
\gexec
SQL
)

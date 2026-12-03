"""
Centralized Configuration Module.
Loads environment variables and exposes unified settings with production defaults.
"""
import os
from pathlib import Path
from typing import Optional
from dotenv import load_dotenv

# بارگذاری خودکار متغیرهای محیطی از فایل .env در ریشه پروژه
ROOT_DIR = Path(__file__).resolve().parent.parent
load_dotenv(ROOT_DIR / ".env")

# --- تنظیمات مدل‌های هوش مصنوعی (Google Gemini) ---
GEMINI_MODEL: str = os.getenv("GEMINI_MODEL", "gemini-3.6-flash")
GEMINI_EMBEDDING_MODEL: str = os.getenv("GEMINI_EMBEDDING_MODEL", "gemini-embedding-001")

# --- تنظیمات خط لوله RAG و چانکینگ ---
RAG_CHUNK_SIZE: int = int(os.getenv("RAG_CHUNK_SIZE", "1000"))
RAG_CHUNK_OVERLAP: int = int(os.getenv("RAG_CHUNK_OVERLAP", "200"))
RAG_TOP_K: int = int(os.getenv("RAG_TOP_K", "4"))
CHROMA_COLLECTION_NAME: str = os.getenv("CHROMA_COLLECTION_NAME", "document_chunks")

# --- تنظیمات پایش و هشدارهای سررسید ---
ALERT_MAX_OVERDUE_DAYS: int = int(os.getenv("ALERT_MAX_OVERDUE_DAYS", "30"))

# --- مسیر پایگاه داده SQLite با ارزیابی پویا جهت ایزوله‌سازی آزمون‌ها ---
def get_db_path() -> str:
    """دریافت پویای مسیر فایل دیتابیس با اولویت متغیر محیطی ASSISTANT_DB_PATH."""
    return os.getenv("ASSISTANT_DB_PATH", "assistant.db")


POSTGRES_SCHEMES = ("postgresql://", "postgres://")


def get_database_url() -> Optional[str]:
    """`DATABASE_URL`: unset means SQLite (`get_db_path()`); a `postgresql://` URL selects the PostgreSQL backend.

    Read on every call. A blank or unsupported value is a configuration error, never a silent fallback to SQLite.
    The value is never put in an error message, because it can carry a password.
    """
    value = os.getenv("DATABASE_URL")
    if value is None:
        return None
    if not value.startswith(POSTGRES_SCHEMES):
        raise ValueError("DATABASE_URL must start with postgresql:// or postgres:// (unset it to use SQLite).")
    return value


# --- Tenancy (ADR-012): a single-company on-prem install runs entirely under this tenant ---
DEFAULT_TENANT_ID: str = "default"


def get_default_tenant_id() -> str:
    """Return the tenant used when a repository call names none.

    Read from the environment on every call (like `get_db_path`) so tests can override it. Unset means
    `DEFAULT_TENANT_ID`; a variable that is set but blank is a configuration error, never a silent fallback.
    """
    value = os.getenv("DEFAULT_TENANT_ID")
    if value is None:
        return DEFAULT_TENANT_ID
    if not value.strip():
        raise ValueError("DEFAULT_TENANT_ID is set but blank: unset it or give it a value.")
    return value

# --- Background jobs (ADR 0003). Read from the environment on every call, like `get_db_path`. ---
JOB_BACKENDS = ("sync", "thread", "celery")


def get_job_backend() -> str:
    """`JOB_BACKEND`: `thread` (default, in-process pool), `sync` (runs inside the request; tests) or `celery`.
    A value that is set but blank or unknown is a configuration error, never a silent fallback."""
    value = os.getenv("JOB_BACKEND")
    if value is None:
        return "thread"
    if value not in JOB_BACKENDS:
        raise ValueError(f"JOB_BACKEND must be one of {', '.join(JOB_BACKENDS)} (got {value!r}).")
    return value


def get_job_staging_dir() -> Path:
    """`JOB_STAGING_DIR`: where uploads wait for their ingestion job. Default `data/job_staging` under the project.
    API and workers must share it."""
    value = os.getenv("JOB_STAGING_DIR")
    if value is None:
        return ROOT_DIR / "data" / "job_staging"
    if not value.strip():
        raise ValueError("JOB_STAGING_DIR is set but blank: unset it or give it a path.")
    return Path(value)


def _positive_int_env(name: str, default: int) -> int:
    value = os.getenv(name)
    if value is None:
        return default
    try:
        number = int(value)
    except ValueError:
        raise ValueError(f"{name} must be a positive whole number of seconds (got {value!r}).") from None
    if number <= 0:
        raise ValueError(f"{name} must be a positive whole number of seconds (got {value!r}).")
    return number


def get_job_stale_seconds() -> int:
    """`JOB_STALE_SECONDS` (default 900): a running job without a heartbeat for this long is failed (`worker_lost`).
    Keep it above the longest single model call."""
    return _positive_int_env("JOB_STALE_SECONDS", 900)


def get_job_queue_ttl_seconds() -> int:
    """`JOB_QUEUE_TTL_SECONDS` (default 3600): a job still queued after this long is failed (`expired`)."""
    return _positive_int_env("JOB_QUEUE_TTL_SECONDS", 3600)

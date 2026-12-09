"""
Centralized Configuration Module.
Loads environment variables and exposes unified settings with production defaults.
"""
import os
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Optional, Tuple
from urllib.parse import urlsplit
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


# --- Vector store location (ADR 0006). Read on every call. ---
def get_chroma_server() -> Optional[Tuple[str, int, bool]]:
    """`CHROMA_SERVER_URL` as `(host, port, ssl)`; unset means the local persistent store (`chroma_data/`). The only
    accepted form is `http://host:port` or `https://host:port`. Anything else, blank included, is a configuration error,
    never a silent fallback to the local store. The value is never put in an error message."""
    value = os.getenv("CHROMA_SERVER_URL")
    if value is None:
        return None
    try:
        parts = urlsplit(value)
        host, port = parts.hostname, parts.port
    except ValueError:
        host, port = None, None
    if (not host or not port or parts.scheme not in ("http", "https") or parts.username is not None
            or parts.password is not None or parts.path not in ("", "/") or parts.query or parts.fragment):
        raise ValueError("CHROMA_SERVER_URL must be http://host:port or https://host:port "
                         "(unset it to use the local vector store).")
    return host, port, parts.scheme == "https"


def is_chroma_server_set() -> bool:
    """Whether `CHROMA_SERVER_URL` is set at all, valid or not: PostgreSQL installs ignore it and say so (ADR 0008)."""
    return os.getenv("CHROMA_SERVER_URL") is not None


# --- PostgreSQL connection pool (ADR 0006). Used by long-running processes only; read on every call. ---
def _whole_number_env(name: str, default: int, minimum: int) -> int:
    value = os.getenv(name)
    if value is None:
        return default
    try:
        number = int(value)
    except ValueError:
        raise ValueError(f"{name} must be a whole number of at least {minimum} (got {value!r}).") from None
    if number < minimum:
        raise ValueError(f"{name} must be a whole number of at least {minimum} (got {value!r}).")
    return number


def get_db_pool_sizes() -> Tuple[int, int]:
    """`(DB_POOL_MIN_SIZE, DB_POOL_MAX_SIZE)`, default `(1, 10)`, per process. Keep the sum of the maxima of all
    processes below the server's `max_connections`."""
    min_size = _whole_number_env("DB_POOL_MIN_SIZE", 1, 0)
    max_size = _whole_number_env("DB_POOL_MAX_SIZE", 10, 1)
    if min_size > max_size:
        raise ValueError(f"DB_POOL_MIN_SIZE ({min_size}) must not be greater than DB_POOL_MAX_SIZE ({max_size}).")
    return min_size, max_size


def get_db_pool_timeout_seconds() -> int:
    """`DB_POOL_TIMEOUT_SECONDS` (default 10): how long to wait for a free connection, and for the pool to start."""
    return _whole_number_env("DB_POOL_TIMEOUT_SECONDS", 10, 1)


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


def get_alert_claim_timeout_seconds() -> int:
    """`ALERT_CLAIM_TIMEOUT_SECONDS` (default 900): an alert claimed this long ago whose outcome was never recorded is
    marked `unknown` and not sent again (ADR 0012). Keep it well above the longest single send."""
    return _positive_int_env("ALERT_CLAIM_TIMEOUT_SECONDS", 900)


def get_alert_dispatch_time() -> Optional[Tuple[int, int]]:
    """`ALERT_DISPATCH_TIME` (`HH:MM`, UTC): when the scheduler sends the daily alerts of every tenant (ADR 0012). Unset
    means no schedule; anything else than a time of day, blank included, is a configuration error."""
    value = os.getenv("ALERT_DISPATCH_TIME")
    if value is None:
        return None
    found = re.fullmatch(r"([01][0-9]|2[0-3]):([0-5][0-9])", value)
    if found is None:
        raise ValueError(f"ALERT_DISPATCH_TIME must be a time of day written HH:MM, in UTC (got {value!r}).")
    return int(found.group(1)), int(found.group(2))


# --- Worker concurrency (ADR 0011). Read from the environment on every call. ---
def check_worker_concurrency(jobs_at_once: object, *, autoscale: object = None) -> None:
    """Without `DATABASE_URL` a worker runs one job at a time: the vectors are in Chroma's local store, which is not
    built for several writing processes. Anything else raises `ValueError`; PostgreSQL has no such limit."""
    if get_database_url() is None and (jobs_at_once != 1 or autoscale):
        raise ValueError("Without DATABASE_URL a worker runs one job at a time (SQLite and Chroma's local store): "
                         "remove CELERY_WORKER_CONCURRENCY, -c and --autoscale, or use PostgreSQL.")


def get_celery_worker_concurrency() -> int:
    """`CELERY_WORKER_CONCURRENCY`: how many jobs one Celery worker runs at once. Default 2 with `DATABASE_URL`, 1
    without it. Blank, zero, not a whole number, or above 1 without `DATABASE_URL` is a configuration error."""
    number = _whole_number_env("CELERY_WORKER_CONCURRENCY", 1 if get_database_url() is None else 2, 1)
    check_worker_concurrency(number)
    return number


# --- API authentication (ADR 0009). Read from the environment on every call, like `get_db_path`. ---
AUTH_MODES = ("jwt", "headers")
DEFAULT_AUTH_LEEWAY_SECONDS = 30
MAX_AUTH_LEEWAY_SECONDS = 300


def _optional_setting(name: str) -> Optional[str]:
    """Unset is `None`; set but blank is a configuration error, never a silent fallback."""
    value = os.getenv(name)
    if value is not None and not value.strip():
        raise ValueError(f"{name} is set but blank: unset it or give it a value.")
    return value


def get_auth_mode() -> str:
    """`AUTH_MODE`: `jwt` (default, also when unset: bearer tokens are verified) or `headers` (explicit opt-in for tests
    and a single-machine SQLite install: the identity headers are trusted)."""
    value = os.getenv("AUTH_MODE")
    if value is None:
        return "jwt"
    if value not in AUTH_MODES:
        raise ValueError(f"AUTH_MODE must be one of {', '.join(AUTH_MODES)} (got {value!r}).")
    return value


@dataclass(frozen=True)
class JwtSettings:
    """What `AUTH_MODE=jwt` needs. Exactly one of `jwks_url` / `public_key_file`, and exactly one of `tenant_claim` /
    `static_tenant_id`."""

    issuer: str
    audience: str
    jwks_url: Optional[str]
    public_key_file: Optional[Path]
    algorithms: Tuple[str, ...]
    tenant_claim: Optional[str]
    static_tenant_id: Optional[str]
    user_claim: str
    role_claim: str
    leeway_seconds: int


def _required_auth_setting(name: str) -> str:
    value = _optional_setting(name)
    if value is None:
        raise ValueError(f"{name} is required when AUTH_MODE=jwt (the default). For a local single-machine SQLite "
                         "install, AUTH_MODE=headers is the explicit opt-out.")
    return value


def get_ui_id_token_audience() -> Optional[str]:
    """`AUTH_UI_ID_TOKEN_AUDIENCE` (the UI's OIDC client id): set it only for a provider whose access tokens are opaque.
    The web UI then verifies the ID token against this audience instead (ADR 0013). The API never does."""
    return _optional_setting("AUTH_UI_ID_TOKEN_AUDIENCE")


def get_jwt_settings() -> JwtSettings:
    """`AUTH_ISSUER`, `AUTH_AUDIENCE`, one of `AUTH_JWKS_URL` / `AUTH_PUBLIC_KEY_FILE`, `AUTH_ALGORITHMS` (`RS256`),
    `AUTH_TENANT_CLAIM` (`tenant_id`) or `AUTH_STATIC_TENANT_ID`, `AUTH_USER_CLAIM` (`sub`), `AUTH_ROLE_CLAIM`
    (`role`), `AUTH_LEEWAY_SECONDS` (30). A missing, blank or contradictory value is a configuration error."""
    issuer = _required_auth_setting("AUTH_ISSUER")
    audience = _required_auth_setting("AUTH_AUDIENCE")
    jwks_url = _optional_setting("AUTH_JWKS_URL")
    key_file = _optional_setting("AUTH_PUBLIC_KEY_FILE")
    if (jwks_url is None) == (key_file is None):
        raise ValueError("Set exactly one of AUTH_JWKS_URL and AUTH_PUBLIC_KEY_FILE.")
    listed = _optional_setting("AUTH_ALGORITHMS")
    algorithms = tuple(part.strip() for part in (listed if listed is not None else "RS256").split(","))
    if not all(algorithms):
        raise ValueError("AUTH_ALGORITHMS is a comma-separated list without empty entries.")
    tenant_claim = _optional_setting("AUTH_TENANT_CLAIM")
    static_tenant = _optional_setting("AUTH_STATIC_TENANT_ID")
    if tenant_claim is not None and static_tenant is not None:
        raise ValueError("Set only one of AUTH_TENANT_CLAIM and AUTH_STATIC_TENANT_ID.")
    if tenant_claim is None and static_tenant is None:
        tenant_claim = "tenant_id"
    user_claim = _optional_setting("AUTH_USER_CLAIM")
    role_claim = _optional_setting("AUTH_ROLE_CLAIM")
    raw_leeway = os.getenv("AUTH_LEEWAY_SECONDS")
    leeway = DEFAULT_AUTH_LEEWAY_SECONDS
    if raw_leeway is not None:
        try:
            leeway = int(raw_leeway)
        except ValueError:
            leeway = -1
        if not 0 <= leeway <= MAX_AUTH_LEEWAY_SECONDS:
            raise ValueError(f"AUTH_LEEWAY_SECONDS must be a whole number from 0 to {MAX_AUTH_LEEWAY_SECONDS}.")
    return JwtSettings(
        issuer=issuer, audience=audience, jwks_url=jwks_url,
        public_key_file=None if key_file is None else Path(key_file), algorithms=algorithms,
        tenant_claim=tenant_claim, static_tenant_id=static_tenant,
        user_claim=user_claim if user_claim is not None else "sub",
        role_claim=role_claim if role_claim is not None else "role", leeway_seconds=leeway)

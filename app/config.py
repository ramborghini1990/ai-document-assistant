"""
Centralized Configuration Module.
Loads environment variables and exposes unified settings with production defaults.
"""
import hmac
import json
import os
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Dict, Optional, Tuple
from urllib.parse import urlsplit
from dotenv import load_dotenv

from app.domain.quota import Limit, QuotaKind, QuotaLimits, parse_kinds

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


def get_backup_database_url() -> Optional[str]:
    """`BACKUP_DATABASE_URL` (ADR 0019): the administrator's connection for `pg_dump` / `pg_restore`, never the application's
    `DATABASE_URL`. Unset is `None`; anything but a `postgresql://` URL, blank included, is a configuration error. The value
    is never put in an error message, because it can carry a password."""
    value = os.getenv("BACKUP_DATABASE_URL")
    if value is None:
        return None
    if not value.startswith(POSTGRES_SCHEMES):
        raise ValueError("BACKUP_DATABASE_URL must start with postgresql:// or postgres:// (it names the administrator).")
    return value


# --- Encrypted, scheduled, retention-managed backups (ADR 0022). Read on every call; no value is ever put in a message. ---
MIN_BACKUP_KEY_BYTES = 32       # `app.storage.backup_crypto` imports it: one minimum for the setting and for the container
MAX_RETENTION_DAYS = 36500
MAX_RETENTION_COUNT = 10000
_REMOTE_NAME = re.compile(r"[A-Za-z0-9_][A-Za-z0-9_.-]+")        # two characters or more: `D:` is a drive, not a remote


def get_backup_encryption_key() -> Optional[bytes]:
    """`BACKUP_ENCRYPTION_KEY` (the key itself) or `BACKUP_ENCRYPTION_KEY_FILE` (a path to a file that holds it): the secret of
    the encrypted archives. Unset is `None` (a backup is then written in clear text, with a warning). Both set, a blank or
    unreadable file, a value shorter than `MIN_BACKUP_KEY_BYTES` of UTF-8 (surrounding whitespace is dropped, from the file and from the variable), or a key equal to `ERASURE_KEY` is a configuration
    error. Keep it outside `.env`, the database, the archives and git, and store a copy offline: without it no backup can be
    read."""
    value = os.getenv("BACKUP_ENCRYPTION_KEY")
    path = os.getenv("BACKUP_ENCRYPTION_KEY_FILE")
    if value is None and path is None:
        return None
    if value is not None and path is not None:
        raise ValueError("Set BACKUP_ENCRYPTION_KEY or BACKUP_ENCRYPTION_KEY_FILE, not both.")
    if value is not None:
        name, text = "BACKUP_ENCRYPTION_KEY", value.strip()           # as for the file: the same secret gives the same key
    else:
        name = "BACKUP_ENCRYPTION_KEY_FILE"
        if path is None or not path.strip():
            raise ValueError("BACKUP_ENCRYPTION_KEY_FILE is blank: name the file that holds the key.")
        try:
            text = Path(path.strip()).read_text(encoding="utf-8").strip()
        except (OSError, UnicodeError):
            raise ValueError("BACKUP_ENCRYPTION_KEY_FILE does not name a readable UTF-8 file.") from None
    key = text.encode("utf-8")
    if not text.strip() or len(key) < MIN_BACKUP_KEY_BYTES:
        raise ValueError(f"{name} must hold at least {MIN_BACKUP_KEY_BYTES} bytes (a long random string).")
    erasure = os.getenv("ERASURE_KEY")
    if erasure is not None and hmac.compare_digest(erasure.encode("utf-8"), key):
        raise ValueError("The backup encryption key must differ from ERASURE_KEY: one secret must not open the other.")
    return key


def _positive_int(name: str, maximum: int) -> Optional[int]:
    value = os.getenv(name)
    if value is None:
        return None
    text = value.strip()
    if not re.fullmatch(r"[0-9]+", text) or not 1 <= int(text) <= maximum:
        raise ValueError(f"{name} must be a whole number from 1 to {maximum} (unset it to keep no limit).")
    return int(text)


def get_backup_retention() -> Tuple[Optional[int], Optional[int]]:
    """`(BACKUP_RETENTION_DAYS, BACKUP_RETENTION_COUNT)`: keep the archives younger than N days, and the newest N valid ones.
    Unset is `None` (no rule: nothing is pruned). A blank, zero, negative or non-numeric value is an error, never "unlimited"."""
    return _positive_int("BACKUP_RETENTION_DAYS", MAX_RETENTION_DAYS), _positive_int("BACKUP_RETENTION_COUNT", MAX_RETENTION_COUNT)


def get_backup_offsite_remote() -> Optional[str]:
    """`BACKUP_OFFSITE_REMOTE` as `<remote>:<path>`: a remote that rclone already knows (its credentials live in rclone's own
    configuration, never here). Unset is `None` (no off-host copy). A blank value, a drive letter, a connection string
    (`:s3,key=...:`, `remote,option=...:`), a URL, an `@`, a control character or `..` in the path is refused, so that a
    credential cannot ride in this setting."""
    value = os.getenv("BACKUP_OFFSITE_REMOTE")
    if value is None:
        return None
    text = value.strip()
    remote, separator, path = text.partition(":")
    parts = re.split(r"[/\\]", path)
    unsafe = (not separator or not _REMOTE_NAME.fullmatch(remote) or len(path) > 1024 or "@" in path or "://" in path
              or path.startswith("//") or ".." in parts or any(ord(c) < 32 or ord(c) == 127 for c in path))
    if unsafe:
        raise ValueError("BACKUP_OFFSITE_REMOTE must be <remote>:<path>, the name of a remote already configured in rclone "
                         "(no credentials, no URL, no connection string).")
    return text


# --- Personal data erasure (ADR 0020). Read on every call. ---
MIN_ERASURE_KEY_BYTES = 32      # equals `app.domain.privacy.MIN_KEY_BYTES` (a test pins it): config imports nothing


def get_erasure_key() -> Optional[bytes]:
    """`ERASURE_KEY` (ADR 0020): the secret of the keyed pseudonyms that replace an erased person. Unset is `None`, which
    the services answer with `ErasureNotConfigured`; there is no default and nothing is generated. A blank value, or one
    shorter than `MIN_ERASURE_KEY_BYTES` of UTF-8, is a configuration error. The value is never put in an error message. Keep
    it outside the database, the backups and git: with the key, the alias of a known address can be recomputed."""
    value = os.getenv("ERASURE_KEY")
    if value is None:
        return None
    key = value.encode("utf-8")
    if not value.strip() or len(key) < MIN_ERASURE_KEY_BYTES:
        raise ValueError(f"ERASURE_KEY must hold at least {MIN_ERASURE_KEY_BYTES} bytes (a long random string).")
    return key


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


# --- Large-document RAG scaling (ADR 0015). Read from the environment on every call. ---
@dataclass(frozen=True)
class EmbedBatchSettings:
    """How ingestion sends chunks to the embedding model: size-bounded sub-batches, and how long it waits when the
    service says it is busy."""

    max_items: int                      # texts per request
    max_chars: int                      # characters per request (a longer single text is sent alone, never cut)
    rate_limit_attempts: int            # tries of one sub-batch while the service is rate limited
    rate_limit_max_wait_seconds: int    # total wait of one ingestion (the service also keeps it below the job's stale window)


def get_embed_batch_settings() -> EmbedBatchSettings:
    """`EMBED_BATCH_MAX_ITEMS` (90), `EMBED_BATCH_MAX_CHARS` (100000: 90 chunks of the default size still travel
    together), `EMBED_RATE_LIMIT_ATTEMPTS` (5) and `EMBED_RATE_LIMIT_MAX_WAIT_SECONDS` (300). A blank, zero or
    non-numeric value is a configuration error."""
    return EmbedBatchSettings(
        max_items=_whole_number_env("EMBED_BATCH_MAX_ITEMS", 90, 1),
        max_chars=_whole_number_env("EMBED_BATCH_MAX_CHARS", 100_000, 1),
        rate_limit_attempts=_whole_number_env("EMBED_RATE_LIMIT_ATTEMPTS", 5, 1),
        rate_limit_max_wait_seconds=_whole_number_env("EMBED_RATE_LIMIT_MAX_WAIT_SECONDS", 300, 1))


RAG_CONTEXT_NOTE_ALLOWANCE = 1500       # characters kept free, in the sources' share, for the list of the sources left out
RAG_CONTEXT_HEADER_ALLOWANCE = 300      # ... and for the "[Source n | Pages: ... | Doc: ...]" line in front of a source
RAG_STRUCTURED_MIN_CHARS = 400          # the least the extracted data may be given: its header, one record and a note


@dataclass(frozen=True)
class RagContextSettings:
    """The prompt budget of a chat question over a large workspace. Sizes are in characters, not tokens: no tokenizer is
    a dependency, and the budget is an upper bound the operator tunes to the model window. It covers the document
    context only (extracted data + sources); the fixed instructions and the schema guidelines come on top."""

    max_chars: int                      # document context of the prompt (structured data + sources)
    structured_share_percent: int       # most of `max_chars` the extracted data may take; the rest goes to the sources
    large_doc_chunks: int               # a workspace with more indexed chunks than this uses the large-document path
    large_top_k: int                    # sources retrieved on that path

    @property
    def structured_max_chars(self) -> int:
        return self.max_chars * self.structured_share_percent // 100


def get_rag_context_settings() -> RagContextSettings:
    """`RAG_CONTEXT_MAX_CHARS` (24000), `RAG_STRUCTURED_SHARE_PERCENT` (40, from 10 to 90), `RAG_LARGE_DOC_CHUNKS` (300)
    and `RAG_LARGE_TOP_K` (12). Both shares must be usable: the extracted data gets at least
    `RAG_STRUCTURED_MIN_CHARS`, and what is left holds one chunk with its header and the note of the omitted sources, so a page of
    sources is never empty and the budget is never overrun."""
    max_chars = _whole_number_env("RAG_CONTEXT_MAX_CHARS", 24_000, 1)
    share = _whole_number_env("RAG_STRUCTURED_SHARE_PERCENT", 40, 10)
    if share > 90:
        raise ValueError(f"RAG_STRUCTURED_SHARE_PERCENT must be between 10 and 90 (got {share}).")
    settings = RagContextSettings(
        max_chars=max_chars, structured_share_percent=share,
        large_doc_chunks=_whole_number_env("RAG_LARGE_DOC_CHUNKS", 300, 1),
        large_top_k=_whole_number_env("RAG_LARGE_TOP_K", 12, 1))
    sources = max_chars - settings.structured_max_chars
    needed = RAG_CHUNK_SIZE + RAG_CONTEXT_HEADER_ALLOWANCE + RAG_CONTEXT_NOTE_ALLOWANCE
    if settings.structured_max_chars < RAG_STRUCTURED_MIN_CHARS or sources < needed:
        raise ValueError(
            f"RAG_CONTEXT_MAX_CHARS ({max_chars}) is too small for RAG_STRUCTURED_SHARE_PERCENT ({share}): the extracted "
            f"data needs at least {RAG_STRUCTURED_MIN_CHARS} characters and the sources at least {needed}.")
    return settings


RETRIEVAL_MODES = ("hybrid", "dense")
RAG_HYBRID_POOL_MAX = 1000      # a storage search returns at most this many rows (`prepare.MAX_LIST_LIMIT`; a test pins both)


@dataclass(frozen=True)
class RagRetrievalSettings:
    """How a chat question finds its chunks (ADR 0017)."""

    mode: str           # "hybrid": dense + lexical fused (RRF); "dense": the vector search alone, as before
    rrf_k: int          # damping constant of Reciprocal Rank Fusion
    pool: int           # candidates each list contributes, at least (and never fewer than twice the chunks returned)

    @property
    def hybrid(self) -> bool:
        return self.mode == "hybrid"


def get_rag_retrieval_settings() -> RagRetrievalSettings:
    """`RAG_RETRIEVAL_MODE` (`hybrid`, the default, or `dense`), `RAG_RRF_K` (60) and `RAG_HYBRID_POOL` (20, at most 1000). Read on every
    call. A blank or unknown mode, and a number that is not a whole number of at least 1, are configuration errors: the
    mode never falls back to another one."""
    raw = os.getenv("RAG_RETRIEVAL_MODE")
    mode = "hybrid" if raw is None else raw.strip().lower()
    if mode not in RETRIEVAL_MODES:
        raise ValueError(f"RAG_RETRIEVAL_MODE must be one of {', '.join(RETRIEVAL_MODES)} (got {raw!r}).")
    pool = _whole_number_env("RAG_HYBRID_POOL", 20, 1)
    if pool > RAG_HYBRID_POOL_MAX:
        raise ValueError(f"RAG_HYBRID_POOL must be between 1 and {RAG_HYBRID_POOL_MAX} (got {pool}).")
    return RagRetrievalSettings(mode=mode, rrf_k=_whole_number_env("RAG_RRF_K", 60, 1), pool=pool)


# --- Per-tenant model quota (ADR 0021). Read from the environment on every call. ---
def get_model_quota_limits() -> QuotaLimits:
    """Monthly model quota per tenant: `MODEL_QUOTA_EXTRACTION_MONTHLY`, `MODEL_QUOTA_EMBEDDING_MONTHLY` and
    `MODEL_QUOTA_ANSWER_MONTHLY` (a whole number of at least 0, `0` meaning none allowed; unset means unlimited), and
    `MODEL_QUOTA_TENANT_OVERRIDES`, a JSON object `{"<tenant id>": {"<kind>": <limit or null>}}` that replaces the
    default of that tenant and kind (`null` lifts it). A blank value, a bad number, malformed JSON or an unknown kind is a
    configuration error: a quota never silently becomes "unlimited"."""
    defaults: Dict[QuotaKind, Limit] = {}
    for kind in QuotaKind:
        name = f"MODEL_QUOTA_{kind.name}_MONTHLY"
        raw = os.getenv(name)
        if raw is not None:
            defaults[kind] = _whole_number_env(name, 0, 0)
    raw_overrides = os.getenv("MODEL_QUOTA_TENANT_OVERRIDES")
    overrides: Dict[str, Dict[QuotaKind, Limit]] = {}
    if raw_overrides is not None:
        try:
            parsed = json.loads(raw_overrides)
        except ValueError:
            raise ValueError("MODEL_QUOTA_TENANT_OVERRIDES must be a JSON object.") from None
        if not isinstance(parsed, dict):
            raise ValueError("MODEL_QUOTA_TENANT_OVERRIDES must be a JSON object.")
        for tenant, per_kind in parsed.items():
            if not tenant.strip() or not isinstance(per_kind, dict):
                raise ValueError("MODEL_QUOTA_TENANT_OVERRIDES must map a tenant id to an object of limits.")
            overrides[tenant] = parse_kinds(per_kind, f"MODEL_QUOTA_TENANT_OVERRIDES[{tenant!r}]")
    return QuotaLimits(defaults=defaults, overrides=overrides)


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

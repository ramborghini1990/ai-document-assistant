"""Scoped PostgreSQL connection for the repositories (ADR 0004) and its optional pool (ADR 0006).

One unit of work per `connection()`: committed on success, rolled back on any error. Without a pool the connection is
opened and closed around it. A long-running process may call `open_pool()` once: `connection()` then borrows from the
pool and returns to it, and a pool that cannot serve raises (it never falls back to a direct connection).
`raw_connection()` is always direct. The URL is read on every call through `app.config.get_database_url()`. This is the
only module that imports the driver and the pool library, and it does so inside functions, so a SQLite install never
loads them.

Row-level security (ADR 0010): repositories work inside `tenant_session()`, which first tells the server the tenant of
the transaction. The settings are transaction-local, so a pooled connection carries none to its next borrower.
"""
from __future__ import annotations

import atexit
import logging
import os
import threading
from contextlib import contextmanager
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, Callable, ContextManager, Dict, Iterator, List, Optional, Protocol, Sequence
from urllib.parse import parse_qsl, unquote, urlsplit

from app.config import get_database_url, get_db_pool_sizes, get_db_pool_timeout_seconds
from app.storage.errors import StorageError
from app.storage.validation import require_text

if TYPE_CHECKING:
    import psycopg
    from psycopg_pool import ConnectionPool

logger = logging.getLogger(__name__)

CONNECT_TIMEOUT_SECONDS = 10
POOL_NAME = "app"
POOL_LOGGER_NAME = "psycopg.pool"

#: The settings the row-level security policies read (`pg_schema.py`).
TENANT_SETTING = "app.tenant_id"
COUNT_SETTING = "app.count_all_tenants"


class PgCursor(Protocol):
    @property
    def rowcount(self) -> int: ...

    def fetchone(self) -> Optional[Dict[str, Any]]: ...

    def fetchall(self) -> List[Dict[str, Any]]: ...


class PgSession(Protocol):
    """What a repository needs from one open transaction. Rows are dicts keyed by column name."""

    def execute(self, query: str, params: Sequence[Any] = ()) -> PgCursor: ...

    def executemany(self, query: str, rows: Sequence[Sequence[Any]]) -> None: ...


Connect = Callable[[], ContextManager[PgSession]]


class _Session:
    def __init__(self, conn: psycopg.Connection[Dict[str, Any]]) -> None:
        self._conn = conn

    def execute(self, query: str, params: Sequence[Any] = ()) -> PgCursor:
        return self._conn.execute(query, tuple(params) if params else None)

    def executemany(self, query: str, rows: Sequence[Sequence[Any]]) -> None:
        with self._conn.cursor() as cursor:
            cursor.executemany(query, rows)


def redact(message: str, url: str) -> str:
    """`message` without the connection URL or its password."""
    try:
        parts = urlsplit(url)
        secrets = [url] + [v for k, v in parse_qsl(parts.query) if k == "password"]
        if parts.password:
            secrets += [parts.password, unquote(parts.password)]
    except ValueError:
        return "(details withheld)"
    for secret in sorted(filter(None, set(secrets)), key=len, reverse=True):
        message = message.replace(secret, "***")
    return message


def _require_url() -> str:
    url = get_database_url()
    if url is None:
        raise StorageError("DATABASE_URL is not set: the PostgreSQL backend cannot connect")
    return url


def _set_isolation(conn: psycopg.Connection[Dict[str, Any]]) -> None:
    import psycopg

    # the compare-and-set updates rely on READ COMMITTED: never inherit a stricter server default
    conn.isolation_level = psycopg.IsolationLevel.READ_COMMITTED


def _roll_back(conn: psycopg.Connection[Dict[str, Any]]) -> bool:
    try:
        conn.rollback()
    except Exception:  # noqa: BLE001 - a lost connection must not replace the error that is being raised
        logger.warning("postgres_rollback_failed", exc_info=True)
        return False
    return True


@contextmanager
def raw_connection() -> Iterator[psycopg.Connection[Dict[str, Any]]]:
    """A direct connection of its own, never a pooled one."""
    url = _require_url()
    import psycopg
    from psycopg.rows import dict_row

    try:
        conn = psycopg.connect(url, row_factory=dict_row, connect_timeout=CONNECT_TIMEOUT_SECONDS)
    except psycopg.Error as exc:
        raise StorageError(f"cannot connect to PostgreSQL: {redact(str(exc), url)}") from None
    try:
        _set_isolation(conn)
        yield conn
        conn.commit()
    except BaseException:
        _roll_back(conn)
        raise
    finally:
        conn.close()


# ----------------------------------------------------------------------------- the pool (ADR 0006)
class _RedactingFilter(logging.Filter):
    """The pool library logs connection failures itself: keep the URL and its password out of those messages."""

    def __init__(self, url: str) -> None:
        super().__init__()
        self._url = url

    def filter(self, record: logging.LogRecord) -> bool:
        message = record.getMessage()
        clean = redact(message, self._url)
        if clean != message:
            record.msg, record.args = clean, ()
        return True


@dataclass(frozen=True)
class _PoolState:
    pool: ConnectionPool[psycopg.Connection[Dict[str, Any]]]
    url: str
    pid: int
    log_filter: logging.Filter


_state: Optional[_PoolState] = None
_state_lock = threading.Lock()
_close_registered = False


def open_pool() -> bool:
    """Open the process-wide pool for `DATABASE_URL` and wait until it can serve. `False` in SQLite mode (nothing is
    loaded). Idempotent. A bad pool setting raises `ValueError`; an unreachable server raises `StorageError`. Call it in
    the process that will use it (after any fork). `close_pool()` also runs at interpreter exit."""
    global _state, _close_registered
    url = get_database_url()
    if url is None:
        return False
    with _state_lock:
        current = _state
        if current is not None and current.pid == os.getpid():
            if current.url != url:
                raise StorageError("DATABASE_URL changed while the connection pool is open: close the pool first")
            return True
        min_size, max_size = get_db_pool_sizes()
        timeout = get_db_pool_timeout_seconds()
        import psycopg
        from psycopg.rows import dict_row
        from psycopg_pool import ConnectionPool

        log_filter = _RedactingFilter(url)
        logging.getLogger(POOL_LOGGER_NAME).addFilter(log_filter)
        pool: Optional[ConnectionPool[psycopg.Connection[Dict[str, Any]]]] = None
        try:
            pool = ConnectionPool(
                url, kwargs={"row_factory": dict_row, "connect_timeout": CONNECT_TIMEOUT_SECONDS},
                min_size=min_size, max_size=max_size, timeout=timeout, configure=_set_isolation,
                check=ConnectionPool.check_connection, name=POOL_NAME, open=False)
            pool.open(wait=True, timeout=timeout)
        except BaseException as exc:
            if pool is not None:
                pool.close()
            logging.getLogger(POOL_LOGGER_NAME).removeFilter(log_filter)
            if isinstance(exc, psycopg.Error):
                raise StorageError(f"cannot connect to PostgreSQL: {redact(str(exc), url)}") from None
            raise
        _state = _PoolState(pool, url, os.getpid(), log_filter)
        if not _close_registered:
            atexit.register(close_pool)
            _close_registered = True
    logger.info("postgres_pool_open min_size=%d max_size=%d", min_size, max_size)
    return True


def close_pool() -> None:
    """Close the pool, if any, and go back to direct connections. Idempotent. A pool inherited from a parent process is
    only forgotten: closing it would end the parent's sessions."""
    global _state
    with _state_lock:
        current, _state = _state, None
    if current is None:
        return
    if current.pid == os.getpid():
        current.pool.close()
        logger.info("postgres_pool_closed")
    logging.getLogger(POOL_LOGGER_NAME).removeFilter(current.log_filter)


@contextmanager
def _pooled_connection(state: _PoolState) -> Iterator[psycopg.Connection[Dict[str, Any]]]:
    if state.pid != os.getpid():
        raise StorageError("the connection pool belongs to another process: call open_pool() in this one")
    if _require_url() != state.url:
        raise StorageError("DATABASE_URL changed while the connection pool is open: close the pool first")
    import psycopg

    try:
        conn = state.pool.getconn()
    except psycopg.Error as exc:                      # includes the pool's timeout and "pool is closed"
        raise StorageError(f"no PostgreSQL connection from the pool: {redact(str(exc), state.url)}") from None
    healthy = True
    try:
        yield conn
        conn.commit()
    except BaseException:
        healthy = _roll_back(conn)
        raise
    finally:
        if not healthy:
            try:
                conn.close()                          # the pool discards a closed connection and makes a new one
            except Exception:  # noqa: BLE001 - as above: keep the original error
                logger.warning("postgres_close_failed", exc_info=True)
        state.pool.putconn(conn)


@contextmanager
def connection() -> Iterator[PgSession]:
    state = _state
    scope = raw_connection() if state is None else _pooled_connection(state)
    with scope as conn:
        yield _Session(conn)


# ----------------------------------------------------------------------------- row-level security (ADR 0010)
def _set_local(db: PgSession, name: str, value: str) -> None:
    # `SET LOCAL` takes no bound parameter; `set_config(..., true)` is the same setting, until the transaction ends
    db.execute("SELECT set_config(%s, %s, true)", (name, value))


def bind_tenant(db: PgSession, tenant: str) -> None:
    """From here to the end of the transaction, or to the next call, the rows are those of `tenant`: the policies hide
    and protect all others. The tenant is already resolved by the caller; a blank one raises."""
    require_text("bind_tenant", "tenant", tenant)
    _set_local(db, TENANT_SETTING, tenant)


@contextmanager
def tenant_session(connect: Connect, tenant: str) -> Iterator[PgSession]:
    """One unit of work of `connect()` bound to `tenant` (`bind_tenant`). A blank tenant raises before anything is
    opened."""
    require_text("tenant_session", "tenant", tenant)
    with connect() as db:
        bind_tenant(db, tenant)
        yield db


def allow_cross_tenant_count(db: PgSession) -> None:
    """For the rest of this transaction the active deadlines of every tenant can be read, never written. Only for
    `count_active_other_tenants`, which returns a number, and for the scheduler's tenant list (`pg_tenants.py`, ADR
    0012), which returns tenant ids."""
    _set_local(db, COUNT_SETTING, "on")

"""Scoped PostgreSQL connection for the repositories (ADR 0004).

One connection per unit of work: committed on success, rolled back on any error, always closed. The URL is read on
every call through `app.config.get_database_url()`. This is the only module that imports the driver, and it does so
inside the function, so a SQLite install never loads it.
"""
from __future__ import annotations

import logging
from contextlib import contextmanager
from typing import TYPE_CHECKING, Any, Callable, ContextManager, Dict, Iterator, List, Optional, Protocol, Sequence
from urllib.parse import parse_qsl, unquote, urlsplit

from app.config import get_database_url
from app.storage.errors import StorageError

if TYPE_CHECKING:
    import psycopg

logger = logging.getLogger(__name__)

CONNECT_TIMEOUT_SECONDS = 10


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


@contextmanager
def raw_connection() -> Iterator[psycopg.Connection[Dict[str, Any]]]:
    url = get_database_url()
    if url is None:
        raise StorageError("DATABASE_URL is not set: the PostgreSQL backend cannot connect")
    import psycopg
    from psycopg.rows import dict_row

    try:
        conn = psycopg.connect(url, row_factory=dict_row, connect_timeout=CONNECT_TIMEOUT_SECONDS)
    except psycopg.Error as exc:
        raise StorageError(f"cannot connect to PostgreSQL: {redact(str(exc), url)}") from None
    try:
        # the compare-and-set updates rely on READ COMMITTED: never inherit a stricter server default
        conn.isolation_level = psycopg.IsolationLevel.READ_COMMITTED
        yield conn
        conn.commit()
    except BaseException:
        try:
            conn.rollback()
        except Exception:  # noqa: BLE001 - a lost connection must not replace the error that is being raised
            logger.warning("postgres_rollback_failed", exc_info=True)
        raise
    finally:
        conn.close()


@contextmanager
def connection() -> Iterator[PgSession]:
    with raw_connection() as conn:
        yield _Session(conn)

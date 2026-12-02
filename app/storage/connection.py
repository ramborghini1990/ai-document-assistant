"""Scoped SQLite connection for the repositories.

One connection per unit of work: committed on success, rolled back on any error, always closed. The path
is resolved on every call through `app.config.get_db_path()` so tests can point it at a temporary file.
Foreign keys are enforced on these connections (SQLite leaves them off by default).
"""
from __future__ import annotations

import sqlite3
from contextlib import contextmanager
from typing import Iterator

from app.config import get_db_path


@contextmanager
def connection() -> Iterator[sqlite3.Connection]:
    conn = sqlite3.connect(get_db_path(), timeout=30)
    conn.row_factory = sqlite3.Row
    try:
        conn.execute("PRAGMA foreign_keys = ON")
        yield conn
        conn.commit()
    except BaseException:
        conn.rollback()
        raise
    finally:
        conn.close()

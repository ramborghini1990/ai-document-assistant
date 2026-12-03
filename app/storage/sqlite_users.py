"""SQLite `UserDirectory` on the legacy `users` table (created by `init_db()`; it has no tenant column yet)."""
from __future__ import annotations

import uuid
from typing import Optional

from app.storage.connection import connection
from app.storage.tenancy import resolve_tenant
from app.storage.validation import require_text


class SqliteUserDirectory:
    def create(self, *, tenant_id: Optional[str] = None) -> str:
        resolve_tenant(tenant_id)                      # validated only: the table cannot store it
        user_id = str(uuid.uuid4())
        with connection() as conn:
            conn.execute("INSERT INTO users (id) VALUES (?)", (user_id,))
        return user_id

    def ensure(self, user_id: str, *, tenant_id: Optional[str] = None) -> None:
        resolve_tenant(tenant_id)
        require_text("ensure", "user_id", user_id)
        with connection() as conn:
            conn.execute("INSERT OR IGNORE INTO users (id) VALUES (?)", (user_id,))

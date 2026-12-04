"""SQLite `ConversationRepository` (ADR 0007). The legacy `users` table has no tenant column: a conversation's own
`tenant_id` is what isolates it."""
from __future__ import annotations

import uuid
from typing import List, Optional, Sequence, Tuple

from app.storage import prepare, rows
from app.storage.clock import Clock, format_timestamp, system_clock
from app.storage.connection import connection
from app.storage.errors import NotFound
from app.storage.protocols import StoredConversation, StoredMessage
from app.storage.tenancy import resolve_tenant
from app.storage.validation import require_text


class SqliteConversationRepository:
    def __init__(self, clock: Clock = system_clock) -> None:
        self._clock = clock

    def create(self, user_id: str, *, tenant_id: Optional[str] = None) -> StoredConversation:
        tenant = resolve_tenant(tenant_id)
        require_text("create", "user_id", user_id)
        created = StoredConversation(str(uuid.uuid4()), tenant, user_id, format_timestamp(self._clock()))
        with connection() as conn:
            if conn.execute("SELECT 1 FROM users WHERE id = ?", (user_id,)).fetchone() is None:
                raise NotFound(f"user {user_id!r} does not exist")
            conn.execute("INSERT INTO conversations (id, tenant_id, user_id, created_at) VALUES (?, ?, ?, ?)",
                         (created.conversation_id, tenant, user_id, created.created_at))
        return created

    def get(self, conversation_id: str, *, tenant_id: Optional[str] = None) -> Optional[StoredConversation]:
        tenant = resolve_tenant(tenant_id)
        require_text("get", "conversation_id", conversation_id)
        with connection() as conn:
            row = conn.execute(f"SELECT {rows.CONVERSATION_COLUMNS} FROM conversations WHERE id = ? AND tenant_id = ?",
                               (conversation_id, tenant)).fetchone()
        return None if row is None else rows.to_conversation(row)

    def add_messages(self, conversation_id: str, messages: Sequence[Tuple[str, str]], *,
                     tenant_id: Optional[str] = None) -> List[StoredMessage]:
        tenant = resolve_tenant(tenant_id)
        require_text("add_messages", "conversation_id", conversation_id)
        pairs = prepare.messages(messages)
        stamp = format_timestamp(self._clock())
        stored = [StoredMessage(str(uuid.uuid4()), tenant, conversation_id, role, content, stamp)
                  for role, content in pairs]
        with connection() as conn:
            if conn.execute("SELECT 1 FROM conversations WHERE id = ? AND tenant_id = ?",
                            (conversation_id, tenant)).fetchone() is None:
                raise NotFound(f"conversation {conversation_id!r} not found")
            conn.executemany(
                "INSERT INTO messages (id, tenant_id, conversation_id, role, content, created_at) "
                "VALUES (?, ?, ?, ?, ?, ?)",
                [(m.message_id, tenant, conversation_id, m.role, m.content, stamp) for m in stored])
        return stored

    def list_messages(self, conversation_id: str, *, tenant_id: Optional[str] = None) -> List[StoredMessage]:
        tenant = resolve_tenant(tenant_id)
        require_text("list_messages", "conversation_id", conversation_id)
        with connection() as conn:
            found = conn.execute(
                f"SELECT {rows.MESSAGE_COLUMNS} FROM messages WHERE conversation_id = ? AND tenant_id = ? "
                "ORDER BY rowid ASC", (conversation_id, tenant)).fetchall()
        return [rows.to_message(r, str(r["content"])) for r in found]

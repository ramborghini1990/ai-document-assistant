"""PostgreSQL `ConversationRepository`: same contract as `sqlite_conversations.py`. Message content is `BYTEA`
(UTF-8), like page text: an answer can quote a NUL character that `TEXT` cannot hold."""
from __future__ import annotations

import uuid
from typing import List, Optional, Sequence, Tuple

from app.storage import prepare, rows
from app.storage.clock import Clock, format_timestamp, system_clock
from app.storage.errors import NotFound
from app.storage.pg_connection import Connect, connection, tenant_session
from app.storage.protocols import StoredConversation, StoredMessage
from app.storage.tenancy import resolve_tenant
from app.storage.validation import require_text


class PostgresConversationRepository:
    def __init__(self, clock: Clock = system_clock, connect: Connect = connection) -> None:
        self._clock = clock
        self._connect = connect

    def create(self, user_id: str, *, tenant_id: Optional[str] = None) -> StoredConversation:
        tenant = resolve_tenant(tenant_id)
        require_text("create", "user_id", user_id)
        created = StoredConversation(str(uuid.uuid4()), tenant, user_id, format_timestamp(self._clock()))
        with tenant_session(self._connect, tenant) as db:
            # KEY SHARE: an erasure of this user (ADR 0020) holds the row, so this waits and then finds no user: `NotFound`,
            # not a foreign key error at the insert
            if db.execute("SELECT 1 AS found FROM users WHERE tenant_id = %s AND id = %s FOR KEY SHARE",
                          (tenant, user_id)).fetchone() is None:
                raise NotFound(f"user {user_id!r} does not exist")
            db.execute("INSERT INTO conversations (id, tenant_id, user_id, created_at) VALUES (%s, %s, %s, %s)",
                       (created.conversation_id, tenant, user_id, created.created_at))
        return created

    def get(self, conversation_id: str, *, tenant_id: Optional[str] = None) -> Optional[StoredConversation]:
        tenant = resolve_tenant(tenant_id)
        require_text("get", "conversation_id", conversation_id)
        with tenant_session(self._connect, tenant) as db:
            row = db.execute(f"SELECT {rows.CONVERSATION_COLUMNS} FROM conversations WHERE id = %s AND tenant_id = %s",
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
        encoded = [(m.message_id, tenant, conversation_id, m.role, m.content.encode("utf-8"), stamp) for m in stored]
        with tenant_session(self._connect, tenant) as db:
            if db.execute("SELECT 1 AS found FROM conversations WHERE id = %s AND tenant_id = %s",
                          (conversation_id, tenant)).fetchone() is None:
                raise NotFound(f"conversation {conversation_id!r} not found")
            db.executemany(
                "INSERT INTO messages (id, tenant_id, conversation_id, role, content_utf8, created_at) "
                "VALUES (%s, %s, %s, %s, %s, %s)", encoded)
        return stored

    def list_messages(self, conversation_id: str, *, tenant_id: Optional[str] = None) -> List[StoredMessage]:
        tenant = resolve_tenant(tenant_id)
        require_text("list_messages", "conversation_id", conversation_id)
        with tenant_session(self._connect, tenant) as db:
            found = db.execute(
                "SELECT id, tenant_id, conversation_id, role, content_utf8, created_at FROM messages "
                "WHERE conversation_id = %s AND tenant_id = %s ORDER BY seq ASC", (conversation_id, tenant)).fetchall()
        return [rows.to_message(r, bytes(r["content_utf8"]).decode("utf-8")) for r in found]

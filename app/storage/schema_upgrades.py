"""SQLite upgrades of tables that predate their tenant column (ADR 0007).

SQLite cannot change a primary key or a unique constraint in place. `rebuild_table` renames the old table to
`<name>_legacy` (retained, never read by a repository), creates the current one under the same name and copies the rows,
all in one `BEGIN IMMEDIATE` transaction. An unknown layout, an existing `<name>_legacy` table or a row that cannot be
copied as stored refuses the whole upgrade, so the start fails and nothing changes. Messages never quote a stored value.
"""
from __future__ import annotations

import logging
import sqlite3
from typing import Any, Callable, List, Tuple

logger = logging.getLogger(__name__)

PROFILE_TABLE = "company_profile"
_PROFILE_FIELDS: Tuple[str, ...] = ("company_name", "vat_number", "address", "rsga_name", "technical_director")
_PROFILE_LEGACY = frozenset({"id", *_PROFILE_FIELDS, "updated_at"})
_PROFILE_CURRENT = frozenset({"tenant_id", *_PROFILE_FIELDS, "updated_at"})
_PLACEHOLDER_COMPANY = "effe.emme"                  # demo data that old releases shipped; it was blanked at every start
RECIPIENTS_TABLE = "alert_recipients"
_RECIPIENTS_LEGACY = frozenset({"id", "channel", "address", "active"})

Copy = Callable[[sqlite3.Connection, str, str], Tuple[int, int]]      # (connection, retired table, tenant)


def table_columns(conn: sqlite3.Connection, table: str) -> set[str]:
    return {str(row["name"]) for row in conn.execute(f"PRAGMA table_info({table})")}


def _refused(table: str) -> str:
    return f"ensure_storage_tables: the legacy {table} table was not upgraded and its rows are unchanged"


def _needs_rebuild(conn: sqlite3.Connection, table: str, current: frozenset[str], legacy: frozenset[str]) -> bool:
    columns = table_columns(conn, table)
    if current <= columns:
        return False
    if columns != legacy:
        raise RuntimeError(f"{_refused(table)}: unknown layout with columns {', '.join(sorted(columns))}")
    return True


def read_rows(conn: sqlite3.Connection, table: str, query: str) -> List[sqlite3.Row]:
    try:
        return list(conn.execute(query).fetchall())
    except sqlite3.OperationalError:
        # the driver's message for undecodable text quotes the stored value
        raise RuntimeError(f"{_refused(table)}: the legacy rows cannot be read") from None


def require_text_or_null(table: str, key: Any, row: sqlite3.Row, names: Tuple[str, ...]) -> None:
    for name in names:
        if row[name] is not None and not isinstance(row[name], str):
            raise RuntimeError(f"{_refused(table)}: row {key!r}: column {name} is not text")


def rebuild_table(conn: sqlite3.Connection, table: str, *, tenant: str, current: frozenset[str],
                  legacy: frozenset[str], ddl: str, copy: Copy) -> None:
    """Must be called outside a transaction; it commits its own. The layout is checked again under the write lock, so
    two processes that start together cannot both upgrade."""
    if not _needs_rebuild(conn, table, current, legacy):
        return
    conn.execute("BEGIN IMMEDIATE")
    if _needs_rebuild(conn, table, current, legacy):
        retired = f"{table}_legacy"
        if table_columns(conn, retired):
            raise RuntimeError(f"{_refused(table)}: {retired} already exists and is never overwritten")
        conn.execute(f"ALTER TABLE {table} RENAME TO {retired}")
        conn.execute(ddl)
        copied, skipped = copy(conn, retired, tenant)
        logger.info("legacy_table_upgraded table=%s copied=%d skipped=%d", table, copied, skipped)
    conn.commit()


def _copy_profile(conn: sqlite3.Connection, retired: str, tenant: str) -> Tuple[int, int]:
    """The single installation profile belongs to the default tenant. An empty placeholder, and the old demo company, is
    not a profile anybody saved: it is not copied."""
    copied = skipped = 0
    query = f"SELECT id, {', '.join(_PROFILE_FIELDS)}, updated_at FROM {retired}"
    for row in read_rows(conn, PROFILE_TABLE, query):
        require_text_or_null(PROFILE_TABLE, row["id"], row, (*_PROFILE_FIELDS, "updated_at"))
        values = [row[name] for name in _PROFILE_FIELDS]
        if not any((v or "").strip() for v in values) or _PLACEHOLDER_COMPANY in (values[0] or "").lower():
            skipped += 1
            continue
        conn.execute(
            f"INSERT INTO {PROFILE_TABLE} (tenant_id, {', '.join(_PROFILE_FIELDS)}, updated_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?)", (tenant, *values, row["updated_at"]))
        copied += 1
    return copied, skipped


def upgrade_company_profile(conn: sqlite3.Connection, tenant: str, ddl: str) -> None:
    rebuild_table(conn, PROFILE_TABLE, tenant=tenant, current=_PROFILE_CURRENT, legacy=_PROFILE_LEGACY, ddl=ddl,
                  copy=_copy_profile)


def add_column(conn: sqlite3.Connection, table: str, column: str, decl: str) -> None:
    if column not in table_columns(conn, table):
        conn.execute(f"ALTER TABLE {table} ADD COLUMN {column} {decl}")


def scope_conversations(conn: sqlite3.Connection, tenant: str) -> None:
    """Conversations without a tenant predate it, when only the default tenant could chat. A message follows its
    conversation; one without a conversation is never assigned. An existing tenant is never overwritten."""
    add_column(conn, "conversations", "tenant_id", "TEXT")
    add_column(conn, "conversations", "document_id", "TEXT")
    add_column(conn, "messages", "tenant_id", "TEXT")
    conn.execute("CREATE INDEX IF NOT EXISTS ix_messages_conversation ON messages(conversation_id, tenant_id)")
    conn.execute("UPDATE conversations SET tenant_id = ? WHERE tenant_id IS NULL", (tenant,))
    conn.execute("UPDATE messages SET tenant_id = "
                 "(SELECT c.tenant_id FROM conversations c WHERE c.id = messages.conversation_id) "
                 "WHERE tenant_id IS NULL")


def scope_alert_log(conn: sqlite3.Connection, tenant: str) -> None:
    """An entry without a tenant predates it: it follows its deadline, so a `sent` keeps suppressing the same alert.
    An existing tenant is never overwritten. The deadlines must be stamped first."""
    add_column(conn, "alert_log", "tenant_id", "TEXT")
    conn.execute("UPDATE alert_log SET tenant_id = COALESCE("
                 "(SELECT d.tenant_id FROM deadlines d WHERE d.id = alert_log.deadline_id), ?) "
                 "WHERE tenant_id IS NULL", (tenant,))
    conn.execute("CREATE UNIQUE INDEX IF NOT EXISTS ux_alert_sent_tenant ON alert_log"
                 "(tenant_id, deadline_id, due_date, threshold_days, channel, recipient) WHERE status = 'sent'")
    conn.execute("DROP INDEX IF EXISTS ux_alert_sent")


def _copy_recipients(conn: sqlite3.Connection, retired: str, tenant: str) -> Tuple[int, int]:
    """The installation's recipients belong to the default tenant. Rows keep their id, state and order."""
    copied = 0
    found = read_rows(conn, RECIPIENTS_TABLE, f"SELECT id, channel, address, active FROM {retired} ORDER BY rowid")
    for number, row in enumerate(found, start=1):
        if not all(isinstance(row[name], str) for name in ("id", "channel", "address")):
            raise RuntimeError(f"{_refused(RECIPIENTS_TABLE)}: row {number}: id, channel and address must be text")
        if not isinstance(row["active"], int) or row["active"] not in (0, 1):
            raise RuntimeError(f"{_refused(RECIPIENTS_TABLE)}: row {number}: active must be 0 or 1")
        conn.execute(f"INSERT INTO {RECIPIENTS_TABLE} (id, tenant_id, channel, address, active) VALUES (?, ?, ?, ?, ?)",
                     (row["id"], tenant, row["channel"], row["address"], row["active"]))
        copied += 1
    return copied, 0


def upgrade_recipients(conn: sqlite3.Connection, tenant: str, ddl: str) -> None:
    rebuild_table(conn, RECIPIENTS_TABLE, tenant=tenant, current=_RECIPIENTS_LEGACY | {"tenant_id"},
                  legacy=_RECIPIENTS_LEGACY, ddl=ddl, copy=_copy_recipients)

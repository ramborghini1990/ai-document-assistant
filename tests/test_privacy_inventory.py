"""Every stored column is classified for personal data (ADR 0020): a new column fails here until someone decides what
an erasure does with it."""
import re

import pytest

from app.domain.privacy import INVENTORY, Treatment
from app.storage import pg_schema
from app.storage.connection import connection

PERSONAL = {Treatment.PSEUDONYMIZE, Treatment.DELETE, Treatment.REDACT, Treatment.RETAIN_AUDIT,
            Treatment.DOCUMENT_REMOVAL, Treatment.REPORT_ONLY}
#: Not product tables: SQLite internals and the renamed copy of the old page table (no tenant, never read; ADR 0001).
IGNORED = {"document_pages_legacy"}
_NOT_COLUMNS = ("PRIMARY", "UNIQUE", "FOREIGN", "CHECK", "REFERENCES", ")")


def _sqlite_columns():
    found = {}
    with connection() as conn:
        for (table,) in conn.execute("SELECT name FROM sqlite_master WHERE type = 'table' AND name NOT LIKE 'sqlite_%'"):
            if table not in IGNORED:
                found[table] = {r[1] for r in conn.execute(f"PRAGMA table_info({table})")}
    return found


def _pg_columns():
    found = {}
    for statement in pg_schema.STATEMENTS:
        head = re.match(r"CREATE TABLE IF NOT EXISTS (\w+) \(", statement)
        if head:
            found[head.group(1)] = {line.split()[0] for line in (ln.strip() for ln in statement.split("\n")[1:])
                                    if line and not line.startswith(_NOT_COLUMNS)}
    return found


@pytest.mark.offline
def test_every_sqlite_column_is_classified():
    missing = {f"{t}.{c}" for t, columns in _sqlite_columns().items() for c in columns
               if c not in INVENTORY.get(t, {})}
    assert missing == set()


@pytest.mark.offline
def test_every_postgresql_column_is_classified():
    columns = _pg_columns()
    assert len(columns) >= 17                                      # the parser found the tables, not nothing
    missing = {f"{t}.{c}" for t, cols in columns.items() for c in cols if c not in INVENTORY.get(t, {})}
    assert missing == set()


@pytest.mark.offline
def test_the_inventory_has_no_stale_entry():
    known = {}
    for source in (_sqlite_columns(), _pg_columns()):
        for table, columns in source.items():
            known.setdefault(table, set()).update(columns)
    stale = {f"{t}.{c}" for t, columns in INVENTORY.items() for c in columns if c not in known.get(t, set())}
    assert stale == set()
    assert set(INVENTORY) == set(known)


@pytest.mark.offline
def test_an_unclassified_new_column_would_fail(monkeypatch):
    """The guard works: add a column to the live database and the first test reports it."""
    with connection() as conn:
        conn.execute("ALTER TABLE users ADD COLUMN email TEXT")
    missing = {f"{t}.{c}" for t, columns in _sqlite_columns().items() for c in columns
               if c not in INVENTORY.get(t, {})}
    assert missing == {"users.email"}


@pytest.mark.offline
def test_review_events_audit_columns_are_retained_not_erased():
    audit = {c for c, t in INVENTORY["review_events"].items() if t is Treatment.RETAIN_AUDIT}
    assert {"reviewer_id", "old_json", "new_json", "reason"} <= audit


@pytest.mark.offline
def test_a_person_identifier_has_an_erasure_treatment_or_is_retained_audit():
    """Columns that hold who somebody is are never `not_personal`."""
    for table, column in [("users", "id"), ("documents", "user_id"), ("conversations", "user_id"),
                          ("jobs", "requested_by"), ("alert_recipients", "address"), ("alert_log", "recipient"),
                          ("alert_outbox", "recipient"), ("review_events", "reviewer_id"),
                          ("erasure_ledger", "requested_by")]:
        assert INVENTORY[table][column] in PERSONAL, f"{table}.{column}"


@pytest.mark.offline
def test_the_inventory_never_marks_the_audit_trail_for_change():
    changing = {Treatment.PSEUDONYMIZE, Treatment.DELETE, Treatment.REDACT}
    assert not [c for c, t in INVENTORY["review_events"].items() if t in changing]
    assert not [c for c, t in INVENTORY["erasure_ledger"].items() if t in changing]

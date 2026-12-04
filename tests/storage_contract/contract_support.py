"""Helpers of the repository contract suite: the backend handle, a settable clock and the safety rules of the
opt-in PostgreSQL leg (`TEST_DATABASE_URL`)."""
from __future__ import annotations

import uuid
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Any, Callable, ContextManager, Dict, Iterator, List, Optional, Sequence, Tuple, Type
from urllib.parse import quote, urlsplit, urlunsplit

from app.domain.models import ExtractionResult, FieldStatus, FieldValue, Record
from app.storage.factory import Repositories
from app.storage.protocols import ReviewEdit

T0 = datetime(2026, 12, 3, 10, 0, tzinfo=timezone.utc)


class Clock:
    def __init__(self) -> None:
        self.now = T0

    def __call__(self) -> datetime:
        return self.now

    def advance(self, seconds: float) -> None:
        self.now = self.now + timedelta(seconds=seconds)


@dataclass
class Backend:
    name: str
    repos: Repositories
    clock: Clock
    connect: Callable[[], ContextManager[Any]]
    placeholder: str
    database_error: Tuple[Type[BaseException], ...]
    users_are_tenant_scoped: bool
    append_only_attacks: Tuple[str, ...]
    ensure_schema: Callable[[], None]

    def sql(self, statement: str, params: Sequence[Any] = ()) -> List[Dict[str, Any]]:
        """Raw SQL, written with `?` placeholders, in its own committed transaction."""
        with self.connect() as conn:
            cursor = conn.execute(statement.replace("?", self.placeholder), tuple(params))
            return [dict(r) for r in cursor.fetchall()] if cursor.description else []

    def user(self, tenant: Optional[str] = "a") -> str:
        return self.repos.users.create(tenant_id=tenant)


def value(raw: str, status: FieldStatus = FieldStatus.EXTRACTED) -> FieldValue:
    return FieldValue(raw_value=raw, normalized_value=raw, status=status)


def record(document_id: Optional[str], key: str = "p1-r1", raw: str = "1") -> Record:
    return Record(fields={"campo": value(raw)}, source_document="doc.pdf", source_page=1, record_key=key,
                  source_document_id=document_id)


def result(document_id: str, *keys: str) -> ExtractionResult:
    return ExtractionResult(schema="schema_x", module_id="module_x",
                            records=tuple(record(document_id, k) for k in (keys or ("p1-r1",))))


def edit(old: str = "1", new: str = "2", **extra: Any) -> ReviewEdit:
    return ReviewEdit(schema_name="schema_x", field_name="campo", old_value=value(old),
                      new_value=value(new, FieldStatus.EDITED), **extra)


# ----------------------------------------------------------------------------- the opt-in PostgreSQL leg
def _target(url: str) -> Tuple[str, int, str]:
    parts = urlsplit(url)
    return (parts.hostname or "", parts.port or 5432, parts.path)


def refusal_reason(test_url: str, live_url: Optional[str]) -> Optional[str]:
    """Why the PostgreSQL leg must not run against `test_url`, or `None`. Never contains a URL."""
    if not test_url.startswith(("postgresql://", "postgres://")):
        return "TEST_DATABASE_URL must start with postgresql:// or postgres://"
    if live_url is not None and (test_url == live_url or _target(test_url) == _target(live_url)):
        return "TEST_DATABASE_URL points at the same database as DATABASE_URL: use a separate test database"
    if "options=" in urlsplit(test_url).query:
        return "TEST_DATABASE_URL must not set `options`: the suite uses it to select its throw-away schema"
    return None


def with_search_path(url: str, schema: str, *also: str) -> str:
    separator = "&" if urlsplit(url).query else "?"
    return f"{url}{separator}options={quote(f'-csearch_path={",".join((schema, *also))}', safe='')}"


def with_credentials(url: str, user: str, password: str) -> str:
    """`url` for another role: same server and database, none of the original credentials (netloc or query)."""
    parts = urlsplit(url)
    netloc = f"{quote(user, safe='')}:{quote(password, safe='')}@{parts.netloc.rsplit('@', 1)[-1]}"
    kept = [item for item in parts.query.split("&") if item and item.split("=", 1)[0] not in ("user", "password")]
    return urlunsplit((parts.scheme, netloc, parts.path, "&".join(kept), parts.fragment))


#: Where the suite installs pgvector when the test database does not have it yet (outside the throw-away schemas, which
#: are dropped with everything in them).
EXTENSION_SCHEMA = "contract_ext"


def extension_schema(url: str) -> str:
    """The schema that holds the pgvector extension of the test database; installs it when it is missing. The server
    must provide pgvector (image `pgvector/pgvector:pg16`)."""
    import psycopg
    from psycopg import sql

    find = ("SELECT n.nspname FROM pg_extension e JOIN pg_namespace n ON n.oid = e.extnamespace "
            "WHERE e.extname = 'vector'")
    with psycopg.connect(url, autocommit=True) as admin:
        found = admin.execute(find).fetchone()
        if found is not None:
            return str(found[0])
        admin.execute(sql.SQL("CREATE SCHEMA IF NOT EXISTS {}").format(sql.Identifier(EXTENSION_SCHEMA)))
        admin.execute(sql.SQL("CREATE EXTENSION vector WITH SCHEMA {}").format(sql.Identifier(EXTENSION_SCHEMA)))
    return EXTENSION_SCHEMA


@dataclass(frozen=True)
class Throwaway:
    """One isolated schema, reachable in two ways. `app_url`: a throw-away role that is neither superuser nor
    `BYPASSRLS` and owns the schema, as the application runs. `admin_url`: the role of `TEST_DATABASE_URL`, for raw
    inspection that row-level security must not narrow."""

    app_url: str
    admin_url: str


@contextmanager
def throwaway_schema(url: str) -> Iterator[Throwaway]:
    """Create an isolated schema owned by a new restricted role, yield its URLs, and drop both afterwards. The role of
    `url` must be allowed to create roles."""
    import psycopg
    from psycopg import sql

    extension = extension_schema(url)
    suffix = uuid.uuid4().hex
    name, role, password = f"contract_{suffix}", f"contract_role_{suffix}", uuid.uuid4().hex
    with psycopg.connect(url, autocommit=True) as admin:
        admin.execute(sql.SQL("CREATE ROLE {} LOGIN NOSUPERUSER NOCREATEDB NOCREATEROLE NOBYPASSRLS PASSWORD {}")
                      .format(sql.Identifier(role), sql.Literal(password)))
        admin.execute(sql.SQL("CREATE SCHEMA {} AUTHORIZATION {}").format(sql.Identifier(name), sql.Identifier(role)))
        admin.execute(sql.SQL("GRANT USAGE ON SCHEMA {} TO {}").format(sql.Identifier(extension), sql.Identifier(role)))
    try:
        yield Throwaway(app_url=with_search_path(with_credentials(url, role, password), name, extension),
                        admin_url=with_search_path(url, name, extension))
    finally:
        with psycopg.connect(url, autocommit=True) as admin:
            admin.execute(sql.SQL("DROP SCHEMA {} CASCADE").format(sql.Identifier(name)))
            admin.execute(sql.SQL("DROP OWNED BY {}").format(sql.Identifier(role)))         # the grant above
            admin.execute(sql.SQL("DROP ROLE {}").format(sql.Identifier(role)))


@contextmanager
def admin_connection(admin_url: str) -> Iterator[Any]:
    """One transaction of the administrator inside the throw-away schema; rows are dicts."""
    import psycopg
    from psycopg.rows import dict_row

    with psycopg.connect(admin_url, row_factory=dict_row) as conn:
        yield conn

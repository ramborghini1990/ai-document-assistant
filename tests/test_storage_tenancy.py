"""Tenancy for the storage layer (ADR-012): default tenant config, tenant resolution, scoped connections."""
import ast
import sqlite3
import sys
from pathlib import Path

import pytest

from app import config
from app.storage.connection import connection
from app.storage.tenancy import resolve_tenant

STORAGE_DIR = Path(__file__).resolve().parent.parent / "app" / "storage"


# ----------------------------------------------------------------------------- default tenant config
@pytest.mark.offline
def test_default_tenant_id_unset_is_default(monkeypatch):
    monkeypatch.delenv("DEFAULT_TENANT_ID", raising=False)
    assert config.get_default_tenant_id() == "default"


@pytest.mark.offline
def test_default_tenant_id_reads_env_at_call_time(monkeypatch):
    monkeypatch.setenv("DEFAULT_TENANT_ID", "acme-srl")
    assert config.get_default_tenant_id() == "acme-srl"
    monkeypatch.setenv("DEFAULT_TENANT_ID", "other")
    assert config.get_default_tenant_id() == "other"


@pytest.mark.offline
@pytest.mark.parametrize("bad", ["", "   "])
def test_blank_default_tenant_env_raises(monkeypatch, bad):
    monkeypatch.setenv("DEFAULT_TENANT_ID", bad)
    with pytest.raises(ValueError, match="DEFAULT_TENANT_ID"):
        config.get_default_tenant_id()


# ----------------------------------------------------------------------------- tenant resolution
@pytest.mark.offline
def test_resolve_tenant_none_uses_default(monkeypatch):
    monkeypatch.setenv("DEFAULT_TENANT_ID", "acme-srl")
    assert resolve_tenant(None) == "acme-srl"
    assert resolve_tenant() == "acme-srl"


@pytest.mark.offline
def test_resolve_tenant_explicit_value_is_kept():
    assert resolve_tenant("tenant-b") == "tenant-b"


@pytest.mark.offline
@pytest.mark.parametrize("bad", ["", "   ", "\t"])
def test_resolve_tenant_blank_explicit_raises(bad):
    # an explicit blank is a caller bug: it must never fall back to the default tenant
    with pytest.raises(ValueError, match="tenant_id"):
        resolve_tenant(bad)


# ----------------------------------------------------------------------------- scoped connection
@pytest.mark.offline
def test_connection_commits_and_always_closes():
    with connection() as conn:
        conn.execute("INSERT INTO users (id) VALUES (?)", ("u-commit",))
    with pytest.raises(sqlite3.ProgrammingError):
        conn.execute("SELECT 1")
    with connection() as conn2:
        assert conn2.execute("SELECT id FROM users WHERE id = ?", ("u-commit",)).fetchone() is not None


@pytest.mark.offline
def test_connection_rolls_back_on_error_and_closes():
    holder = []
    with pytest.raises(RuntimeError):
        with connection() as conn:
            holder.append(conn)
            conn.execute("INSERT INTO users (id) VALUES (?)", ("u-rollback",))
            raise RuntimeError("boom")
    with pytest.raises(sqlite3.ProgrammingError):
        holder[0].execute("SELECT 1")
    with connection() as conn2:
        assert conn2.execute("SELECT id FROM users WHERE id = ?", ("u-rollback",)).fetchone() is None


@pytest.mark.offline
def test_connection_enforces_foreign_keys():
    with pytest.raises(sqlite3.IntegrityError):
        with connection() as conn:
            conn.execute("INSERT INTO documents (id, user_id, filename) VALUES (?, ?, ?)",
                         ("d1", "no-such-user", "f.pdf"))


@pytest.mark.offline
def test_connection_resolves_db_path_per_call(monkeypatch, tmp_path):
    other = tmp_path / "other.db"
    sqlite3.connect(other).close()
    monkeypatch.setenv("ASSISTANT_DB_PATH", str(other))
    with connection() as conn:
        tables = {r["name"] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    assert "users" not in tables          # we are on the second database, not the fixture one


@pytest.mark.offline
def test_connection_uses_row_factory():
    with connection() as conn:
        row = conn.execute("SELECT 1 AS one").fetchone()
    assert row["one"] == 1


# ----------------------------------------------------------------------------- layering guard
@pytest.mark.offline
def test_storage_imports_only_stdlib_config_domain_and_itself():
    allowed_app = ("app.config", "app.domain", "app.storage")
    stdlib = set(sys.stdlib_module_names)
    files = sorted(STORAGE_DIR.glob("*.py"))
    assert files, "app/storage has no modules"
    for path in files:
        tree = ast.parse(path.read_text(encoding="utf-8"))
        for node in ast.walk(tree):
            names = []
            if isinstance(node, ast.Import):
                names = [a.name for a in node.names]
            elif isinstance(node, ast.ImportFrom) and node.level == 0 and node.module:
                names = [node.module]
            for name in names:
                top = name.split(".")[0]
                if top == "app":
                    if (path.name, name) in {("migrate.py", "app.logging_config"), ("backup_cli.py", "app.logging_config")}:
                        continue                    # the two entry points of this package configure logging (ADR 0005, 0019)
                    assert name.startswith(allowed_app), f"{path.name} imports {name}"
                elif top == "psycopg":
                    # the approved PostgreSQL driver (ADR 0004), in the `pg_*` modules only; laziness is tested apart
                    assert path.name.startswith("pg_"), f"{path.name} imports {name}"
                elif top == "cryptography":
                    # the backup container's AES-GCM (ADR 0022; already a pinned runtime dependency): that one module only
                    assert path.name == "backup_crypto.py", f"{path.name} imports {name}"
                elif top == "psycopg_pool":
                    # the approved pool library (ADR 0006): the connection module only
                    assert path.name == "pg_connection.py", f"{path.name} imports {name}"
                else:
                    assert top in stdlib or top == "__future__", f"{path.name} imports non-stdlib {name}"


@pytest.mark.offline
def test_storage_has_no_hardcoded_module_or_schema_names():
    from app.extraction.registry import reload_registry

    names = set()
    for module_id, module in reload_registry().items():
        names.add(module_id)
        names.update(module.schemas)
    assert names
    for path in sorted(STORAGE_DIR.glob("*.py")):
        for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
            if isinstance(node, ast.Constant) and isinstance(node.value, str):
                assert node.value not in names, f"{path.name} hardcodes {node.value!r}"


# ----------------------------------------------------------------------------- ADR-012: tenant on every call
def _public_methods(cls):
    import inspect
    return {n: f for n, f in inspect.getmembers(cls, inspect.isfunction) if not n.startswith("_")}


def _protocol_classes():
    import inspect
    from app.storage import protocols
    return [c for n, c in inspect.getmembers(protocols, inspect.isclass)
            if n.endswith("Repository") and c.__module__ == protocols.__name__]


@pytest.mark.offline
def test_the_repository_protocols_are_the_listed_ones():
    assert sorted(c.__name__ for c in _protocol_classes()) == [
        "AlertLogRepository", "AlertOutboxRepository", "ConversationRepository", "DeadlineRepository", "DocumentRepository",
        "ExtractionRepository", "JobRepository", "KpiSnapshotRepository", "ModelUsageRepository", "PrivacyRepository",
        "ProfileRepository", "RecipientRepository", "ReviewRepository"]


@pytest.mark.offline
def test_every_protocol_method_takes_an_optional_keyword_only_tenant_id():
    import inspect
    for proto in _protocol_classes():
        methods = _public_methods(proto)
        assert methods, proto.__name__
        for name, func in methods.items():
            param = inspect.signature(func).parameters.get("tenant_id")
            assert param is not None, f"{proto.__name__}.{name} has no tenant_id"
            assert param.kind is inspect.Parameter.KEYWORD_ONLY, f"{proto.__name__}.{name}"
            assert param.default is None, f"{proto.__name__}.{name}"


@pytest.mark.offline
def test_the_sqlite_classes_implement_exactly_the_protocol_methods():
    import inspect
    from app.storage.factory import build_sqlite_repositories
    repos = build_sqlite_repositories()
    pairs = {"DocumentRepository": repos.documents, "ExtractionRepository": repos.extractions,
             "ReviewRepository": repos.reviews, "DeadlineRepository": repos.deadlines,
             "JobRepository": repos.jobs, "ProfileRepository": repos.profiles,
             "ConversationRepository": repos.conversations, "RecipientRepository": repos.recipients,
             "AlertLogRepository": repos.alert_log, "AlertOutboxRepository": repos.outbox,
             "KpiSnapshotRepository": repos.kpis, "PrivacyRepository": repos.privacy,
             "ModelUsageRepository": repos.usage}
    for proto in _protocol_classes():
        impl = pairs[proto.__name__]
        impl_methods = _public_methods(type(impl))
        assert set(impl_methods) == set(_public_methods(proto)), proto.__name__
        for name, func in _public_methods(proto).items():
            assert inspect.signature(impl_methods[name]).parameters.keys() == inspect.signature(func).parameters.keys()


@pytest.mark.offline
def test_the_default_tenant_flows_through_the_repositories(monkeypatch):
    from app.database.database import create_user
    from app.domain.models import ExtractionResult, FieldStatus, FieldValue, Record
    from app.storage.factory import build_sqlite_repositories
    from app.storage.protocols import ReviewEdit

    monkeypatch.setenv("DEFAULT_TENANT_ID", "acme-srl")
    repos = build_sqlite_repositories()
    doc = repos.documents.add(create_user(), "a.pdf")
    assert doc.tenant_id == "acme-srl"
    repos.documents.save_pages(doc.document_id, [{"page_number": 1, "text": "ciao"}])
    rec = Record("a.pdf", 1, {"f": FieldValue("1", 1.0, FieldStatus.EXTRACTED)}, source_document_id=doc.document_id)
    repos.extractions.save_result(doc.document_id, ExtractionResult("sch_a", "mod_a", (rec,)))
    (event,) = repos.reviews.record_edits(
        doc.document_id, [ReviewEdit("sch_a", "f", FieldValue("2", 2.0, FieldStatus.EDITED), rec.fields["f"])],
        reviewer_id="auditor-1")
    repos.deadlines.upsert("dl-1", "mod_a", "sch_a", "f", "d", "2027-01-31", [7], source_document_id=doc.document_id)
    assert event.tenant_id == "acme-srl"
    assert [d.tenant_id for d in repos.deadlines.list_active()] == ["acme-srl"]
    with connection() as conn:
        for table in ("documents", "document_pages", "extraction_results", "extraction_records",
                      "review_events", "deadlines"):
            tenants = {r[0] for r in conn.execute(f"SELECT DISTINCT tenant_id FROM {table}")}
            assert tenants == {"acme-srl"}, table

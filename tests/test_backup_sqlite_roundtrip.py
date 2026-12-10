"""Back up, wipe, restore and verify, for the SQLite install (documents through the repositories, vectors in a real Chroma
store). Offline and on scratch folders: `isolated_database` is the database, `tmp_path` holds everything else (ADR 0019)."""
import gc
import logging
import shutil
import sqlite3
from datetime import datetime, timezone
from pathlib import Path

import chromadb
import pytest
from chromadb.api.shared_system_client import SharedSystemClient

from app.storage import backup
from app.storage.backup import BackupError
from app.storage.backup_cli import main
from app.storage.factory import build_sqlite_repositories

PAGES = [{"page_number": 1, "text": "Autorizzazione n. 123 — scadenza 31/12/2027.", "is_scanned": False}]
MOMENT = datetime(2026, 12, 10, 9, 0, 0, tzinfo=timezone.utc)


def clock() -> datetime:
    return MOMENT


def fill_tenants() -> dict:
    """Two companies, one document each, written through the repositories."""
    repos = build_sqlite_repositories()
    ids = {}
    for tenant, user, name in (("tenant-a", "ana", "a.pdf"), ("tenant-b", "bea", "b.pdf")):
        repos.users.ensure(user, tenant_id=tenant)
        document = repos.documents.add(user, name, tenant_id=tenant)
        repos.documents.save_pages(document.document_id, PAGES, tenant_id=tenant)
        ids[tenant] = document.document_id
    return ids


def fill_chroma(folder: Path) -> None:
    client = chromadb.PersistentClient(path=str(folder))
    collection = client.get_or_create_collection("document_chunks", metadata={"hnsw:space": "cosine"})
    collection.add(ids=["a-1", "b-1"], embeddings=[[1.0, 0.0, 0.0], [0.0, 1.0, 0.0]], documents=["alfa", "beta"],
                   metadatas=[{"tenant_id": "tenant-a"}, {"tenant_id": "tenant-b"}])
    release(client)


def release(client) -> None:
    """Chroma keeps its files open until its system is stopped; on Windows a folder cannot be removed before."""
    client._system.stop()
    SharedSystemClient.clear_system_cache()
    gc.collect()


def read_chroma(folder: Path):
    client = chromadb.PersistentClient(path=str(folder))
    try:
        collection = client.get_collection("document_chunks")
        nearest = collection.query(query_embeddings=[[0.0, 1.0, 0.0]], n_results=1, include=["documents", "metadatas"])
        return collection.count(), nearest["documents"][0], nearest["metadatas"][0]
    finally:
        release(client)


@pytest.mark.offline
def test_full_round_trip_of_two_tenants_with_their_vectors(isolated_database, tmp_path):
    ids = fill_tenants()
    chroma = tmp_path / "chroma_data"
    fill_chroma(chroma)
    database = Path(isolated_database)
    out = tmp_path / "backups" / "b.tar.gz"
    info = backup.backup_sqlite(out, source=database, chroma_dir=chroma, clock=clock)
    assert info.kind == "sqlite" and info.path == out

    for leftover in database.parent.glob(database.name + "*"):         # wipe: the file and its -wal / -shm
        leftover.unlink()
    shutil.rmtree(chroma)
    assert not database.exists() and not chroma.exists()

    restored = backup.restore_sqlite(out, target=database, chroma_dir=chroma, clock=clock)

    assert restored.foreign_key_violations == 0 and restored.moved_aside == []
    repos = build_sqlite_repositories()
    for tenant, other in (("tenant-a", "tenant-b"), ("tenant-b", "tenant-a")):
        assert repos.documents.get(ids[tenant], tenant_id=tenant) is not None
        assert repos.documents.get(ids[other], tenant_id=tenant) is None            # companies still cannot see each other
        assert [d.document_id for d in repos.documents.list_documents(tenant_id=tenant)] == [ids[tenant]]
        assert repos.documents.get_pages(ids[tenant], tenant_id=tenant)[0]["text"] == PAGES[0]["text"]
    with sqlite3.connect(database) as conn:
        assert conn.execute("PRAGMA integrity_check").fetchall() == [("ok",)]
    count, documents, metadatas = read_chroma(chroma)
    assert (count, documents, metadatas) == (2, ["beta"], [{"tenant_id": "tenant-b"}])


@pytest.mark.offline
def test_a_backup_taken_beside_a_writer_in_wal_mode_holds_every_committed_row(tmp_path):
    source = tmp_path / "live.db"
    writer = sqlite3.connect(source)
    writer.execute("PRAGMA journal_mode=WAL")
    writer.execute("CREATE TABLE t (v TEXT)")
    writer.executemany("INSERT INTO t VALUES (?)", [(f"committed{i}",) for i in range(50)])
    writer.commit()
    writer.execute("INSERT INTO t VALUES ('not committed')")        # an open transaction: must not be in the backup
    out = tmp_path / "b.tar.gz"
    try:
        backup.backup_sqlite(out, source=source, chroma_dir=None, clock=clock)
    finally:
        writer.rollback()
        writer.close()
    target = tmp_path / "restored.db"
    backup.restore_sqlite(out, target=target, chroma_dir=None, clock=clock)
    with sqlite3.connect(target) as conn:
        assert conn.execute("SELECT count(*) FROM t").fetchone() == (50,)
        assert conn.execute("SELECT count(*) FROM t WHERE v = 'not committed'").fetchone() == (0,)


@pytest.mark.offline
def test_restore_refuses_a_target_that_exists_unless_forced_and_then_keeps_the_old_one_aside(tmp_path):
    source = tmp_path / "s.db"
    sqlite3.connect(source).execute("CREATE TABLE new_data (x)").connection.close()
    out = tmp_path / "b.tar.gz"
    backup.backup_sqlite(out, source=source, chroma_dir=None, clock=clock)
    target = tmp_path / "target.db"
    sqlite3.connect(target).execute("CREATE TABLE old_data (x)").connection.close()
    (tmp_path / "target.db-wal").write_bytes(b"stale journal of the old database")
    before = target.read_bytes()

    with pytest.raises(BackupError, match="--force"):
        backup.restore_sqlite(out, target=target, chroma_dir=None, clock=clock)
    assert target.read_bytes() == before                         # refused: nothing touched

    result = backup.restore_sqlite(out, target=target, chroma_dir=None, force=True, clock=clock)
    with sqlite3.connect(target) as conn:
        tables = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type = 'table'")}
    assert tables == {"new_data"}
    assert not (tmp_path / "target.db-wal").exists()             # a stale journal must never meet the restored file
    aside = {p.name: p for p in result.moved_aside}
    assert set(aside) == {"target.db.before-restore-20261210T090000Z", "target.db-wal.before-restore-20261210T090000Z"}
    assert aside["target.db.before-restore-20261210T090000Z"].read_bytes() == before


@pytest.mark.offline
def test_restore_leaves_the_target_untouched_when_the_vector_folder_cannot_be_replaced(tmp_path, monkeypatch):
    source = tmp_path / "s.db"
    sqlite3.connect(source).execute("CREATE TABLE t (x)").connection.close()
    chroma = tmp_path / "chroma"
    chroma.mkdir()
    (chroma / "f").write_bytes(b"old vectors")
    out = tmp_path / "b.tar.gz"
    backup.backup_sqlite(out, source=source, chroma_dir=chroma, clock=clock)
    target = tmp_path / "target.db"
    sqlite3.connect(target).execute("CREATE TABLE old_data (x)").connection.close()
    before = target.read_bytes()

    real_replace = backup.os.replace

    def failing_replace(src, dst):
        if Path(dst).name == "chroma" and Path(src).name.endswith(".restore-tmp"):
            raise OSError("disk full")                            # the last step of the swap
        return real_replace(src, dst)

    with monkeypatch.context() as patched:
        patched.setattr(backup.os, "replace", failing_replace)
        with pytest.raises(BackupError, match="nothing was changed"):
            backup.restore_sqlite(out, target=target, chroma_dir=chroma, force=True, clock=clock)
    assert target.read_bytes() == before
    assert (chroma / "f").read_bytes() == b"old vectors"
    assert not list(tmp_path.glob("*.restore-tmp")) and not list(tmp_path.glob("*before-restore*"))


@pytest.mark.offline
def test_a_vector_store_in_the_archive_needs_a_folder_or_an_explicit_no_chroma(tmp_path):
    source = tmp_path / "s.db"
    sqlite3.connect(source).execute("CREATE TABLE t (x)").connection.close()
    chroma = tmp_path / "chroma"
    chroma.mkdir()
    (chroma / "f").write_bytes(b"v")
    out = tmp_path / "b.tar.gz"
    backup.backup_sqlite(out, source=source, chroma_dir=chroma, clock=clock)
    with pytest.raises(BackupError, match="vector store"):
        backup.restore_sqlite(out, target=tmp_path / "t.db", chroma_dir=None, clock=clock)
    backup.restore_sqlite(out, target=tmp_path / "t.db", chroma_dir=None, skip_chroma=True, clock=clock)
    assert (tmp_path / "t.db").exists()

    no_vectors = tmp_path / "nv.tar.gz"
    backup.backup_sqlite(no_vectors, source=source, chroma_dir=None, clock=clock)
    with pytest.raises(BackupError, match="no vector store"):
        backup.restore_sqlite(no_vectors, target=tmp_path / "t2.db", chroma_dir=tmp_path / "somewhere", clock=clock)


@pytest.mark.offline
def test_restore_refuses_to_fill_a_vector_folder_that_has_files_unless_forced(tmp_path):
    source = tmp_path / "s.db"
    sqlite3.connect(source).execute("CREATE TABLE t (x)").connection.close()
    chroma = tmp_path / "chroma"
    chroma.mkdir()
    (chroma / "f").write_bytes(b"v")
    out = tmp_path / "b.tar.gz"
    backup.backup_sqlite(out, source=source, chroma_dir=chroma, clock=clock)
    with pytest.raises(BackupError, match="--force"):
        backup.restore_sqlite(out, target=tmp_path / "t.db", chroma_dir=chroma, clock=clock)
    assert not (tmp_path / "t.db").exists()


# ----------------------------------------------------------------------------- the command line
@pytest.mark.offline
def test_cli_backup_verify_and_restore_with_exit_codes(isolated_database, tmp_path, caplog):
    fill_tenants()
    out_dir = tmp_path / "backups"
    caplog.set_level(logging.INFO, logger="app")
    assert main(["sqlite", "backup", "--output-dir", str(out_dir), "--no-chroma"]) == 0
    (archive,) = list(out_dir.glob("sqlite-*.tar.gz"))
    assert main(["sqlite", "verify", str(archive)]) == 0
    target = tmp_path / "restored.db"
    assert main(["sqlite", "restore", str(archive), "--target", str(target), "--no-chroma"]) == 0
    assert main(["sqlite", "restore", str(archive), "--target", str(target), "--no-chroma"]) == 1      # refused: exists
    assert "beat" in caplog.text and "dry-run" in caplog.text           # the reminder about alerts after a restore
    archive.write_bytes(b"damaged")
    assert main(["sqlite", "verify", str(archive)]) == 1


@pytest.mark.offline
def test_cli_exit_code_2_when_it_cannot_start(isolated_database, tmp_path, monkeypatch):
    monkeypatch.setenv("DATABASE_URL", "postgresql://app@db.invalid:5432/app")
    assert main(["sqlite", "backup", "--output-dir", str(tmp_path / "b"), "--no-chroma"]) == 2     # names no --source
    monkeypatch.setenv("DATABASE_URL", "mysql://wrong")
    assert main(["sqlite", "backup", "--output-dir", str(tmp_path / "b"), "--no-chroma"]) == 2     # bad configuration
    monkeypatch.delenv("DATABASE_URL")
    assert main(["sqlite", "backup", "--output-dir", str(tmp_path / "b"), "--source", str(tmp_path / "nope.db"),
                 "--no-chroma"]) == 2                                                              # no such file
    assert not (tmp_path / "nope.db").exists()

"""The backup archive and the rules a backup or restore must never break (ADR 0019). Everything runs on scratch folders
(`tmp_path`) and the `isolated_database`; `assistant.db` is never opened."""
import hashlib
import io
import json
import os
import sqlite3
import tarfile
from datetime import datetime, timezone
from pathlib import Path

import pytest

from app.storage import backup
from app.storage.backup import BackupError

MOMENT = datetime(2026, 12, 10, 8, 30, 15, tzinfo=timezone.utc)


def clock() -> datetime:
    return MOMENT


def make_db(path: Path, rows: int = 3) -> Path:
    conn = sqlite3.connect(path)
    conn.execute("CREATE TABLE t (id INTEGER PRIMARY KEY, v TEXT)")
    conn.executemany("INSERT INTO t (v) VALUES (?)", [(f"row{i}",) for i in range(rows)])
    conn.commit()
    conn.close()
    return path


def make_chroma(folder: Path) -> Path:
    (folder / "seg").mkdir(parents=True)
    (folder / "chroma.sqlite3").write_bytes(b"vectors-db")
    (folder / "seg" / "data.bin").write_bytes(b"\x00\x01\x02" * 50)
    return folder


def hand_made_archive(path: Path, members, manifest=None, kind="sqlite") -> Path:
    """An archive written by hand, to give the reader what a careless or hostile writer could produce. `members` is a list
    of (name, bytes) or (name, TarInfo, None)."""
    files = {}
    with tarfile.open(path, "w:gz") as tar:
        for member in members:
            if len(member) == 2:
                name, data = member
                info = tarfile.TarInfo(name)
                info.size = len(data)
                tar.addfile(info, io.BytesIO(data))
                files[name] = {"sha256": hashlib.sha256(data).hexdigest(), "size": len(data)}
            else:
                tar.addfile(member[1])
        document = manifest if manifest is not None else {"format": 1, "kind": kind, "created_at": "x", "files": files}
        data = json.dumps(document).encode()
        info = tarfile.TarInfo("manifest.json")
        info.size = len(data)
        tar.addfile(info, io.BytesIO(data))
    return path


@pytest.fixture
def archive(tmp_path) -> Path:
    source = make_db(tmp_path / "source.db")
    out = tmp_path / "out" / "backup.tar.gz"
    backup.backup_sqlite(out, source=source, chroma_dir=make_chroma(tmp_path / "chroma"), clock=clock)
    return out


# ----------------------------------------------------------------------------- what a good archive holds
@pytest.mark.offline
def test_the_manifest_lists_every_file_with_its_checksum_and_holds_nothing_secret(archive, tmp_path):
    with tarfile.open(archive) as tar:
        names = sorted(m.name for m in tar.getmembers())
        manifest = json.load(tar.extractfile("manifest.json"))
    assert names == ["chroma/chroma.sqlite3", "chroma/seg/data.bin", "manifest.json", "sqlite/database.db"]
    assert manifest["format"] == 1 and manifest["kind"] == "sqlite" and manifest["chroma"] is True
    assert manifest["created_at"] == "2026-12-10T08:30:15.000000+00:00"
    assert set(manifest["files"]) == set(names) - {"manifest.json"}
    text = json.dumps(manifest)
    for forbidden in ("://", "password", "tenant", str(tmp_path)):
        assert forbidden not in text, forbidden


@pytest.mark.offline
def test_the_archive_is_written_for_its_owner_only_and_nothing_else_is_left_beside_it(archive):
    assert sorted(p.name for p in archive.parent.iterdir()) == ["backup.tar.gz"]
    if os.name == "posix":
        assert archive.stat().st_mode & 0o777 == 0o600
        assert archive.parent.stat().st_mode & 0o777 == 0o700


@pytest.mark.offline
def test_default_archive_name_carries_the_kind_and_the_utc_time():
    assert backup.default_archive_name("sqlite", MOMENT) == "sqlite-20261210T083015Z.tar.gz"


@pytest.mark.offline
def test_verify_accepts_a_good_archive_and_reports_its_kind(archive):
    info = backup.verify_archive(archive)
    assert (info.kind, info.files) == ("sqlite", 3)


# ----------------------------------------------------------------------------- what a restore must refuse
@pytest.mark.offline
def test_a_corrupted_file_is_refused_by_its_checksum(archive, tmp_path):
    with tarfile.open(archive) as tar:
        members = {m.name: tar.extractfile(m).read() for m in tar.getmembers()}
    manifest = json.loads(members.pop("manifest.json"))
    members["chroma/seg/data.bin"] = b"tampered"
    tampered = tmp_path / "tampered.tar.gz"
    hand_made_archive(tampered, list(members.items()), manifest=manifest)
    with pytest.raises(BackupError, match="checksum"):
        backup.verify_archive(tampered)


@pytest.mark.offline
@pytest.mark.parametrize("name", ["../evil.db", "sqlite/../../evil.db", "/etc/evil", "sqlite\\..\\evil", "C:evil.db",
                                  "sqlite//x", "./sqlite/database.db"])
def test_a_member_that_could_leave_the_restore_folder_is_refused_even_when_the_manifest_lists_it(tmp_path, name):
    hostile = hand_made_archive(tmp_path / "hostile.tar.gz", [("sqlite/database.db", b"x"), (name, b"evil")])
    with pytest.raises(BackupError, match="not a safe member name"):
        backup.verify_archive(hostile)
    assert not (tmp_path.parent / "evil.db").exists()


@pytest.mark.offline
def test_a_link_or_device_member_is_refused(tmp_path):
    link = tarfile.TarInfo("sqlite/database.db")
    link.type = tarfile.SYMTYPE
    link.linkname = "/etc/passwd"
    hostile = hand_made_archive(tmp_path / "link.tar.gz", [("sqlite/database.db", link, None)], manifest={
        "format": 1, "kind": "sqlite", "created_at": "x", "files": {"sqlite/database.db": {"sha256": "0", "size": 0}}})
    with pytest.raises(BackupError, match="not a regular file"):
        backup.verify_archive(hostile)


@pytest.mark.offline
def test_a_member_the_manifest_does_not_list_and_a_listed_file_that_is_missing_are_refused(tmp_path):
    extra = hand_made_archive(tmp_path / "extra.tar.gz", [("sqlite/database.db", b"x")], manifest={
        "format": 1, "kind": "sqlite", "created_at": "x", "files": {}})
    with pytest.raises(BackupError, match="not listed"):
        backup.verify_archive(extra)
    missing = hand_made_archive(tmp_path / "missing.tar.gz", [], manifest={
        "format": 1, "kind": "sqlite", "created_at": "x",
        "files": {"sqlite/database.db": {"sha256": hashlib.sha256(b"x").hexdigest(), "size": 1}}})
    with pytest.raises(BackupError, match="missing"):
        backup.verify_archive(missing)


@pytest.mark.offline
def test_a_manifest_of_another_format_version_is_refused(tmp_path):
    future = hand_made_archive(tmp_path / "future.tar.gz", [("sqlite/database.db", b"x")], manifest={
        "format": 2, "kind": "sqlite", "created_at": "x",
        "files": {"sqlite/database.db": {"sha256": hashlib.sha256(b"x").hexdigest(), "size": 1}}})
    with pytest.raises(BackupError, match="format version 2"):
        backup.verify_archive(future)


@pytest.mark.offline
def test_an_archive_of_the_other_kind_is_refused(tmp_path):
    dump = hand_made_archive(tmp_path / "pg.tar.gz", [("postgres/dump.pgc", b"PGDMP")], kind="postgres")
    with pytest.raises(BackupError, match="postgres backup"):
        backup.restore_sqlite(dump, target=tmp_path / "t.db", chroma_dir=None)
    assert not (tmp_path / "t.db").exists()


@pytest.mark.offline
def test_a_file_that_is_not_an_archive_and_a_missing_file_are_refused(tmp_path):
    junk = tmp_path / "junk.tar.gz"
    junk.write_bytes(b"this is not an archive")
    with pytest.raises(BackupError, match="not a backup archive"):
        backup.verify_archive(junk)
    with pytest.raises(BackupError, match="not found"):
        backup.verify_archive(tmp_path / "absent.tar.gz")


# ----------------------------------------------------------------------------- what a backup must refuse
@pytest.mark.offline
def test_a_missing_source_is_refused_and_no_empty_database_is_created(tmp_path):
    absent = tmp_path / "absent.db"
    with pytest.raises(BackupError, match="not found"):
        backup.backup_sqlite(tmp_path / "out" / "b.tar.gz", source=absent, chroma_dir=None)
    assert not absent.exists() and not (tmp_path / "out" / "b.tar.gz").exists()


@pytest.mark.offline
def test_a_file_that_is_not_a_database_is_refused(tmp_path):
    junk = tmp_path / "junk.db"
    junk.write_bytes(b"x" * 4096)
    with pytest.raises(BackupError, match="cannot read"):
        backup.backup_sqlite(tmp_path / "b.tar.gz", source=junk, chroma_dir=None)
    assert not (tmp_path / "b.tar.gz").exists()


@pytest.mark.offline
def test_an_existing_archive_is_never_overwritten(tmp_path):
    source = make_db(tmp_path / "s.db")
    destination = tmp_path / "b.tar.gz"
    destination.write_bytes(b"older backup")
    with pytest.raises(BackupError, match="already exists"):
        backup.backup_sqlite(destination, source=source, chroma_dir=None)
    assert destination.read_bytes() == b"older backup"


@pytest.mark.offline
def test_backup_never_modifies_the_source(tmp_path):
    source = make_db(tmp_path / "s.db")
    before = (source.read_bytes(), source.stat().st_mtime_ns)
    backup.backup_sqlite(tmp_path / "b.tar.gz", source=source, chroma_dir=None)
    assert (source.read_bytes(), source.stat().st_mtime_ns) == before


@pytest.mark.offline
def test_a_vector_store_that_changes_while_it_is_copied_is_refused(tmp_path, monkeypatch):
    """A writer is still running: a torn copy of the vector store would look like a good backup."""
    source = make_db(tmp_path / "s.db")
    chroma = make_chroma(tmp_path / "chroma")
    original = backup._copy_database

    def writer_active(src, dst):
        original(src, dst)
        (chroma / "seg" / "data.bin").write_bytes(b"a writer was here")

    monkeypatch.setattr(backup, "_copy_database", writer_active)
    with pytest.raises(BackupError, match="changed while"):
        backup.backup_sqlite(tmp_path / "b.tar.gz", source=source, chroma_dir=chroma)
    assert not (tmp_path / "b.tar.gz").exists() and not list(tmp_path.glob(".backup-*"))


@pytest.mark.offline
def test_a_symbolic_link_in_the_vector_store_is_refused(tmp_path, monkeypatch):
    """Followed, a link would copy a file from anywhere into the archive. Creating a real link needs a privilege on Windows,
    so the check on the path is what the test replaces: the walk must ask it for every entry."""
    chroma = make_chroma(tmp_path / "chroma")
    (chroma / "link").write_bytes(b"stands for a link")
    real = os.path.islink
    monkeypatch.setattr(os.path, "islink", lambda p: os.path.basename(p) == "link" or real(p))
    with pytest.raises(BackupError, match="symbolic link"):
        backup.backup_sqlite(tmp_path / "b.tar.gz", source=make_db(tmp_path / "s.db"), chroma_dir=chroma)


# ----------------------------------------------------------------------------- which stores a backup names (never guessed)
@pytest.mark.offline
def test_a_chroma_server_is_refused_unless_the_backup_says_no_chroma(tmp_path, monkeypatch):
    monkeypatch.setenv("CHROMA_SERVER_URL", "http://chroma.invalid:8000")
    with pytest.raises(BackupError, match="Chroma server"):
        backup.resolve_sqlite_sources(source=tmp_path / "s.db", chroma_dir=None, no_chroma=False)
    assert backup.resolve_sqlite_sources(source=tmp_path / "s.db", chroma_dir=None, no_chroma=True)[1] is None


@pytest.mark.offline
def test_a_postgresql_install_is_refused_by_the_sqlite_backup_unless_the_file_is_named(tmp_path, monkeypatch):
    monkeypatch.setenv("DATABASE_URL", "postgresql://app@db.invalid:5432/app")
    with pytest.raises(BackupError, match="PostgreSQL"):
        backup.resolve_sqlite_sources(source=None, chroma_dir=None, no_chroma=True)
    with pytest.raises(BackupError, match="PostgreSQL"):          # vectors are in the database: naming a file is not enough
        backup.resolve_sqlite_sources(source=tmp_path / "old.db", chroma_dir=None, no_chroma=False)
    assert backup.resolve_sqlite_sources(source=tmp_path / "old.db", chroma_dir=None, no_chroma=True) == (
        tmp_path / "old.db", None)


@pytest.mark.offline
def test_defaults_follow_the_configuration_and_never_name_assistant_db(isolated_database, monkeypatch):
    source, chroma = backup.resolve_sqlite_sources(source=None, chroma_dir=None, no_chroma=True)
    assert source == Path(isolated_database) and chroma is None
    from app.rag import vectorstore
    assert backup.default_chroma_dir() == Path(vectorstore.CHROMA_DATA_PATH)


@pytest.mark.offline
def test_a_missing_vector_store_folder_is_refused_not_skipped(tmp_path):
    with pytest.raises(BackupError, match="no-chroma"):
        backup.resolve_sqlite_sources(source=tmp_path / "s.db", chroma_dir=tmp_path / "absent", no_chroma=False)

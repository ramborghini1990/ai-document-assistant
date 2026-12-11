"""Encrypt, wipe, decrypt, restore (ADR 0022): an encrypted backup of a SQLite install round-trips with every row, the vector
files and the append-only triggers of `review_events` and `erasure_ledger`; a tampered, truncated or wrongly keyed archive is
refused before the target is touched. The PostgreSQL archive is checked against the fake of `test_backup_postgres.py`; the real
server is `tests/storage_contract/test_live_backup_restore.py`. Offline; `isolated_database` is the database, never `assistant.db`."""
import contextlib
import sqlite3
import tarfile
from datetime import datetime, timezone
from pathlib import Path

import pytest

from app.storage import backup, backup_crypto, pg_backup
from app.storage.backup import BackupConfigError, BackupError
from app.storage.factory import build_sqlite_repositories
from app.storage.pg_backup import Launcher, PgTools, parse_url
from test_backup_postgres import DUMP, URL, FakePostgres

KEY = b"0123456789abcdef" * 3
OTHER_KEY = b"fedcba9876543210" * 3
MOMENT = datetime(2026, 12, 10, 9, 0, 0, tzinfo=timezone.utc)
SENTINEL = "PERSONAL-SENTINEL-Mario-Rossi-0042"
PAGES = [{"page_number": 1, "text": f"Autorizzazione di {SENTINEL} — scadenza 31/12/2027.", "is_scanned": False}]


def clock() -> datetime:
    return MOMENT


@contextlib.contextmanager
def opened(path: Path):
    """A connection that is committed and closed (a bare `with sqlite3.connect()` keeps the file open, and Windows cannot delete it)."""
    conn = sqlite3.connect(path)
    try:
        with conn:
            yield conn
    finally:
        conn.close()


def snapshot(path: Path) -> dict:
    """Every row of every table, to compare a database with its restored copy."""
    conn = sqlite3.connect(f"{Path(path).resolve().as_uri()}?mode=ro", uri=True)
    try:
        names = [r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type = 'table' AND name NOT LIKE 'sqlite_%'")]
        return {name: sorted(conn.execute(f'SELECT * FROM "{name}"').fetchall(), key=repr) for name in sorted(names)}
    finally:
        conn.close()


def seed(database: Path) -> dict:
    """Two tenants with a document each, one audit event and one erasure receipt each, written for the test."""
    repos = build_sqlite_repositories()
    ids = {}
    for tenant, user, name in (("tenant-a", "ana", "a.pdf"), ("tenant-b", "bea", "b.pdf")):
        repos.users.ensure(user, tenant_id=tenant)
        document = repos.documents.add(user, name, tenant_id=tenant)
        repos.documents.save_pages(document.document_id, PAGES, tenant_id=tenant)
        ids[tenant] = document.document_id
    with opened(database) as conn:
        for tenant, document_id in ids.items():
            conn.execute("INSERT INTO review_events (id, tenant_id, document_id, schema_name, field_name, new_json, reviewer_id, "
                         "reviewed_at) VALUES (?, ?, ?, 's', 'f', '\"v\"', 'ana', '2026-12-10T08:00:00+00:00')",
                         (f"ev-{tenant}", tenant, document_id))
            conn.execute("INSERT INTO erasure_ledger (id, tenant_id, subject_kind, alias, requested_by, erased_at, counts_json) "
                         "VALUES (?, ?, 'user', 'alias-1', 'admin', '2026-12-10T08:00:00+00:00', '{}')", (f"er-{tenant}", tenant))
    return ids


def vector_folder(folder: Path) -> Path:
    (folder / "seg").mkdir(parents=True)
    (folder / "chroma.sqlite3").write_bytes(f"vectors of {SENTINEL}".encode())
    (folder / "seg" / "data.bin").write_bytes(bytes(range(200)))
    return folder


def wipe(database: Path, chroma: Path) -> None:
    import shutil

    for leftover in database.parent.glob(database.name + "*"):
        leftover.unlink()
    shutil.rmtree(chroma)
    assert not database.exists() and not chroma.exists()


def flip(path: Path, offset: int) -> None:
    data = bytearray(path.read_bytes())
    data[offset] ^= 0x01
    path.write_bytes(bytes(data))


@pytest.fixture
def installation(isolated_database, tmp_path):
    database = Path(isolated_database)
    ids = seed(database)
    chroma = vector_folder(tmp_path / "chroma_data")
    before = snapshot(database)
    out = tmp_path / "backups" / backup.default_archive_name("sqlite", MOMENT, encrypted=True)
    info = backup.backup_sqlite(out, source=database, chroma_dir=chroma, clock=clock, key=KEY)
    return type("Installation", (), {"database": database, "ids": ids, "chroma": chroma, "before": before, "archive": out,
                                     "info": info, "tmp": tmp_path})


# ----------------------------------------------------------------------------- the round trip
@pytest.mark.offline
def test_the_archive_is_a_container_not_a_tar_and_holds_no_plaintext(installation):
    data = installation.archive.read_bytes()
    assert installation.archive.name == "sqlite-20261210T090000Z.tar.gz.enc"
    assert installation.info.encrypted is True and installation.info.kind == "sqlite"
    assert backup_crypto.is_encrypted(installation.archive) and not tarfile.is_tarfile(installation.archive)
    assert SENTINEL.encode() not in data and b"SQLite format" not in data and KEY not in data
    assert sorted(p.name for p in installation.archive.parent.iterdir()) == [installation.archive.name]    # no .part, no plaintext


@pytest.mark.offline
def test_encrypt_wipe_decrypt_restore_keeps_every_row_of_both_tenants_and_the_vector_files(installation):
    wipe(installation.database, installation.chroma)
    restored = backup.restore_sqlite(installation.archive, target=installation.database, chroma_dir=installation.chroma,
                                     clock=clock, key=KEY)
    assert restored.foreign_key_violations == 0 and restored.moved_aside == []
    assert snapshot(installation.database) == installation.before                  # every table of every tenant, as it was
    assert (installation.chroma / "chroma.sqlite3").read_bytes() == f"vectors of {SENTINEL}".encode()
    assert (installation.chroma / "seg" / "data.bin").read_bytes() == bytes(range(200))
    repos = build_sqlite_repositories()
    for tenant, other in (("tenant-a", "tenant-b"), ("tenant-b", "tenant-a")):
        assert repos.documents.get(installation.ids[tenant], tenant_id=tenant) is not None
        assert repos.documents.get(installation.ids[other], tenant_id=tenant) is None
    with opened(installation.database) as conn:
        assert conn.execute("PRAGMA integrity_check").fetchall() == [("ok",)]


@pytest.mark.offline
@pytest.mark.parametrize("statement", [
    "UPDATE review_events SET reviewer_id = 'x'", "DELETE FROM review_events",
    "UPDATE erasure_ledger SET alias = 'x'", "DELETE FROM erasure_ledger"])
def test_after_a_restore_review_events_and_erasure_ledger_are_still_append_only(installation, statement):
    wipe(installation.database, installation.chroma)
    backup.restore_sqlite(installation.archive, target=installation.database, chroma_dir=installation.chroma, clock=clock, key=KEY)
    with opened(installation.database) as conn:
        with pytest.raises(sqlite3.DatabaseError, match="append-only"):
            conn.execute(statement)
        assert conn.execute("SELECT count(*) FROM review_events").fetchone() == (2,)
        assert conn.execute("SELECT count(*) FROM erasure_ledger").fetchone() == (2,)


@pytest.mark.offline
def test_verify_authenticates_an_encrypted_archive_and_says_it_is_encrypted(installation):
    info = backup.verify_archive(installation.archive, "sqlite", key=KEY)
    assert (info.kind, info.encrypted, info.files) == ("sqlite", True, 3)
    assert backup.verify_archive(installation.archive, key=KEY).kind == "sqlite"


# ----------------------------------------------------------------------------- what is refused, and left untouched
@pytest.mark.offline
def test_a_tampered_archive_is_refused_and_an_existing_target_is_untouched(installation):
    flip(installation.archive, installation.archive.stat().st_size // 2)
    before = installation.database.read_bytes()
    work = installation.tmp / "scratch"
    work.mkdir()
    with pytest.raises(BackupError, match="altered"):
        backup.restore_sqlite(installation.archive, target=installation.database, chroma_dir=installation.chroma, force=True,
                              work_dir=work, clock=clock, key=KEY)
    assert installation.database.read_bytes() == before
    assert not list(installation.tmp.rglob("*before-restore*")) and not list(installation.tmp.rglob("*.restore-tmp"))
    assert (installation.chroma / "seg" / "data.bin").read_bytes() == bytes(range(200))
    assert list(work.iterdir()) == []                                              # the scratch copy was removed
    with pytest.raises(BackupError, match="altered"):
        backup.verify_archive(installation.archive, key=KEY)


@pytest.mark.offline
def test_a_truncated_archive_is_refused_before_any_restore(installation):
    data = installation.archive.read_bytes()
    for length in (len(data) - 1, len(data) - 16, len(data) // 2, backup_crypto.HEADER_LEN + 5):
        installation.archive.write_bytes(data[:length])
        target = installation.tmp / f"t{length}.db"
        with pytest.raises(BackupError):
            backup.restore_sqlite(installation.archive, target=target, chroma_dir=None, skip_chroma=True, clock=clock, key=KEY)
        assert not target.exists()


@pytest.mark.offline
def test_the_wrong_key_is_refused_and_changes_nothing(installation):
    before = installation.database.read_bytes()
    with pytest.raises(BackupError, match="another key"):
        backup.restore_sqlite(installation.archive, target=installation.database, chroma_dir=installation.chroma, force=True,
                              clock=clock, key=OTHER_KEY)
    assert installation.database.read_bytes() == before
    assert not list(installation.tmp.rglob("*before-restore*"))


@pytest.mark.offline
def test_an_encrypted_archive_without_a_key_is_a_configuration_error_and_changes_nothing(installation):
    before = installation.database.read_bytes()
    with pytest.raises(BackupConfigError, match="BACKUP_ENCRYPTION_KEY"):
        backup.restore_sqlite(installation.archive, target=installation.database, chroma_dir=installation.chroma, force=True,
                              clock=clock)
    with pytest.raises(BackupConfigError, match="BACKUP_ENCRYPTION_KEY"):
        backup.verify_archive(installation.archive)
    assert installation.database.read_bytes() == before


@pytest.mark.offline
def test_a_plain_archive_is_refused_while_a_key_is_configured_unless_allowed(isolated_database, tmp_path):
    seed(Path(isolated_database))
    plain = tmp_path / "plain.tar.gz"
    backup.backup_sqlite(plain, source=Path(isolated_database), chroma_dir=None, clock=clock)
    assert backup.verify_archive(plain).encrypted is False                          # no key: as in ADR 0019
    with pytest.raises(BackupError, match="--allow-unencrypted"):
        backup.verify_archive(plain, key=KEY)
    target = tmp_path / "restored.db"
    with pytest.raises(BackupError, match="--allow-unencrypted"):
        backup.restore_sqlite(plain, target=target, chroma_dir=None, clock=clock, key=KEY)
    assert not target.exists()
    assert backup.verify_archive(plain, key=KEY, allow_unencrypted=True).encrypted is False
    backup.restore_sqlite(plain, target=target, chroma_dir=None, clock=clock, key=KEY, allow_unencrypted=True)
    assert target.exists()


@pytest.mark.offline
def test_a_file_that_is_neither_an_archive_nor_a_container_is_refused_with_or_without_a_key(tmp_path):
    junk = tmp_path / "junk.enc"
    junk.write_bytes(b"not an archive at all" * 10)
    for key in (None, KEY):
        with pytest.raises(BackupError):
            backup.verify_archive(junk, key=key, allow_unencrypted=True)


@pytest.mark.offline
def test_scratch_folders_are_removed_after_a_success_and_after_a_refusal(installation):
    work = installation.tmp / "scratch"
    work.mkdir()
    with backup.extracted_archive(installation.archive, "sqlite", work, key=KEY) as ok:
        assert ok.path(backup.SQLITE_MEMBER).is_file() and any(work.iterdir())
    assert list(work.iterdir()) == []
    with pytest.raises(BackupError):
        with backup.extracted_archive(installation.archive, "sqlite", work, key=OTHER_KEY):
            pass
    assert list(work.iterdir()) == []


@pytest.mark.offline
def test_the_name_of_an_encrypted_archive_carries_the_suffix_and_a_plain_one_does_not():
    assert backup.default_archive_name("sqlite", MOMENT) == "sqlite-20261210T090000Z.tar.gz"
    assert backup.default_archive_name("postgres", MOMENT, encrypted=True) == "postgres-20261210T090000Z.tar.gz.enc"


@pytest.mark.offline
def test_a_backup_whose_source_changes_leaves_no_encrypted_file_behind(tmp_path, monkeypatch):
    source = tmp_path / "s.db"
    with opened(source) as conn:
        conn.execute("CREATE TABLE t (x)")
    chroma = tmp_path / "chroma"
    chroma.mkdir()
    (chroma / "f").write_bytes(b"v")
    real = backup._copy_database

    def copy_then_change(src, dst):
        real(src, dst)
        (chroma / "f").write_bytes(b"changed while it was copied")

    monkeypatch.setattr(backup, "_copy_database", copy_then_change)
    out = tmp_path / "out" / "b.tar.gz.enc"
    with pytest.raises(BackupError, match="changed while it was copied"):
        backup.backup_sqlite(out, source=source, chroma_dir=chroma, clock=clock, key=KEY)
    assert not out.exists() and not list(out.parent.glob("*"))


# ----------------------------------------------------------------------------- the PostgreSQL archive, against the fake
@pytest.fixture
def fake() -> FakePostgres:
    return FakePostgres()


@pytest.fixture
def pg(fake) -> PgTools:
    return PgTools(parse_url(URL), Launcher(), fake)


@pytest.mark.offline
def test_a_postgres_backup_is_encrypted_and_restores_the_decrypted_dump(fake, pg, tmp_path):
    out = tmp_path / "pg.tar.gz.enc"
    info = pg_backup.backup_postgres(out, pg, clock=clock, key=KEY)
    assert info.encrypted and backup_crypto.is_encrypted(out) and DUMP not in out.read_bytes()
    assert backup.verify_archive(out, "postgres", key=KEY).files == 1
    pg_backup.restore_postgres(out, pg, target_database="restore_test", create_target=True, replace=False, key=KEY)
    (restore,) = fake.tools("pg_restore")
    assert restore["stdin"] == DUMP


@pytest.mark.offline
def test_a_tampered_or_wrongly_keyed_postgres_archive_is_refused_before_any_program_runs(fake, pg, tmp_path):
    out = tmp_path / "pg.tar.gz.enc"
    pg_backup.backup_postgres(out, pg, clock=clock, key=KEY)
    calls = len(fake.calls)
    with pytest.raises(BackupError, match="another key"):
        pg_backup.restore_postgres(out, pg, target_database="t", create_target=True, replace=False, key=OTHER_KEY)
    with pytest.raises(BackupConfigError):
        pg_backup.restore_postgres(out, pg, target_database="t", create_target=True, replace=False)
    flip(out, out.stat().st_size - 1)
    with pytest.raises(BackupError, match="altered"):
        pg_backup.restore_postgres(out, pg, target_database="t", create_target=True, replace=False, key=KEY)
    assert len(fake.calls) == calls                                                # not even psql was started

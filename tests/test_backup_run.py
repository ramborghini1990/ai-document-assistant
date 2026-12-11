"""The scheduler entry point (ADR 0022): `run` takes a backup, verifies it, copies it off the host, prunes, and writes a success
marker only when every step passed. Offline: real archives on scratch folders, fakes for the off-host copy and (for PostgreSQL)
the client programs."""
import logging
import os
import sqlite3
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from app.storage import backup, backup_cli, backup_crypto, backup_run, pg_backup
from app.storage.backup import BackupConfigError, BackupError
from test_backup_postgres import DUMP, URL, FakePostgres
from test_backup_retention import KEY, NOW, OTHER_KEY, ago, make_archive

OLD_MARKER = "2026-12-01T00:00:00.000000+00:00"


def fixed_clock():
    return NOW


def writer(tmp_path: Path, key=KEY, kind="sqlite", calls=None):
    """A backup step that writes a real small archive (what `backup_sqlite` would), noting that it ran."""
    source = tmp_path / "step-source.bin"
    source.write_bytes(os.urandom(80))
    member = {"sqlite": "sqlite/database.db", "postgres": "postgres/dump.pgc"}[kind]

    def step(destination: Path):
        if calls is not None:
            calls.append("backup")
        return backup.write_archive(destination, kind, {member: source}, {}, fixed_clock, key=key)
    return step


def run(folder: Path, step, *, key=KEY, days=None, count=2, remote=None, offsite=None, allow_unencrypted=False, kind="sqlite"):
    return backup_run.run_scheduled(kind=kind, output_dir=folder, backup_step=step, key=key, days=days, count=count, remote=remote,
                                    offsite=offsite, allow_unencrypted=allow_unencrypted, clock=fixed_clock)


def steps(caplog) -> list:
    return [record.getMessage().split()[1].split("=")[1] + ":" + record.getMessage().split()[2].split("=")[1]
            for record in caplog.records if record.getMessage().startswith("run_step ")]


# ----------------------------------------------------------------------------- the happy path
@pytest.mark.offline
def test_run_takes_a_backup_verifies_it_copies_it_off_the_host_prunes_and_writes_the_marker(tmp_path, caplog):
    folder = tmp_path / "backups"
    old = [make_archive(folder, "sqlite", d, KEY) for d in (3, 4)]
    sent = []
    caplog.set_level(logging.INFO, logger="app")
    result = run(folder, writer(tmp_path), offsite=sent.append, remote="pilot:archives", count=2)
    assert result.archive == folder / "sqlite-20261211T120000Z.tar.gz.enc" and result.archive.exists()
    assert sent == [result.archive]
    assert result.pruned == [old[1]] and not old[1].exists() and old[0].exists()
    assert steps(caplog) == ["backup:ok", "verify:ok", "offsite:ok", "retention:ok", "marker:ok"]
    marker = folder / ".last-success-sqlite"
    assert datetime.fromisoformat(marker.read_text().strip()) == NOW
    assert not (folder / backup_run.LOCK_NAME).exists()


@pytest.mark.offline
def test_retention_and_offsite_are_skipped_with_a_note_when_not_configured(tmp_path, caplog):
    caplog.set_level(logging.INFO, logger="app")
    result = run(tmp_path / "backups", writer(tmp_path), count=None, days=None)
    assert result.pruned == [] and result.archive.exists()
    assert steps(caplog) == ["backup:ok", "verify:ok", "offsite:skipped", "retention:skipped", "marker:ok"]


# ----------------------------------------------------------------------------- what stops it
@pytest.mark.offline
def test_a_new_archive_that_does_not_verify_skips_the_copy_and_the_pruning_and_writes_no_marker(tmp_path):
    folder = tmp_path / "backups"
    old = make_archive(folder, "sqlite", 9, KEY)
    marker = folder / ".last-success-sqlite"
    marker.write_text(OLD_MARKER)
    sent = []

    def broken(destination: Path):
        destination.write_bytes(b"not an archive")
        return backup.ArchiveInfo(destination, "sqlite", "", 0, 14, False)

    with pytest.raises(BackupError, match="did not verify"):
        run(folder, broken, offsite=sent.append, remote="pilot:archives", count=1)
    assert sent == [] and old.exists()                              # nothing was copied, nothing was pruned
    assert (folder / "sqlite-20261211T120000Z.tar.gz.enc").exists()   # the new file is kept for inspection
    assert marker.read_text() == OLD_MARKER and not (folder / backup_run.LOCK_NAME).exists()


@pytest.mark.offline
def test_a_failed_backup_step_writes_no_marker_and_releases_the_lock(tmp_path):
    folder = tmp_path / "backups"

    def failing(destination: Path):
        raise BackupError("the vector store changed while it was copied")

    with pytest.raises(BackupError, match="vector store"):
        run(folder, failing)
    assert not (folder / ".last-success-sqlite").exists() and not (folder / backup_run.LOCK_NAME).exists()


@pytest.mark.offline
def test_a_failed_copy_off_the_host_still_prunes_and_fails_the_run_without_a_marker(tmp_path, caplog):
    folder = tmp_path / "backups"
    old = [make_archive(folder, "sqlite", d, KEY) for d in (3, 4)]

    def down(archive: Path):
        raise BackupError("rclone failed (exit 5)")

    caplog.set_level(logging.INFO, logger="app")
    with pytest.raises(BackupError, match="offsite") as caught:
        run(folder, writer(tmp_path), offsite=down, remote="pilot:archives", count=1)
    assert not old[0].exists() and not old[1].exists()              # the disk does not fill up because the remote is down
    assert "retention" not in str(caught.value)
    assert not (folder / ".last-success-sqlite").exists()
    assert steps(caplog)[:4] == ["backup:ok", "verify:ok", "offsite:failed", "retention:ok"]


@pytest.mark.offline
def test_a_failed_pruning_still_copies_off_the_host_and_fails_the_run(tmp_path, monkeypatch):
    folder = tmp_path / "backups"
    make_archive(folder, "sqlite", 3, KEY)
    sent = []
    real_unlink = Path.unlink

    def unlink(self, *args, **kwargs):
        if self.name.startswith("sqlite-") and self.name != "sqlite-20261211T120000Z.tar.gz.enc":
            raise PermissionError("in use")
        return real_unlink(self, *args, **kwargs)

    monkeypatch.setattr(Path, "unlink", unlink)
    with pytest.raises(BackupError, match="retention"):
        run(folder, writer(tmp_path), offsite=sent.append, remote="pilot:archives", count=1)
    assert len(sent) == 1 and not (folder / ".last-success-sqlite").exists()


@pytest.mark.offline
def test_a_second_run_while_the_lock_exists_is_refused_and_leaves_the_lock_alone(tmp_path):
    folder = tmp_path / "backups"
    folder.mkdir()
    lock = folder / backup_run.LOCK_NAME
    lock.write_text("someone else")
    calls = []
    with pytest.raises(BackupError, match=backup_run.LOCK_NAME):
        run(folder, writer(tmp_path, calls=calls))
    assert calls == [] and lock.read_text() == "someone else"


@pytest.mark.offline
def test_the_lock_is_released_after_success_and_the_next_run_can_start(tmp_path):
    folder = tmp_path / "backups"
    run(folder, writer(tmp_path))
    assert not (folder / backup_run.LOCK_NAME).exists()
    later = backup_run.run_scheduled(kind="sqlite", output_dir=folder, backup_step=writer(tmp_path), key=KEY, days=None, count=5,
                                     remote=None, clock=lambda: NOW + timedelta(days=1))
    assert later.archive.name == "sqlite-20261212T120000Z.tar.gz.enc"


@pytest.mark.offline
def test_run_needs_a_key_unless_plain_archives_are_allowed_and_never_sends_a_plain_one_off_the_host(tmp_path):
    folder = tmp_path / "backups"
    calls = []
    with pytest.raises(BackupConfigError, match="BACKUP_ENCRYPTION_KEY"):
        run(folder, writer(tmp_path, key=None, calls=calls), key=None)
    assert calls == [] and not folder.exists()
    with pytest.raises(BackupConfigError, match="encrypted"):
        run(folder, writer(tmp_path, key=None, calls=calls), key=None, allow_unencrypted=True, remote="pilot:archives",
            offsite=lambda p: None)
    assert calls == [] and not folder.exists()
    result = run(folder, writer(tmp_path, key=None), key=None, allow_unencrypted=True)
    assert result.archive.name == "sqlite-20261211T120000Z.tar.gz" and not backup_crypto.is_encrypted(result.archive)


@pytest.mark.offline
def test_a_remote_without_a_copy_function_is_a_configuration_error(tmp_path):
    with pytest.raises(BackupConfigError, match="off-host"):
        run(tmp_path / "backups", writer(tmp_path), remote="pilot:archives", offsite=None)


@pytest.mark.offline
def test_retention_verifies_with_the_key_of_the_run(tmp_path):
    folder = tmp_path / "backups"
    foreign = make_archive(folder, "sqlite", 9, OTHER_KEY)           # made with another key: cannot be verified, never deleted
    result = run(folder, writer(tmp_path), count=1)
    assert foreign.exists() and result.archive.exists() and result.unverified == [foreign]


# ----------------------------------------------------------------------------- the commands
@pytest.fixture
def clock_state(monkeypatch):
    state = {"now": NOW}
    monkeypatch.setattr(backup_cli, "system_clock", lambda: state["now"])
    return state


@pytest.fixture
def installation(tmp_path, monkeypatch):
    path = tmp_path / "source.db"
    conn = sqlite3.connect(path)
    try:
        with conn:
            conn.execute("CREATE TABLE t (v TEXT)")
            conn.execute("INSERT INTO t VALUES ('one')")
    finally:
        conn.close()
    monkeypatch.setenv("ASSISTANT_DB_PATH", str(path))
    monkeypatch.setenv("BACKUP_ENCRYPTION_KEY", KEY.decode())
    monkeypatch.setenv("BACKUP_RETENTION_COUNT", "2")
    return path


@pytest.mark.offline
def test_the_sqlite_run_command_backs_up_prunes_and_marks_each_day(installation, tmp_path, clock_state):
    folder = tmp_path / "backups"
    for day in range(4):
        clock_state["now"] = NOW + timedelta(days=day)
        assert backup_cli.main(["sqlite", "run", "--output-dir", str(folder), "--no-chroma"]) == 0
    archives = sorted(p.name for p in folder.glob("sqlite-*"))
    assert archives == ["sqlite-20261213T120000Z.tar.gz.enc", "sqlite-20261214T120000Z.tar.gz.enc"]      # the newest two
    assert datetime.fromisoformat((folder / ".last-success-sqlite").read_text().strip()) == NOW + timedelta(days=3)
    assert backup_cli.main(["sqlite", "verify", str(folder / archives[-1])]) == 0


@pytest.mark.offline
def test_the_run_command_exit_codes(installation, tmp_path, clock_state, monkeypatch, caplog):
    folder = tmp_path / "backups"
    monkeypatch.delenv("BACKUP_ENCRYPTION_KEY")
    assert backup_cli.main(["sqlite", "run", "--output-dir", str(folder), "--no-chroma"]) == 2        # no key: it will not start
    assert not folder.exists()
    assert backup_cli.main(["sqlite", "run", "--output-dir", str(folder), "--no-chroma", "--allow-unencrypted"]) == 0
    (plain,) = folder.glob("sqlite-*.tar.gz")
    monkeypatch.setenv("BACKUP_ENCRYPTION_KEY", KEY.decode())
    clock_state["now"] = NOW + timedelta(days=1)
    (folder / backup_run.LOCK_NAME).write_text("stale")
    assert backup_cli.main(["sqlite", "run", "--output-dir", str(folder), "--no-chroma"]) == 1        # refused: a lock
    (folder / backup_run.LOCK_NAME).unlink()
    monkeypatch.setenv("BACKUP_RETENTION_COUNT", "0")
    assert backup_cli.main(["sqlite", "run", "--output-dir", str(folder), "--no-chroma"]) == 2        # a zero is an error
    assert plain.exists() and len(list(folder.glob("sqlite-*"))) == 1
    assert KEY.decode() not in caplog.text


@pytest.mark.offline
def test_the_postgres_run_command_with_the_fake_client_programs(tmp_path, monkeypatch, clock_state, caplog):
    fake = FakePostgres()
    monkeypatch.setenv("BACKUP_DATABASE_URL", URL)
    monkeypatch.setenv("BACKUP_ENCRYPTION_KEY", KEY.decode())
    monkeypatch.setenv("BACKUP_RETENTION_COUNT", "1")
    monkeypatch.setattr(pg_backup, "run_process", fake)
    folder = tmp_path / "backups"
    caplog.set_level(logging.INFO, logger="app")
    for day in range(2):
        clock_state["now"] = NOW + timedelta(days=day)
        assert backup_cli.main(["postgres", "run", "--output-dir", str(folder)]) == 0
    (kept,) = list(folder.glob("postgres-*"))
    assert kept.name == "postgres-20261212T120000Z.tar.gz.enc" and DUMP not in kept.read_bytes()
    assert (folder / ".last-success-postgres").exists()
    for secret in ("s3cret", "s3cret%2Fpass", KEY.decode()):
        assert secret not in caplog.text


@pytest.mark.offline
def test_run_log_lines_name_the_step_and_never_a_value(installation, tmp_path, clock_state, caplog):
    caplog.set_level(logging.DEBUG, logger="app")
    assert backup_cli.main(["sqlite", "run", "--output-dir", str(tmp_path / "backups"), "--no-chroma"]) == 0
    text = caplog.text
    assert "run_step step=backup status=ok" in text and "run_step step=marker status=ok" in text
    assert KEY.decode() not in text and KEY[:20].decode() not in text

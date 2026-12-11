"""The optional off-host copy (ADR 0022): `rclone copyto` of an encrypted archive, a size check, and nothing else. Offline, against a
fake `rclone`: that a real remote accepts the commands is NOT proven here (no rclone is installed on the test host)."""
import json
import logging
import os
import subprocess
from pathlib import Path
from typing import List, Mapping, Sequence

import pytest

from app.storage import backup, backup_cli, backup_offsite
from app.storage.backup import BackupConfigError, BackupError
from app.storage.backup_offsite import Completed
from test_backup_retention import KEY, NOW, make_archive

FORBIDDEN = ("delete", "deletefile", "sync", "purge", "move", "moveto", "rmdir", "rmdirs", "cleanup", "dedupe", "bisync", "mount")
REMOTE = "pilot:archives/daily"


class FakeRclone:
    """Records every call and answers like a remote that stores what it is given."""

    def __init__(self, listed_size=None, copy_code=0, list_body=None, list_code=0, available=True) -> None:
        self.calls: List[dict] = []
        self.listed_size = listed_size
        self.copy_code = copy_code
        self.list_body = list_body
        self.list_code = list_code
        self.available = available
        self.sizes = {}

    def __call__(self, argv: Sequence[str], env: Mapping[str, str]) -> Completed:
        self.calls.append({"argv": list(argv), "env": dict(env)})
        command = argv[1]
        if command == "version":
            return Completed(0 if self.available else 127, b"rclone v1.68\n", "")
        if command == "copyto":
            if self.copy_code == 0:
                self.sizes[argv[-1]] = Path(argv[-2]).stat().st_size
            return Completed(self.copy_code, b"", "Failed to copy: SECRET-LOOKING-DETAIL" if self.copy_code else "")
        if command == "lsjson":
            if self.list_body is not None:
                return Completed(self.list_code, self.list_body, "")
            size = self.listed_size if self.listed_size is not None else self.sizes.get(argv[-1])
            body = [] if size is None else [{"Path": Path(argv[-1]).name, "Name": Path(argv[-1]).name, "Size": size, "IsDir": False}]
            return Completed(self.list_code, json.dumps(body).encode(), "")
        raise AssertionError(f"unexpected rclone command {argv}")

    def commands(self) -> List[str]:
        return [call["argv"][1] for call in self.calls]


@pytest.fixture
def archive(tmp_path) -> Path:
    return make_archive(tmp_path / "backups", "sqlite", 0, KEY)


# ----------------------------------------------------------------------------- what is run
@pytest.mark.offline
def test_the_archive_is_copied_with_copyto_and_its_size_is_checked_on_the_remote(archive):
    fake = FakeRclone()
    backup_offsite.push(archive, REMOTE, runner=fake, environ={"PATH": "/bin"})
    copy, listing = fake.calls
    assert copy["argv"] == ["rclone", "copyto", "--immutable", str(archive), f"{REMOTE}/{archive.name}"]
    assert listing["argv"] == ["rclone", "lsjson", f"{REMOTE}/{archive.name}"]


@pytest.mark.offline
def test_only_copyto_and_lsjson_are_ever_called_never_anything_that_changes_or_removes_what_is_on_the_remote(archive, tmp_path):
    fake = FakeRclone()
    backup_offsite.push(archive, REMOTE, runner=fake, environ={})
    backup_offsite.make_offsite(REMOTE, runner=fake, environ={})(make_archive(tmp_path / "backups", "sqlite", 1, KEY))
    assert set(fake.commands()) <= {"version", "copyto", "lsjson"}
    for call in fake.calls:
        assert not set(call["argv"]) & set(FORBIDDEN) and "--delete-after" not in call["argv"]
    assert backup_offsite.ALLOWED_COMMANDS == ("copyto", "lsjson", "version")


@pytest.mark.offline
def test_the_destination_is_built_from_the_remote_and_the_archive_name():
    assert backup_offsite.destination_for("pilot:archives", "a.enc") == "pilot:archives/a.enc"
    assert backup_offsite.destination_for("pilot:archives/", "a.enc") == "pilot:archives/a.enc"
    assert backup_offsite.destination_for("pilot:", "a.enc") == "pilot:a.enc"


# ----------------------------------------------------------------------------- what is refused
@pytest.mark.offline
def test_an_unencrypted_archive_is_never_sent(tmp_path):
    plain = make_archive(tmp_path / "backups", "sqlite", 0, None)
    fake = FakeRclone()
    with pytest.raises(BackupError, match="encrypted"):
        backup_offsite.push(plain, REMOTE, runner=fake, environ={})
    assert fake.calls == []
    with pytest.raises(BackupError, match="encrypted"):
        backup_offsite.push(tmp_path / "does-not-exist.tar.gz.enc", REMOTE, runner=fake, environ={})
    assert fake.calls == []


@pytest.mark.offline
def test_a_size_that_differs_on_the_remote_or_a_missing_file_fails_and_keeps_the_local_archive(archive):
    for fake in (FakeRclone(listed_size=archive.stat().st_size - 1), FakeRclone(listed_size=archive.stat().st_size + 1),
                 FakeRclone(list_body=b"[]"), FakeRclone(list_body=b"not json"), FakeRclone(list_body=b'{"Size": 1}'),
                 FakeRclone(list_body=b'[{"Size": 1, "IsDir": false}, {"Size": 2, "IsDir": false}]'),
                 FakeRclone(list_code=3, list_body=b"")):
        with pytest.raises(BackupError, match="remote"):
            backup_offsite.push(archive, REMOTE, runner=fake, environ={})
        assert archive.exists()


@pytest.mark.offline
def test_a_failed_copy_fails_without_quoting_what_rclone_said(archive, caplog):
    caplog.set_level(logging.INFO, logger="app")
    fake = FakeRclone(copy_code=5)
    with pytest.raises(BackupError, match=r"copyto failed \(exit 5\)") as caught:
        backup_offsite.push(archive, REMOTE, runner=fake, environ={})
    assert "SECRET-LOOKING-DETAIL" not in str(caught.value) and "SECRET-LOOKING-DETAIL" not in caplog.text
    assert fake.commands() == ["copyto"] and archive.exists()                 # no listing after a failed copy


@pytest.mark.offline
def test_rclone_messages_are_logged_at_debug_only(archive, caplog):
    caplog.set_level(logging.DEBUG, logger="app")
    with pytest.raises(BackupError):
        backup_offsite.push(archive, REMOTE, runner=FakeRclone(copy_code=5), environ={})
    assert "SECRET-LOOKING-DETAIL" in caplog.text
    assert all(r.levelno == logging.DEBUG for r in caplog.records if "SECRET-LOOKING-DETAIL" in r.getMessage())


# ----------------------------------------------------------------------------- secrets
@pytest.mark.offline
def test_rclone_gets_its_own_credentials_and_none_of_the_applications_or_the_backups(archive):
    environ = {"PATH": "/usr/bin", "HOME": "/root", "RCLONE_CONFIG": "/root/rclone.conf", "RCLONE_CONFIG_PILOT_TYPE": "s3",
               "AWS_SECRET_ACCESS_KEY": "aws-secret", "HTTPS_PROXY": "http://proxy:3128",
               "BACKUP_ENCRYPTION_KEY": KEY.decode(), "BACKUP_ENCRYPTION_KEY_FILE": "/root/backup.key",
               "BACKUP_DATABASE_URL": "postgresql://admin:pw@db/app", "DATABASE_URL": "postgresql://app:pw@db/app",
               "PGPASSWORD": "pw", "PGUSER": "admin", "ERASURE_KEY": "e" * 40, "GEMINI_API_KEY": "g", "AUTH_JWT_KEY": "j",
               "SMTP_PASSWORD": "s", "TWILIO_AUTH_TOKEN": "t", "POSTGRES_PASSWORD": "p", "TEST_DATABASE_URL": "postgresql://postgres:pw@h/db"}
    fake = FakeRclone()
    backup_offsite.push(archive, REMOTE, runner=fake, environ=environ)
    for call in fake.calls:
        env = call["env"]
        assert {"PATH", "HOME", "RCLONE_CONFIG", "RCLONE_CONFIG_PILOT_TYPE", "AWS_SECRET_ACCESS_KEY", "HTTPS_PROXY"} <= set(env)
        for name in ("BACKUP_ENCRYPTION_KEY", "BACKUP_ENCRYPTION_KEY_FILE", "BACKUP_DATABASE_URL", "DATABASE_URL", "PGPASSWORD",
                     "PGUSER", "ERASURE_KEY", "GEMINI_API_KEY", "AUTH_JWT_KEY", "SMTP_PASSWORD", "TWILIO_AUTH_TOKEN",
                     "POSTGRES_PASSWORD", "TEST_DATABASE_URL"):
            assert name not in env
        assert KEY.decode() not in " ".join(call["argv"])


@pytest.mark.offline
def test_a_missing_rclone_is_a_configuration_error(archive, monkeypatch):
    def not_found(*args, **kwargs):
        raise FileNotFoundError("rclone")

    monkeypatch.setattr(subprocess, "run", not_found)
    with pytest.raises(BackupConfigError, match="rclone"):
        backup_offsite.push(archive, REMOTE, environ={})
    with pytest.raises(BackupConfigError, match="rclone"):
        backup_offsite.make_offsite(REMOTE, environ={})


@pytest.mark.offline
def test_make_offsite_checks_that_rclone_runs_before_any_backup_is_taken():
    with pytest.raises(BackupConfigError, match="rclone"):
        backup_offsite.make_offsite(REMOTE, runner=FakeRclone(available=False), environ={})


# ----------------------------------------------------------------------------- inside a run
@pytest.fixture
def installation(tmp_path, monkeypatch):
    import sqlite3

    path = tmp_path / "source.db"
    conn = sqlite3.connect(path)
    try:
        with conn:
            conn.execute("CREATE TABLE t (v TEXT)")
    finally:
        conn.close()
    monkeypatch.setenv("ASSISTANT_DB_PATH", str(path))
    monkeypatch.setenv("BACKUP_ENCRYPTION_KEY", KEY.decode())
    monkeypatch.setattr(backup_cli, "system_clock", lambda: NOW)
    return path


@pytest.mark.offline
def test_the_run_command_copies_the_new_archive_and_a_failing_remote_fails_the_run(installation, tmp_path, monkeypatch):
    fake = FakeRclone()
    monkeypatch.setattr(backup_offsite, "run_rclone", fake)
    monkeypatch.setenv("BACKUP_OFFSITE_REMOTE", REMOTE)
    folder = tmp_path / "backups"
    assert backup_cli.main(["sqlite", "run", "--output-dir", str(folder), "--no-chroma"]) == 0
    (archive,) = list(folder.glob("sqlite-*.enc"))
    assert [c["argv"][1] for c in fake.calls] == ["version", "copyto", "lsjson"]
    assert fake.calls[1]["argv"][-2:] == [str(archive), f"{REMOTE}/{archive.name}"]
    assert (folder / ".last-success-sqlite").exists()

    (folder / ".last-success-sqlite").unlink()
    monkeypatch.setattr(backup_cli, "system_clock", lambda: NOW.replace(hour=13))
    monkeypatch.setattr(backup_offsite, "run_rclone", FakeRclone(copy_code=5))
    assert backup_cli.main(["sqlite", "run", "--output-dir", str(folder), "--no-chroma"]) == 1
    assert not (folder / ".last-success-sqlite").exists() and len(list(folder.glob("sqlite-*.enc"))) == 2   # kept locally


@pytest.mark.offline
def test_the_run_command_stops_before_the_backup_when_rclone_is_missing_or_there_is_no_key(installation, tmp_path, monkeypatch):
    folder = tmp_path / "backups"
    monkeypatch.setenv("BACKUP_OFFSITE_REMOTE", REMOTE)
    monkeypatch.setattr(backup_offsite, "run_rclone", FakeRclone(available=False))
    assert backup_cli.main(["sqlite", "run", "--output-dir", str(folder), "--no-chroma"]) == 2
    assert not folder.exists()
    monkeypatch.setattr(backup_offsite, "run_rclone", FakeRclone())
    monkeypatch.delenv("BACKUP_ENCRYPTION_KEY")
    assert backup_cli.main(["sqlite", "run", "--output-dir", str(folder), "--no-chroma", "--allow-unencrypted"]) == 2
    assert not folder.exists()
    monkeypatch.setenv("BACKUP_OFFSITE_REMOTE", "D:\\nas")                    # a drive letter, not a remote
    assert backup_cli.main(["sqlite", "run", "--output-dir", str(folder), "--no-chroma"]) == 2


@pytest.mark.offline
def test_the_postgres_run_command_copies_off_the_host_too(tmp_path, monkeypatch):
    from app.storage import pg_backup
    from test_backup_postgres import URL, FakePostgres

    monkeypatch.setenv("BACKUP_DATABASE_URL", URL)
    monkeypatch.setenv("BACKUP_ENCRYPTION_KEY", KEY.decode())
    monkeypatch.setenv("BACKUP_OFFSITE_REMOTE", REMOTE)
    monkeypatch.setattr(pg_backup, "run_process", FakePostgres())
    fake = FakeRclone()
    monkeypatch.setattr(backup_offsite, "run_rclone", fake)
    folder = tmp_path / "backups"
    assert backup_cli.main(["postgres", "run", "--output-dir", str(folder)]) == 0
    assert fake.commands() == ["version", "copyto", "lsjson"] and os.path.exists(fake.calls[1]["argv"][-2])

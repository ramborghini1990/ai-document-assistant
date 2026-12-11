"""The command line of encrypted backups (ADR 0022): the key from the environment or a file, the plain-archive refusal and its
`--allow-unencrypted`, exit codes, and the refusal to start when `.env` holds a secret that compose would hand to the application
containers. Offline; the PostgreSQL commands run against the fake of `test_backup_postgres.py`."""
import logging
import sqlite3
from pathlib import Path

import pytest

from app.storage import backup_cli, backup_crypto, pg_backup
from test_backup_postgres import DUMP, URL, FakePostgres

KEY = "k3y-" + "0123456789abcdef" * 3
OTHER_KEY = "0th3r-" + "fedcba9876543210" * 3


def make_database(path: Path) -> Path:
    conn = sqlite3.connect(path)
    try:
        with conn:
            conn.execute("CREATE TABLE t (v TEXT)")
            conn.executemany("INSERT INTO t VALUES (?)", [(f"row{i}",) for i in range(5)])
    finally:
        conn.close()
    return path


def rows(path: Path):
    conn = sqlite3.connect(path)
    try:
        return conn.execute("SELECT v FROM t ORDER BY v").fetchall()
    finally:
        conn.close()


@pytest.fixture
def source(tmp_path, monkeypatch):
    path = make_database(tmp_path / "source.db")
    monkeypatch.setenv("ASSISTANT_DB_PATH", str(path))
    return path


def backup_to(out: Path) -> Path:
    assert backup_cli.main(["sqlite", "backup", "--output-dir", str(out), "--no-chroma"]) == 0
    (archive,) = list(out.iterdir())
    return archive


# ----------------------------------------------------------------------------- writing
@pytest.mark.offline
def test_a_backup_with_a_key_is_encrypted_verifies_and_restores(source, tmp_path, monkeypatch, caplog):
    monkeypatch.setenv("BACKUP_ENCRYPTION_KEY", KEY)
    caplog.set_level(logging.INFO, logger="app")
    archive = backup_to(tmp_path / "backups")
    assert archive.name.endswith(".tar.gz.enc") and backup_crypto.is_encrypted(archive)
    assert backup_cli.main(["sqlite", "verify", str(archive)]) == 0
    assert "encrypted=True" in caplog.text
    target = tmp_path / "restored.db"
    assert backup_cli.main(["sqlite", "restore", str(archive), "--target", str(target), "--no-chroma"]) == 0
    assert rows(target) == rows(source)
    assert KEY not in caplog.text


@pytest.mark.offline
def test_a_backup_without_a_key_stays_plain_and_says_so(source, tmp_path, caplog):
    caplog.set_level(logging.WARNING, logger="app")
    archive = backup_to(tmp_path / "backups")
    assert archive.name.endswith(".tar.gz") and not backup_crypto.is_encrypted(archive)
    assert "backup_unencrypted" in caplog.text


@pytest.mark.offline
def test_the_key_can_come_from_a_file(source, tmp_path, monkeypatch):
    key_file = tmp_path / "backup.key"
    key_file.write_text(KEY + "\n", encoding="utf-8")
    monkeypatch.setenv("BACKUP_ENCRYPTION_KEY_FILE", str(key_file))
    archive = backup_to(tmp_path / "backups")
    assert backup_crypto.is_encrypted(archive)
    monkeypatch.delenv("BACKUP_ENCRYPTION_KEY_FILE")
    monkeypatch.setenv("BACKUP_ENCRYPTION_KEY", KEY)                                  # the same key, the other way to give it
    assert backup_cli.main(["sqlite", "verify", str(archive)]) == 0


@pytest.mark.offline
@pytest.mark.parametrize("settings", [{"BACKUP_ENCRYPTION_KEY": "short"},
                                      {"BACKUP_ENCRYPTION_KEY": KEY, "BACKUP_ENCRYPTION_KEY_FILE": "somewhere"},
                                      {"BACKUP_ENCRYPTION_KEY": KEY, "ERASURE_KEY": KEY},
                                      {"BACKUP_ENCRYPTION_KEY_FILE": "does-not-exist.key"}])
def test_a_bad_key_setting_stops_every_command_with_exit_2_and_writes_nothing(source, tmp_path, monkeypatch, caplog, settings):
    for name, value in settings.items():
        monkeypatch.setenv(name, value)
    out = tmp_path / "backups"
    assert backup_cli.main(["sqlite", "backup", "--output-dir", str(out), "--no-chroma"]) == 2
    assert not out.exists() or not list(out.iterdir())
    assert backup_cli.main(["sqlite", "verify", str(tmp_path / "nothing.tar.gz.enc")]) == 2
    assert KEY not in caplog.text


# ----------------------------------------------------------------------------- reading
@pytest.mark.offline
def test_an_encrypted_archive_needs_the_key_and_the_right_one(source, tmp_path, monkeypatch):
    monkeypatch.setenv("BACKUP_ENCRYPTION_KEY", KEY)
    archive = backup_to(tmp_path / "backups")
    target = tmp_path / "restored.db"
    monkeypatch.delenv("BACKUP_ENCRYPTION_KEY")
    assert backup_cli.main(["sqlite", "verify", str(archive)]) == 2                    # cannot start: a key is missing
    assert backup_cli.main(["sqlite", "restore", str(archive), "--target", str(target), "--no-chroma"]) == 2
    monkeypatch.setenv("BACKUP_ENCRYPTION_KEY", OTHER_KEY)
    assert backup_cli.main(["sqlite", "verify", str(archive)]) == 1                    # refused: not this key
    assert backup_cli.main(["sqlite", "restore", str(archive), "--target", str(target), "--no-chroma"]) == 1
    assert not target.exists()


@pytest.mark.offline
def test_a_tampered_archive_is_refused_and_a_forced_restore_leaves_the_target_alone(source, tmp_path, monkeypatch):
    monkeypatch.setenv("BACKUP_ENCRYPTION_KEY", KEY)
    archive = backup_to(tmp_path / "backups")
    data = bytearray(archive.read_bytes())
    data[len(data) // 2] ^= 0x01
    archive.write_bytes(bytes(data))
    target = make_database(tmp_path / "existing.db")
    before = target.read_bytes()
    assert backup_cli.main(["sqlite", "verify", str(archive)]) == 1
    assert backup_cli.main(["sqlite", "restore", str(archive), "--target", str(target), "--no-chroma", "--force"]) == 1
    assert target.read_bytes() == before and not list(tmp_path.glob("existing.db.before-restore*"))


@pytest.mark.offline
def test_a_plain_archive_is_refused_while_a_key_is_set_unless_allowed(source, tmp_path, monkeypatch):
    plain = backup_to(tmp_path / "backups")                                             # made before a key existed
    monkeypatch.setenv("BACKUP_ENCRYPTION_KEY", KEY)
    target = tmp_path / "restored.db"
    assert backup_cli.main(["sqlite", "verify", str(plain)]) == 1
    assert backup_cli.main(["sqlite", "restore", str(plain), "--target", str(target), "--no-chroma"]) == 1
    assert not target.exists()
    assert backup_cli.main(["sqlite", "verify", str(plain), "--allow-unencrypted"]) == 0
    assert backup_cli.main(["sqlite", "restore", str(plain), "--target", str(target), "--no-chroma",
                            "--allow-unencrypted"]) == 0
    assert rows(target) == rows(source)


# ----------------------------------------------------------------------------- PostgreSQL, against the fake
@pytest.mark.offline
def test_a_postgres_backup_through_the_cli_is_encrypted_and_restores_the_dump(monkeypatch, tmp_path):
    fake = FakePostgres()
    monkeypatch.setenv("BACKUP_DATABASE_URL", URL)
    monkeypatch.setenv("BACKUP_ENCRYPTION_KEY", KEY)
    monkeypatch.setattr(pg_backup, "run_process", fake)
    out = tmp_path / "backups"
    assert backup_cli.main(["postgres", "backup", "--output-dir", str(out)]) == 0
    (archive,) = list(out.glob("postgres-*.tar.gz.enc"))
    assert backup_crypto.is_encrypted(archive) and DUMP not in archive.read_bytes()
    assert backup_cli.main(["postgres", "verify", str(archive)]) == 0
    assert backup_cli.main(["postgres", "restore", str(archive), "--target-database", "scratch", "--create-target"]) == 0
    assert fake.tools("pg_restore")[0]["stdin"] == DUMP
    monkeypatch.setenv("BACKUP_ENCRYPTION_KEY", OTHER_KEY)
    calls = len(fake.calls)
    assert backup_cli.main(["postgres", "restore", str(archive), "--target-database", "other", "--create-target"]) == 1
    assert len(fake.calls) == calls                                                     # refused before any program ran


# ----------------------------------------------------------------------------- .env must not hold a secret of the backup
@pytest.mark.offline
@pytest.mark.parametrize("line, refused", [
    ("BACKUP_ENCRYPTION_KEY=" + KEY, True),
    ("export BACKUP_ENCRYPTION_KEY = " + KEY, True),
    ("  BACKUP_ENCRYPTION_KEY=" + KEY, True),
    ("RCLONE_CONFIG_PILOT_SECRET_ACCESS_KEY=hunter2hunter2", True),
    ("RCLONE_CONFIG=C:/secret/rclone.conf", True),
    ("AWS_SECRET_ACCESS_KEY=hunter2hunter2", True),
    ("AWS_ACCESS_KEY_ID=AKIAEXAMPLE", True),
    ("# BACKUP_ENCRYPTION_KEY=" + KEY, False),
    ("BACKUP_ENCRYPTION_KEY_FILE=/root/backup.key", False),                       # a path is not the secret
    ("OTHER_BACKUP_ENCRYPTION_KEY=x", False),
    ("AWS_REGION=eu-south-1", False)])
def test_the_cli_refuses_to_start_when_env_holds_a_secret_that_compose_would_pass_on(source, tmp_path, monkeypatch, caplog,
                                                                                    line, refused):
    env_file = tmp_path / ".env"
    env_file.write_text("GEMINI_API_KEY=x\n" + line + "\n", encoding="utf-8")
    monkeypatch.setattr(backup_cli, "ENV_FILE", env_file)
    out = tmp_path / "backups"
    code = backup_cli.main(["sqlite", "backup", "--output-dir", str(out), "--no-chroma"])
    assert code == (2 if refused else 0)
    assert (not out.exists() or not list(out.iterdir())) == refused
    if refused:
        assert ".env" in caplog.text
        for value in (KEY, "hunter2hunter2", "AKIAEXAMPLE", "secret/rclone.conf"):
            assert value not in caplog.text
    assert backup_cli.main(["sqlite", "verify", str(tmp_path / "nothing")]) == 2          # refused, or no such archive

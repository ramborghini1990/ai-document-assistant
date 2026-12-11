"""The settings of encrypted, scheduled backups (ADR 0022): the key, the retention window and the off-host remote. Every one is
read on each call; a blank, malformed or unsafe value stops the call and is never repeated in a message."""
import pytest

from app.config import (get_backup_encryption_key, get_backup_offsite_remote, get_backup_retention)

KEY = "k" * 16 + "e" * 16 + "y" * 16                      # 48 bytes
SECRETISH = "SuperSecretValue-0123456789-abcdefghij"


@pytest.fixture(autouse=True)
def clean_environment(monkeypatch):
    for name in ("BACKUP_ENCRYPTION_KEY", "BACKUP_ENCRYPTION_KEY_FILE", "ERASURE_KEY", "BACKUP_RETENTION_DAYS",
                 "BACKUP_RETENTION_COUNT", "BACKUP_OFFSITE_REMOTE"):
        monkeypatch.delenv(name, raising=False)


# ----------------------------------------------------------------------------- the key
@pytest.mark.offline
def test_encryption_key_unset_is_none_and_a_good_key_is_returned_as_bytes(monkeypatch):
    assert get_backup_encryption_key() is None
    monkeypatch.setenv("BACKUP_ENCRYPTION_KEY", KEY)
    assert get_backup_encryption_key() == KEY.encode()


@pytest.mark.offline
@pytest.mark.parametrize("value", ["", "   ", "short", "x" * 31, " " * 40])
def test_a_blank_or_short_key_stops_the_call_and_is_never_quoted(monkeypatch, value):
    monkeypatch.setenv("BACKUP_ENCRYPTION_KEY", value)
    with pytest.raises(ValueError) as caught:
        get_backup_encryption_key()
    assert "BACKUP_ENCRYPTION_KEY" in str(caught.value)
    if value.strip():
        assert value not in str(caught.value)


@pytest.mark.offline
def test_the_variable_and_the_file_give_the_same_key_for_the_same_secret(monkeypatch, tmp_path):
    path = tmp_path / "backup.key"
    path.write_text("  " + KEY + "\r\n", encoding="utf-8")
    monkeypatch.setenv("BACKUP_ENCRYPTION_KEY_FILE", str(path))
    from_file = get_backup_encryption_key()
    monkeypatch.delenv("BACKUP_ENCRYPTION_KEY_FILE")
    monkeypatch.setenv("BACKUP_ENCRYPTION_KEY", "  " + KEY + " \n")
    assert from_file == get_backup_encryption_key() == KEY.encode()


@pytest.mark.offline
def test_a_key_file_is_read_and_its_line_end_is_dropped(monkeypatch, tmp_path):
    path = tmp_path / "backup.key"
    path.write_text(KEY + "\n", encoding="utf-8")
    monkeypatch.setenv("BACKUP_ENCRYPTION_KEY_FILE", str(path))
    assert get_backup_encryption_key() == KEY.encode()


@pytest.mark.offline
def test_the_key_and_the_key_file_together_are_refused(monkeypatch, tmp_path):
    path = tmp_path / "backup.key"
    path.write_text(KEY, encoding="utf-8")
    monkeypatch.setenv("BACKUP_ENCRYPTION_KEY_FILE", str(path))
    monkeypatch.setenv("BACKUP_ENCRYPTION_KEY", KEY)
    with pytest.raises(ValueError, match="not both"):
        get_backup_encryption_key()


@pytest.mark.offline
@pytest.mark.parametrize("content", [None, "", "short\n", "  \n"])
def test_a_missing_empty_or_short_key_file_is_refused_without_quoting_it(monkeypatch, tmp_path, content):
    path = tmp_path / "backup.key"
    if content is not None:
        path.write_text(content, encoding="utf-8")
    monkeypatch.setenv("BACKUP_ENCRYPTION_KEY_FILE", str(path))
    with pytest.raises(ValueError) as caught:
        get_backup_encryption_key()
    assert "BACKUP_ENCRYPTION_KEY_FILE" in str(caught.value)
    assert str(tmp_path) not in str(caught.value)


@pytest.mark.offline
def test_a_blank_key_file_setting_is_refused(monkeypatch):
    monkeypatch.setenv("BACKUP_ENCRYPTION_KEY_FILE", "  ")
    with pytest.raises(ValueError, match="BACKUP_ENCRYPTION_KEY_FILE"):
        get_backup_encryption_key()


@pytest.mark.offline
def test_a_key_that_equals_the_erasure_key_is_refused_for_the_variable_and_for_the_file(monkeypatch, tmp_path):
    monkeypatch.setenv("ERASURE_KEY", KEY)
    monkeypatch.setenv("BACKUP_ENCRYPTION_KEY", KEY)
    with pytest.raises(ValueError, match="ERASURE_KEY") as caught:
        get_backup_encryption_key()
    assert KEY not in str(caught.value)
    monkeypatch.delenv("BACKUP_ENCRYPTION_KEY")
    path = tmp_path / "backup.key"
    path.write_text(KEY, encoding="utf-8")
    monkeypatch.setenv("BACKUP_ENCRYPTION_KEY_FILE", str(path))
    with pytest.raises(ValueError, match="ERASURE_KEY"):
        get_backup_encryption_key()


@pytest.mark.offline
def test_a_malformed_erasure_key_does_not_hide_a_good_backup_key(monkeypatch):
    monkeypatch.setenv("ERASURE_KEY", "too short")           # its own getter complains; this one only compares
    monkeypatch.setenv("BACKUP_ENCRYPTION_KEY", KEY)
    assert get_backup_encryption_key() == KEY.encode()


# ----------------------------------------------------------------------------- retention
@pytest.mark.offline
def test_retention_unset_is_none_and_numbers_are_read(monkeypatch):
    assert get_backup_retention() == (None, None)
    monkeypatch.setenv("BACKUP_RETENTION_DAYS", "30")
    assert get_backup_retention() == (30, None)
    monkeypatch.setenv("BACKUP_RETENTION_COUNT", " 7 ")
    assert get_backup_retention() == (30, 7)


@pytest.mark.offline
@pytest.mark.parametrize("name", ["BACKUP_RETENTION_DAYS", "BACKUP_RETENTION_COUNT"])
@pytest.mark.parametrize("value", ["", "  ", "0", "-1", "abc", "1.5", "7 days", "36501", "1e3"])
def test_retention_blank_zero_negative_or_non_numeric_is_an_error_never_unlimited(monkeypatch, name, value):
    monkeypatch.setenv(name, value)
    with pytest.raises(ValueError, match=name):
        get_backup_retention()


# ----------------------------------------------------------------------------- off-host remote
@pytest.mark.offline
def test_offsite_remote_unset_is_none_and_a_named_remote_is_returned(monkeypatch):
    assert get_backup_offsite_remote() is None
    monkeypatch.setenv("BACKUP_OFFSITE_REMOTE", "s3backup:pilot-bucket/archives")
    assert get_backup_offsite_remote() == "s3backup:pilot-bucket/archives"
    monkeypatch.setenv("BACKUP_OFFSITE_REMOTE", "nas-1:")
    assert get_backup_offsite_remote() == "nas-1:"


@pytest.mark.offline
@pytest.mark.parametrize("value", [
    "", "  ",                                                      # blank
    f":s3,access_key_id={SECRETISH},secret_access_key={SECRETISH}:bucket",   # an on-the-fly connection string
    f"remote,secret_access_key={SECRETISH}:bucket",              # connection-string options in the name
    f"s3://{SECRETISH}:{SECRETISH}@host/bucket",                 # a URL with credentials
    "D:\\backups", "D:/backups",                                  # a drive letter is not a remote
    "no-colon-at-all", "bad name:path", "remote:../escape", "remote:a\x00b", "remote:line\nbreak",
])
def test_an_unsafe_offsite_remote_is_refused_and_never_quoted(monkeypatch, value):
    monkeypatch.setenv("BACKUP_OFFSITE_REMOTE", value)
    with pytest.raises(ValueError) as caught:
        get_backup_offsite_remote()
    assert "BACKUP_OFFSITE_REMOTE" in str(caught.value)
    assert SECRETISH not in str(caught.value)


@pytest.mark.offline
def test_no_configuration_message_quotes_a_secret(monkeypatch):
    for name, value, getter in (("BACKUP_ENCRYPTION_KEY", SECRETISH[:10], get_backup_encryption_key),
                                ("BACKUP_OFFSITE_REMOTE", f"x,k={SECRETISH}:p", get_backup_offsite_remote),
                                ("BACKUP_RETENTION_DAYS", SECRETISH, get_backup_retention)):
        monkeypatch.setenv(name, value)
        with pytest.raises(ValueError) as caught:
            getter()
        assert value not in str(caught.value) and SECRETISH not in str(caught.value)
        monkeypatch.delenv(name)

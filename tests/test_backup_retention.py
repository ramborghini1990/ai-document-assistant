"""Retention of backup archives (ADR 0022): which archives a pruning keeps, which it deletes, and why it never deletes one it
could not verify. The plan is a pure function of the listing, the clock and the verdicts; the file-level tests use real archives
(plain and encrypted) written to scratch folders. Offline."""
import itertools
import logging
import os
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from app.storage import backup, backup_cli
from app.storage.backup import BackupConfigError
from app.storage.backup_retention import Candidate, list_candidates, plan_retention, prune

NOW = datetime(2026, 12, 11, 12, 0, 0, tzinfo=timezone.utc)
KEY = b"0123456789abcdef" * 3
OTHER_KEY = b"fedcba9876543210" * 3


def ago(days: float) -> datetime:
    return (NOW - timedelta(days=days)).replace(microsecond=0)


def candidate(days_old: float, kind: str = "sqlite", folder: Path = Path("backups")) -> Candidate:
    stamp = ago(days_old)
    return Candidate(folder / backup.default_archive_name(kind, stamp), kind, stamp)


def names(items) -> list:
    return [c.path.name for c in items]


# ----------------------------------------------------------------------------- the plan (pure)
@pytest.mark.offline
def test_count_keeps_the_newest_valid_archives_and_deletes_the_rest():
    items = [candidate(d) for d in (1, 2, 3, 4, 5)]
    plan = plan_retention(items, now=NOW, days=None, count=2, is_valid=lambda c: True)
    assert names(plan.keep) == names(items[:2]) and names(plan.delete) == names(items[2:]) and plan.unverified == ()


@pytest.mark.offline
def test_days_keeps_what_is_younger_than_the_window_and_the_newest_valid_one():
    items = [candidate(d) for d in (0.5, 1.5, 2.5, 10)]
    plan = plan_retention(items, now=NOW, days=2, count=None, is_valid=lambda c: True)
    assert names(plan.keep) == names(items[:2]) and names(plan.delete) == names(items[2:])
    old = [candidate(d) for d in (30, 40, 50)]
    plan = plan_retention(old, now=NOW, days=2, count=None, is_valid=lambda c: True)
    assert names(plan.keep) == names(old[:1]) and names(plan.delete) == names(old[1:])      # the newest valid is always kept


@pytest.mark.offline
def test_with_both_rules_an_archive_is_kept_if_either_keeps_it():
    items = [candidate(d) for d in (0.5, 1, 5, 6, 7)]
    plan = plan_retention(items, now=NOW, days=2, count=3, is_valid=lambda c: True)
    assert names(plan.keep) == names(items[:3]) and names(plan.delete) == names(items[3:])


@pytest.mark.offline
def test_the_plan_does_not_depend_on_the_order_of_the_listing():
    items = [candidate(d) for d in (0.2, 1, 3, 4, 9)]
    expected = plan_retention(items, now=NOW, days=2, count=2, is_valid=lambda c: True)
    assert names(expected.keep) == names(items[:2]) and names(expected.delete) == names(items[2:])
    for order in itertools.permutations(items):
        plan = plan_retention(order, now=NOW, days=2, count=2, is_valid=lambda c: True)
        assert (names(plan.keep), names(plan.delete)) == (names(expected.keep), names(expected.delete))


@pytest.mark.offline
def test_an_unverified_archive_is_never_deleted_and_never_counted_as_valid():
    items = [candidate(d) for d in (1, 2, 3, 4)]
    bad = {items[0].path.name}
    plan = plan_retention(items, now=NOW, days=None, count=2, is_valid=lambda c: c.path.name not in bad)
    assert names(plan.unverified) == names(items[:1])
    assert names(plan.keep) == names(items[1:3])                       # the two newest VALID ones, not the invalid newest
    assert names(plan.delete) == names(items[3:])
    assert not set(names(plan.delete)) & bad


@pytest.mark.offline
def test_when_the_newest_is_corrupt_the_newest_valid_older_one_is_kept_even_past_the_window():
    items = [candidate(0.1), candidate(5), candidate(6)]
    plan = plan_retention(items, now=NOW, days=1, count=None, is_valid=lambda c: c.path != items[0].path)
    assert names(plan.keep) == names(items[:2])                         # the young corrupt one stays; so does the first valid
    assert names(plan.delete) == names(items[2:]) and names(plan.unverified) == names(items[:1])


@pytest.mark.offline
def test_when_nothing_is_valid_nothing_is_deleted_and_the_plan_says_so():
    items = [candidate(d) for d in (1, 5, 50)]
    plan = plan_retention(items, now=NOW, days=2, count=1, is_valid=lambda c: False)
    assert plan.delete == () and names(plan.unverified) == names(items) and plan.has_valid is False


@pytest.mark.offline
def test_without_a_rule_everything_is_kept_and_nothing_is_verified():
    calls = []
    plan = plan_retention([candidate(1), candidate(400)], now=NOW, days=None, count=None,
                          is_valid=lambda c: calls.append(c) or True)
    assert plan.delete == () and len(plan.keep) == 2 and calls == []


@pytest.mark.offline
def test_only_what_could_be_deleted_or_decides_a_count_is_verified():
    calls = []
    items = [candidate(d) for d in (1, 2, 3, 4, 5)]
    plan_retention(items, now=NOW, days=10, count=None, is_valid=lambda c: calls.append(c.path.name) or True)
    assert calls == [items[0].path.name]                                 # the newest valid one; the rest are young: kept unread
    calls.clear()
    items = [candidate(d) for d in (0.5, 1, 3, 4, 5)]
    plan_retention(items, now=NOW, days=2, count=None, is_valid=lambda c: calls.append(c.path.name) or True)
    assert calls == [items[0].path.name] + names(items[2:])             # + every one that may go (3, 4, 5 days old)


@pytest.mark.offline
def test_a_stamp_in_the_future_counts_as_age_zero_and_keeps_its_place_in_the_order():
    items = [candidate(-3), candidate(1), candidate(40)]
    plan = plan_retention(items, now=NOW, days=2, count=None, is_valid=lambda c: True)
    assert names(plan.keep) == names(items[:2]) and names(plan.delete) == names(items[2:])


@pytest.mark.offline
def test_the_same_stamp_is_ordered_by_name_so_the_plan_is_still_deterministic():
    stamp = ago(3)
    one = Candidate(Path("a/sqlite-x.tar.gz"), "sqlite", stamp)
    two = Candidate(Path("a/sqlite-y.tar.gz.enc"), "sqlite", stamp)
    first = plan_retention([one, two], now=NOW, days=None, count=1, is_valid=lambda c: True)
    second = plan_retention([two, one], now=NOW, days=None, count=1, is_valid=lambda c: True)
    assert names(first.keep) == names(second.keep) == ["sqlite-y.tar.gz.enc"]


# ----------------------------------------------------------------------------- the files
def make_archive(folder: Path, kind: str, days_old: float, key=None, name=None) -> Path:
    folder.mkdir(parents=True, exist_ok=True)
    stamp = ago(days_old)
    member = {"sqlite": "sqlite/database.db", "postgres": "postgres/dump.pgc"}[kind]
    data = folder.parent / "sources" / f"{kind}-{stamp:%Y%m%dT%H%M%S}-{days_old}.bin"
    data.parent.mkdir(exist_ok=True)
    data.write_bytes(os.urandom(64))
    path = folder / (name or backup.default_archive_name(kind, stamp, encrypted=key is not None))
    backup.write_archive(path, kind, {member: data}, {}, lambda: stamp, key=key)
    return path


def left(folder: Path) -> set:
    return {p.name for p in folder.iterdir()}


@pytest.mark.offline
def test_prune_deletes_old_verified_archives_of_each_kind_on_its_own(tmp_path):
    folder = tmp_path / "backups"
    kept = [make_archive(folder, "sqlite", 1, KEY), make_archive(folder, "postgres", 2, KEY)]
    gone = [make_archive(folder, "sqlite", 3, KEY), make_archive(folder, "sqlite", 4, KEY),
            make_archive(folder, "postgres", 5, KEY)]
    report = prune(folder, key=KEY, now=NOW, days=None, count=1)
    assert left(folder) == {p.name for p in kept} and sorted(report.deleted) == sorted(gone) and report.ok
    assert report.unverified == [] and report.failed == []


@pytest.mark.offline
def test_prune_never_deletes_a_damaged_tampered_or_wrongly_keyed_archive(tmp_path):
    folder = tmp_path / "backups"
    make_archive(folder, "sqlite", 1, KEY)
    damaged = make_archive(folder, "sqlite", 20, KEY)
    data = bytearray(damaged.read_bytes())
    data[len(data) // 2] ^= 0x01
    damaged.write_bytes(bytes(data))
    other_key = make_archive(folder, "sqlite", 21, OTHER_KEY)
    junk = folder / "sqlite-20261101T000000Z.tar.gz"
    junk.write_bytes(b"not an archive")
    plain_old = make_archive(folder, "sqlite", 22)
    report = prune(folder, key=KEY, now=NOW, days=None, count=1)
    assert damaged.exists() and other_key.exists() and junk.exists()
    assert sorted(p.name for p in report.unverified) == sorted([damaged.name, other_key.name, junk.name])
    assert not plain_old.exists() and report.deleted == [plain_old]       # a plain archive that verifies may go (after a key was adopted)
    assert report.ok


@pytest.mark.offline
def test_encrypted_archives_cannot_be_verified_without_a_key_so_none_is_deleted(tmp_path):
    folder = tmp_path / "backups"
    for age in (1, 2, 3):
        make_archive(folder, "sqlite", age, KEY)
    report = prune(folder, key=None, now=NOW, days=None, count=1)
    assert report.deleted == [] and len(left(folder)) == 3
    assert not report.ok and report.kinds_without_valid == ["sqlite"]


@pytest.mark.offline
def test_a_kind_with_archives_and_none_valid_is_not_ok_and_loses_nothing(tmp_path):
    folder = tmp_path / "backups"
    for age in (1, 9):
        (folder).mkdir(exist_ok=True)
        (folder / backup.default_archive_name("postgres", ago(age))).write_bytes(b"x" * 10)
    report = prune(folder, key=KEY, now=NOW, days=2, count=1)
    assert len(left(folder)) == 2 and report.kinds_without_valid == ["postgres"] and not report.ok


@pytest.mark.offline
def test_part_files_directories_symbolic_links_and_foreign_names_are_left_alone(tmp_path):
    folder = tmp_path / "backups"
    newest = make_archive(folder, "sqlite", 1, KEY)
    old = make_archive(folder, "sqlite", 30, KEY)
    (folder / "sqlite-20200101T000000Z.tar.gz.enc.part").write_bytes(b"in progress")
    (folder / "sqlite-20200101T000001Z.tar.gz").mkdir()                        # a directory with an archive's name
    (folder / "notes.txt").write_text("hello")
    (folder / "sqlite-2020.tar.gz").write_bytes(b"x")                          # a stamp that is not a stamp
    (folder / "sqlite-20201340T000000Z.tar.gz").write_bytes(b"x")              # month 13
    (folder / ".last-success-sqlite").write_text("2026-12-11T00:00:00Z")
    link = folder / "sqlite-20190101T000000Z.tar.gz.enc"
    try:
        link.symlink_to(old)
    except (OSError, NotImplementedError):
        link = None
    before = left(folder)
    report = prune(folder, key=KEY, now=NOW, days=None, count=1)
    assert report.deleted == [old]
    assert left(folder) == before - {old.name}
    assert newest.exists() and (link is None or link.is_symlink())


@pytest.mark.offline
def test_list_candidates_reads_names_not_modification_times(tmp_path):
    folder = tmp_path / "backups"
    old = make_archive(folder, "sqlite", 30, KEY)
    new = make_archive(folder, "sqlite", 1, KEY)
    os.utime(old, (NOW.timestamp(), NOW.timestamp()))                          # a copy made today: still 30 days old by its name
    listing = list_candidates(folder)
    assert [c.path for c in listing] == [new, old] and listing[1].stamp == ago(30)
    assert prune(folder, key=KEY, now=NOW, days=7, count=None).deleted == [old]


@pytest.mark.offline
def test_dry_run_deletes_nothing_and_reports_what_would_go(tmp_path, caplog):
    folder = tmp_path / "backups"
    make_archive(folder, "sqlite", 1, KEY)
    old = make_archive(folder, "sqlite", 9, KEY)
    caplog.set_level(logging.INFO, logger="app")
    report = prune(folder, key=KEY, now=NOW, days=None, count=1, dry_run=True)
    assert old.exists() and report.deleted == [old] and report.dry_run is True
    assert "retention_would_delete" in caplog.text


@pytest.mark.offline
def test_a_delete_that_fails_is_reported_and_the_others_still_go(tmp_path, monkeypatch, caplog):
    folder = tmp_path / "backups"
    make_archive(folder, "sqlite", 1, KEY)
    stuck = make_archive(folder, "sqlite", 5, KEY)
    free = make_archive(folder, "sqlite", 6, KEY)
    real_unlink = Path.unlink

    def unlink(self, *args, **kwargs):
        if self.name == stuck.name:
            raise PermissionError("in use")
        return real_unlink(self, *args, **kwargs)

    monkeypatch.setattr(Path, "unlink", unlink)
    report = prune(folder, key=KEY, now=NOW, days=None, count=1)
    assert report.failed == [stuck] and report.deleted == [free] and not report.ok
    assert stuck.exists() and not free.exists()
    assert "PermissionError" in caplog.text and "in use" not in caplog.text


@pytest.mark.offline
def test_a_missing_folder_is_a_configuration_error(tmp_path):
    with pytest.raises(BackupConfigError, match="not found"):
        prune(tmp_path / "nowhere", key=KEY, now=NOW, days=None, count=1)


@pytest.mark.offline
def test_prune_without_any_rule_is_a_configuration_error_not_a_silent_no_op(tmp_path):
    (tmp_path / "backups").mkdir()
    with pytest.raises(BackupConfigError, match="BACKUP_RETENTION"):
        prune(tmp_path / "backups", key=KEY, now=NOW, days=None, count=None)


# ----------------------------------------------------------------------------- the command
@pytest.fixture
def folder(tmp_path, monkeypatch):
    monkeypatch.setenv("BACKUP_ENCRYPTION_KEY", KEY.decode())
    monkeypatch.setattr(backup_cli, "system_clock", lambda: NOW)
    return tmp_path / "backups"


@pytest.mark.offline
def test_the_prune_command_uses_the_environment_and_exits_0_1_2(folder, monkeypatch):
    make_archive(folder, "sqlite", 1, KEY)
    old = make_archive(folder, "sqlite", 8, KEY)
    assert backup_cli.main(["prune", "--output-dir", str(folder)]) == 2          # no rule set: it cannot start
    monkeypatch.setenv("BACKUP_RETENTION_DAYS", "3")
    assert backup_cli.main(["prune", "--output-dir", str(folder), "--dry-run"]) == 0 and old.exists()
    assert backup_cli.main(["prune", "--output-dir", str(folder)]) == 0 and not old.exists()
    monkeypatch.setenv("BACKUP_RETENTION_DAYS", "0")
    assert backup_cli.main(["prune", "--output-dir", str(folder)]) == 2          # a zero is an error, not "delete everything"
    assert len(left(folder)) == 1
    monkeypatch.setenv("BACKUP_RETENTION_DAYS", "3")
    monkeypatch.setenv("BACKUP_ENCRYPTION_KEY", OTHER_KEY.decode())
    assert backup_cli.main(["prune", "--output-dir", str(folder)]) == 1          # nothing verifies with this key
    assert len(left(folder)) == 1
    assert backup_cli.main(["prune", "--output-dir", str(folder / "nowhere")]) == 2

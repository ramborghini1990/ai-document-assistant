"""One scheduled backup run (ADR 0022): the entry point a host scheduler (cron, a systemd timer, Task Scheduler) calls.

    take the backup  ->  verify it  ->  copy it off the host (optional)  ->  prune old archives  ->  write the success marker

- The first two steps are the point of the run: when the backup fails, or the new archive does not verify (a full decrypt and
  checksum pass), nothing else is done, the new file is kept for inspection, and the run fails.
- The copy off the host and the pruning are independent: each is attempted even when the other failed, so a remote that is down
  cannot let the disk fill with archives, and a pruning that cannot delete cannot keep the new archive from leaving the host.
  Either failing fails the run.
- `<folder>/.last-success-<kind>` (a UTC time, nothing else) is written only when every step passed. A monitor that finds it older
  than the schedule allows has found a backup that stopped, whatever the reason; a failed run never touches the old marker.
- `<folder>/.backup-run.lock` (created exclusively) refuses two runs at once. A run that died leaves it: the next run says which
  file to remove and never removes it on its own, because it cannot tell a dead run from a slow one.
- The key, the URLs and the credentials are arguments of the caller; this module reads no setting and logs no value. Every step is a
  `run_step step=<name> status=<ok|skipped|failed>` line.
"""
from __future__ import annotations

import contextlib
import logging
import os
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable, List, Optional

from app.storage import backup, backup_retention
from app.storage.backup import ArchiveInfo, BackupConfigError, BackupError
from app.storage.clock import Clock, format_timestamp, system_clock

logger = logging.getLogger(__name__)

LOCK_NAME = ".backup-run.lock"
MARKER_PREFIX = ".last-success-"


@dataclass(frozen=True)
class RunResult:
    archive: Path
    pruned: List[Path] = field(default_factory=list)
    unverified: List[Path] = field(default_factory=list)       # archives retention could not verify (kept, never deleted)
    copied_off_host: bool = False


def _step(name: str, status: str, **details: object) -> None:
    extra = "".join(f" {key}={value}" for key, value in details.items())
    log = logger.error if status == "failed" else logger.info
    log("run_step step=%s status=%s%s", name, status, extra)


def _acquire(folder: Path) -> Path:
    lock = folder / LOCK_NAME
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_BINARY", 0)
    try:
        handle = os.open(lock, flags, 0o600)
    except FileExistsError:
        raise BackupError(f"another backup run is in progress, or one died: {LOCK_NAME} exists in {folder}. If no run is active, "
                          "remove that file and run again") from None
    with os.fdopen(handle, "w", encoding="utf-8") as out:
        out.write(f"pid {os.getpid()}\n")
    return lock


def run_scheduled(*, kind: str, output_dir: Path, backup_step: Callable[[Path], ArchiveInfo], key: Optional[bytes],
                  days: Optional[int], count: Optional[int], remote: Optional[str], allow_unencrypted: bool = False,
                  offsite: Optional[Callable[[Path], None]] = None, clock: Clock = system_clock) -> RunResult:
    """Run the steps above. `backup_step(destination)` writes the new archive (it is given the path, named for `clock`);
    `offsite(archive)` copies it off the host. Raises `BackupConfigError` before anything is done for a setting that cannot
    work, and `BackupError` for a refusal or failure."""
    if key is None and not allow_unencrypted:
        raise BackupConfigError("a scheduled backup must be encrypted: set BACKUP_ENCRYPTION_KEY (or BACKUP_ENCRYPTION_KEY_FILE), "
                                "or pass --allow-unencrypted to accept archives in clear text")
    if remote is not None:
        if key is None:
            raise BackupConfigError("the off-host copy sends encrypted archives only: set BACKUP_ENCRYPTION_KEY")
        if offsite is None:
            raise BackupConfigError("an off-host copy is configured (BACKUP_OFFSITE_REMOTE) but no way to make it was given")
    output_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
    lock = _acquire(output_dir)
    try:
        destination = output_dir / backup.default_archive_name(kind, clock(), encrypted=key is not None)
        try:
            info = backup_step(destination)
        except BackupError as exc:
            _step("backup", "failed", reason=exc)
            raise
        _step("backup", "ok", archive=destination.name, bytes=info.size, encrypted=info.encrypted)
        try:
            backup.verify_archive(destination, kind, key=key, allow_unencrypted=True)
        except (BackupError, OSError) as exc:
            reason = exc if isinstance(exc, BackupError) else type(exc).__name__
            _step("verify", "failed", archive=destination.name, reason=reason)
            raise BackupError(f"the new archive did not verify ({reason}): it was kept for inspection, and nothing else was "
                              "done") from None
        _step("verify", "ok", archive=destination.name)

        failures: List[str] = []
        copied = False
        if remote is None or offsite is None:
            _step("offsite", "skipped", reason="no BACKUP_OFFSITE_REMOTE")
        else:
            try:
                offsite(destination)
                copied = True
                _step("offsite", "ok", archive=destination.name)
            except BackupError as exc:
                _step("offsite", "failed", reason=exc)
                failures.append(f"offsite failed ({exc})")

        pruned: List[Path] = []
        unverified: List[Path] = []
        if days is None and count is None:
            _step("retention", "skipped", reason="no BACKUP_RETENTION_COUNT or BACKUP_RETENTION_DAYS")
        else:
            try:
                report = backup_retention.prune(output_dir, key=key, now=clock(), days=days, count=count, kinds=(kind,))
            except BackupError as exc:
                _step("retention", "failed", reason=exc)
                failures.append(f"retention failed ({exc})")
            else:
                pruned, unverified = report.deleted, report.unverified
                if report.ok:
                    _step("retention", "ok", deleted=len(report.deleted), unverified=len(report.unverified))
                else:
                    _step("retention", "failed", deleted=len(report.deleted), failed=len(report.failed))
                    failures.append(f"retention incomplete ({len(report.failed)} deletion(s) failed)")

        if failures:
            raise BackupError("backup run incomplete, the new archive is verified and kept: " + "; ".join(failures))
        marker = output_dir / (MARKER_PREFIX + kind)
        pending = marker.with_name(marker.name + ".tmp")
        pending.write_text(format_timestamp(clock()) + "\n", encoding="utf-8")
        os.replace(pending, marker)
        _step("marker", "ok", file=marker.name)
        return RunResult(destination, pruned, unverified, copied)
    finally:
        with contextlib.suppress(OSError):
            lock.unlink()

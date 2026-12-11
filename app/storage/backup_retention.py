"""Retention of backup archives (ADR 0022): which archives a folder keeps, and the deletion of the others.

The rules, in short:

- An archive is a regular file named `<kind>-<UTC stamp>.tar.gz` or `<kind>-<UTC stamp>.tar.gz.enc` (`kind` is `sqlite` or
  `postgres`; each kind is pruned on its own). Anything else in the folder (a `.part`, a link, a directory, a marker file, a stamp
  that is not a date) is not looked at. The age and the order come from the stamp in the name and the clock that is passed in,
  never from the modification time or the directory order: the same listing, clock and verdicts always give the same plan.
- `count` keeps the newest N **valid** archives, `days` keeps every archive younger than N days, and an archive is kept if either
  rule keeps it. The newest valid archive is always kept, even past both. With neither rule nothing is pruned.
- **Only a verified archive is ever deleted.** Verified is the whole of `backup.verify_archive`: decrypted (with the key) and every
  member checked against its manifest. One that fails is reported, never deleted and never counted as valid, so a corrupt newest
  archive cannot push the last good one out. When a kind has archives and none verifies, nothing is deleted and the result is
  not ok. Verification is lazy: an archive that is kept for its age alone is not read; the first valid one is read (it decides
  "the newest valid"), and so is every archive that is a candidate for deletion.
"""
from __future__ import annotations

import logging
import os
import re
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Callable, Dict, List, Optional, Sequence, Tuple

from app.storage import backup
from app.storage.backup import BackupConfigError, BackupError

logger = logging.getLogger(__name__)

ARCHIVE_NAME = re.compile(r"(sqlite|postgres)-(\d{8}T\d{6}Z)\.tar\.gz(?:\.enc)?")
STAMP_FORMAT = "%Y%m%dT%H%M%SZ"


@dataclass(frozen=True)
class Candidate:
    """An archive of a backup folder, as its name describes it."""

    path: Path
    kind: str
    stamp: datetime


@dataclass(frozen=True)
class RetentionPlan:
    keep: Tuple[Candidate, ...]
    delete: Tuple[Candidate, ...]
    unverified: Tuple[Candidate, ...]       # every archive that failed verification, kept for its age or not: none is deleted
    has_valid: bool


@dataclass
class PruneReport:
    deleted: List[Path] = field(default_factory=list)          # with `dry_run`: what would be deleted
    kept: List[Path] = field(default_factory=list)
    unverified: List[Path] = field(default_factory=list)
    failed: List[Path] = field(default_factory=list)           # a deletion that raised
    kinds_without_valid: List[str] = field(default_factory=list)
    dry_run: bool = False

    @property
    def ok(self) -> bool:
        return not self.failed and not self.kinds_without_valid


def _order(candidate: Candidate) -> Tuple[datetime, str]:
    return candidate.stamp, candidate.path.name


def list_candidates(folder: Path) -> List[Candidate]:
    """The archives of `folder`, newest first. Symbolic links, directories and names that are not an archive's are skipped."""
    found: List[Candidate] = []
    with os.scandir(folder) as entries:
        for entry in entries:
            match = ARCHIVE_NAME.fullmatch(entry.name)
            if match is None or entry.is_symlink() or not entry.is_file(follow_symlinks=False):
                continue
            try:
                stamp = datetime.strptime(match.group(2), STAMP_FORMAT).replace(tzinfo=timezone.utc)
            except ValueError:
                continue
            found.append(Candidate(folder / entry.name, match.group(1), stamp))
    return sorted(found, key=_order, reverse=True)


def plan_retention(candidates: Sequence[Candidate], *, now: datetime, days: Optional[int], count: Optional[int],
                   is_valid: Callable[[Candidate], bool]) -> RetentionPlan:
    """Decide the fate of the archives of ONE kind. Pure: `is_valid` is the only way it learns anything about a file."""
    ordered = sorted(candidates, key=_order, reverse=True)
    if days is None and count is None:
        return RetentionPlan(tuple(ordered), (), (), has_valid=True)
    horizon = timedelta(days=days) if days is not None else None
    keep: List[Candidate] = []
    delete: List[Candidate] = []
    unverified: List[Candidate] = []
    valid_seen = 0
    for item in ordered:
        young = horizon is not None and (now - item.stamp) < horizon            # a stamp in the future is age zero
        needed = valid_seen == 0 or (count is not None and valid_seen < count) or not young
        verdict: Optional[bool] = is_valid(item) if needed else None
        if verdict:
            valid_seen += 1
        elif verdict is False:
            unverified.append(item)
        counted = count is not None and verdict is True and valid_seen <= count
        if young or counted or (verdict is True and valid_seen == 1):
            keep.append(item)
        elif verdict is True:
            delete.append(item)
    return RetentionPlan(tuple(keep), tuple(delete), tuple(unverified), has_valid=valid_seen > 0)


def prune(folder: Path, *, key: Optional[bytes], now: datetime, days: Optional[int], count: Optional[int],
          dry_run: bool = False, kinds: Optional[Sequence[str]] = None) -> PruneReport:
    """Apply the retention rules to the archives of `folder`, each kind on its own (only `kinds`, when given), and delete what
    they release."""
    if days is None and count is None:
        raise BackupConfigError("no retention rule: set BACKUP_RETENTION_COUNT and/or BACKUP_RETENTION_DAYS")
    if not folder.is_dir():
        raise BackupConfigError(f"backup folder not found: {folder}")
    report = PruneReport(dry_run=dry_run)
    by_kind: Dict[str, List[Candidate]] = {}
    for item in list_candidates(folder):
        if kinds is None or item.kind in kinds:
            by_kind.setdefault(item.kind, []).append(item)

    def verified(item: Candidate) -> bool:
        try:
            backup.verify_archive(item.path, item.kind, key=key, allow_unencrypted=True)
        except (BackupError, OSError) as exc:
            reason = str(exc) if isinstance(exc, BackupError) else type(exc).__name__
            logger.warning("retention_unverified archive=%s reason=%s: it is kept, never deleted", item.path.name, reason)
            return False
        return True

    for kind in sorted(by_kind):
        plan = plan_retention(by_kind[kind], now=now, days=days, count=count, is_valid=verified)
        report.kept.extend(item.path for item in plan.keep)
        report.unverified.extend(item.path for item in plan.unverified)
        if not plan.has_valid:
            report.kinds_without_valid.append(kind)
            logger.error("retention_no_valid_archive kind=%s archives=%s: nothing was deleted", kind, len(by_kind[kind]))
            continue
        for item in plan.delete:
            if dry_run:
                logger.info("retention_would_delete archive=%s", item.path.name)
                report.deleted.append(item.path)
                continue
            try:
                if item.path.is_symlink():
                    raise OSError("not a regular file")
                item.path.unlink()
            except OSError as exc:
                report.failed.append(item.path)
                logger.error("retention_delete_failed archive=%s error=%s", item.path.name, type(exc).__name__)
                continue
            report.deleted.append(item.path)
            logger.info("retention_deleted archive=%s", item.path.name)
    logger.info("retention_done kept=%s deleted=%s unverified=%s failed=%s dry_run=%s", len(report.kept), len(report.deleted),
                len(report.unverified), len(report.failed), dry_run)
    return report

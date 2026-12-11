"""Backup and restore of a SQLite install (the database file and Chroma's folder), and the archive format that the PostgreSQL
backup (`pg_backup.py`) shares (ADR 0019).

An archive is a `.tar.gz` that holds `manifest.json` and the files it lists, nothing else:

    {"format": 1, "kind": "sqlite" | "postgres", "created_at": "<UTC ISO>", "files": {"<name>": {"sha256", "size"}}, ...}

The manifest carries no tenant id, no count, no URL and no password. Nothing that is a secret (`.env`, the generated
Keycloak folder) is ever read. Archives hold personal data: they are written for their owner only (`0600` in a `0700` folder; no
effect on Windows) and, when a backup encryption key is configured (ADR 0022), sealed in the container of `backup_crypto.py`
(authenticated AES-256-GCM, `<kind>-<stamp>.tar.gz.enc`) around exactly this `.tar.gz`. With a key, a plain archive is refused
unless it is allowed explicitly; without a key, an encrypted one is a configuration error. Nothing of an encrypted archive is
parsed before every chunk of it authenticated, so a tampered one is refused before the target is touched.

Backup never changes its sources: the database is copied with SQLite's online backup API from a read-only connection (a
consistent snapshot, also while the API writes), and Chroma's folder is read in place and checked afterwards: if any file
was added, removed or changed while it was copied, the backup is refused and nothing is left behind.

Restore verifies the whole archive (every member name, type and checksum) in a scratch folder before it touches the target.
A target that exists is refused unless `force`, and then it is moved aside (`<name>.before-restore-<UTC stamp>`), never
deleted. The swap either completes or is rolled back, and a stale `-wal`/`-shm` of the old database never meets the
restored file. A restore is of the whole installation: there is no per-tenant restore.
"""
from __future__ import annotations

import contextlib
import hashlib
import io
import json
import logging
import os
import shutil
import sqlite3
import tarfile
import tempfile
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path, PurePosixPath
from typing import Any, BinaryIO, Dict, Iterator, List, Mapping, Optional, Sequence, Tuple

from app.config import ROOT_DIR, get_database_url, get_db_path, is_chroma_server_set
from app.storage import backup_crypto
from app.storage.clock import Clock, format_timestamp, system_clock
from app.storage.errors import StorageError

logger = logging.getLogger(__name__)

FORMAT_VERSION = 1
MANIFEST = "manifest.json"
SQLITE_MEMBER = "sqlite/database.db"
CHROMA_PREFIX = "chroma/"
MAX_MANIFEST_BYTES = 16 * 1024 * 1024
ALLOWED_PREFIXES: Mapping[str, Tuple[str, ...]] = {"sqlite": ("sqlite/", "chroma/"), "postgres": ("postgres/",)}


class BackupError(StorageError):
    """A backup or restore was refused or failed. Nothing was changed (the message says what was found)."""


class BackupConfigError(BackupError):
    """It could not start: a missing source, an ambiguous or unsupported setting. The command line answers 2, not 1."""


@dataclass(frozen=True)
class ArchiveInfo:
    path: Path
    kind: str
    created_at: str
    files: int
    size: int                       # bytes of the archive file
    encrypted: bool = False         # sealed in the container of `backup_crypto.py` (ADR 0022)


@dataclass(frozen=True)
class VerifiedArchive:
    """An archive whose every member was checked and unpacked into the scratch folder `root`."""

    manifest: Dict[str, Any]
    root: Path

    @property
    def kind(self) -> str:
        return str(self.manifest["kind"])

    @property
    def names(self) -> List[str]:
        return sorted(self.manifest["files"])

    def path(self, name: str) -> Path:
        return self.root.joinpath(*name.split("/"))


@dataclass(frozen=True)
class RestoreInfo:
    kind: str
    created_at: str
    database: Path
    chroma_dir: Optional[Path]
    moved_aside: List[Path] = field(default_factory=list)
    foreign_key_violations: int = 0


def default_chroma_dir() -> Path:
    """Where the local vector store lives (`app.rag.vectorstore.CHROMA_DATA_PATH`; a test pins that they are equal)."""
    return ROOT_DIR / "chroma_data"


def default_archive_name(kind: str, moment: datetime, encrypted: bool = False) -> str:
    return f"{kind}-{moment.strftime('%Y%m%dT%H%M%SZ')}.tar.gz" + (".enc" if encrypted else "")


@contextlib.contextmanager
def _crypto_errors() -> Iterator[None]:
    """The container's errors are the tool's: a refusal (exit 1), with the message of the container."""
    try:
        yield
    except backup_crypto.BackupCryptoError as exc:
        raise BackupError(str(exc)) from None


# ----------------------------------------------------------------------------- the archive
def safe_member_name(name: str, kind: str) -> str:
    """`name` itself, if it can only ever be unpacked inside the scratch folder and belongs to a `kind` archive."""
    parts = name.split("/")
    unsafe = (not name or "\\" in name or ":" in name or "\x00" in name or name.startswith("/")
              or any(part in ("", ".", "..") for part in parts))
    if unsafe or not name.startswith(ALLOWED_PREFIXES[kind]):
        raise BackupError(f"the archive holds a member that is not a safe member name of a {kind} backup: {name!r}")
    return name


class _Hashing:
    """A file object that hashes what is read from it."""

    def __init__(self, handle: BinaryIO) -> None:
        self._handle = handle
        self.digest = hashlib.sha256()
        self.count = 0

    def read(self, size: int = -1) -> bytes:
        data = self._handle.read(size)
        self.digest.update(data)
        self.count += len(data)
        return data


def _fingerprint(path: Path) -> Tuple[int, int]:
    stat = path.stat()
    return stat.st_size, stat.st_mtime_ns


def prepare_destination(destination: Path) -> None:
    """The folder of an archive: created for its owner only, and an existing archive is never overwritten."""
    if destination.exists():
        raise BackupError(f"{destination.name} already exists: backups are never overwritten")
    destination.parent.mkdir(parents=True, exist_ok=True, mode=0o700)


def write_archive(destination: Path, kind: str, sources: Mapping[str, Path], details: Mapping[str, Any],
                  clock: Clock = system_clock, *, key: Optional[bytes] = None) -> ArchiveInfo:
    """Pack `sources` (member name -> file) with their checksums. Each file is hashed while it is written, and one that
    changes meanwhile refuses the backup. The archive appears under its name only when it is complete. With a `key` the
    archive is streamed into the encrypting container: the plaintext archive never touches the disk."""
    prepare_destination(destination)
    for name in sources:
        safe_member_name(name, kind)
    created_at = format_timestamp(clock())
    partial = destination.with_name(destination.name + ".part")
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_BINARY", 0)
    listed: Dict[str, Dict[str, Any]] = {}
    try:
        with os.fdopen(os.open(partial, flags, 0o600), "wb") as raw, _crypto_errors():
            sealed = backup_crypto.EncryptingWriter(raw, key) if key is not None else None
            with tarfile.open(fileobj=sealed if sealed is not None else raw, mode="w:gz", compresslevel=1) as tar:
                for name in sorted(sources):
                    path = sources[name]
                    before = _fingerprint(path)
                    info = tar.gettarinfo(str(path), arcname=name)
                    info.mode, info.uid, info.gid, info.uname, info.gname = 0o600, 0, 0, "", ""
                    with path.open("rb") as handle:
                        reader = _Hashing(handle)
                        tar.addfile(info, reader)
                    if _fingerprint(path) != before or reader.count != info.size:
                        raise BackupError(f"{name} changed while it was copied: stop the application and run the backup again")
                    listed[name] = {"sha256": reader.digest.hexdigest(), "size": info.size}
                manifest = {"format": FORMAT_VERSION, "kind": kind, "created_at": created_at, **details, "files": listed}
                data = json.dumps(manifest, indent=2, sort_keys=True).encode("utf-8")
                entry = tarfile.TarInfo(MANIFEST)
                entry.size, entry.mode = len(data), 0o600
                tar.addfile(entry, io.BytesIO(data))
            if sealed is not None:
                sealed.finish()
        os.replace(partial, destination)
    except BaseException:
        with contextlib.suppress(OSError):
            partial.unlink()
        raise
    return ArchiveInfo(destination, kind, created_at, len(listed), destination.stat().st_size, key is not None)


def _read_manifest(tar: tarfile.TarFile, expected_kind: Optional[str]) -> Dict[str, Any]:
    try:
        entry = tar.getmember(MANIFEST)
    except KeyError:
        raise BackupError("not a backup archive: it has no manifest") from None
    if not entry.isreg() or entry.size > MAX_MANIFEST_BYTES:
        raise BackupError("not a backup archive: its manifest is not a regular file of a sensible size")
    handle = tar.extractfile(entry)
    assert handle is not None
    try:
        manifest = json.loads(handle.read().decode("utf-8"))
    except (UnicodeDecodeError, ValueError):
        raise BackupError("not a backup archive: its manifest is not valid JSON") from None
    if not isinstance(manifest, dict) or not isinstance(manifest.get("files"), dict):
        raise BackupError("not a backup archive: its manifest has no list of files")
    if manifest.get("format") != FORMAT_VERSION:
        raise BackupError(f"unsupported backup format version {manifest.get('format')!r}: this tool reads "
                          f"version {FORMAT_VERSION}")
    kind = manifest.get("kind")
    if kind not in ALLOWED_PREFIXES:
        raise BackupError(f"unknown kind of backup {kind!r}")
    if expected_kind is not None and kind != expected_kind:
        raise BackupError(f"this is a {kind} backup, not a {expected_kind} backup: use the {kind} command")
    return manifest


@contextlib.contextmanager
def extracted_archive(archive: Path, expected_kind: Optional[str] = None, work_dir: Optional[Path] = None, *,
                      key: Optional[bytes] = None, allow_unencrypted: bool = False) -> Iterator[VerifiedArchive]:
    """Check `archive` completely and unpack it into a scratch folder that is removed afterwards. Raises `BackupError` for
    anything that is not exactly what `write_archive` writes: unsafe or unlisted or missing members, links, devices, a wrong
    checksum or size, another format version or kind.

    An encrypted archive (recognised by its magic bytes) is first authenticated chunk by chunk into a scratch file; without a
    `key` that is a configuration error, with the wrong key or a damaged file a refusal, and nothing is parsed before it has
    succeeded. While a `key` is configured a plain archive is refused unless `allow_unencrypted` (checksums catch damage, but a
    plain archive cannot be authenticated)."""
    if not archive.is_file():
        raise BackupConfigError(f"backup archive not found: {archive}")
    with contextlib.ExitStack() as stack:
        readable = archive
        if backup_crypto.is_encrypted(archive):
            if key is None:
                raise BackupConfigError("this backup is encrypted: set BACKUP_ENCRYPTION_KEY (or BACKUP_ENCRYPTION_KEY_FILE) to "
                                        "the key it was made with")
            scratch = Path(stack.enter_context(tempfile.TemporaryDirectory(prefix=".decrypt-", dir=work_dir)))
            readable = scratch / "archive.tar.gz"
            with _crypto_errors():
                backup_crypto.decrypt_file(archive, readable, key)
        elif key is not None and not allow_unencrypted:
            raise BackupError("this archive is not encrypted, but a backup encryption key is configured, and a plain archive cannot "
                              "be authenticated: restore it only if you trust where it came from, with --allow-unencrypted")
        try:
            tar = tarfile.open(readable, "r:gz")
        except (tarfile.TarError, OSError, EOFError):
            raise BackupError("not a backup archive: it cannot be read as a .tar.gz") from None
        stack.enter_context(tar)
        try:
            manifest = _read_manifest(tar, expected_kind)
            kind = manifest["kind"]
            listed: Dict[str, Any] = manifest["files"]
            members = [m for m in tar.getmembers() if m.name != MANIFEST]
            seen = set()
            for member in members:
                safe_member_name(member.name, kind)
                if not member.isreg():
                    raise BackupError(f"{member.name!r} is not a regular file (links and devices are never restored)")
                if member.name in seen:
                    raise BackupError(f"{member.name!r} appears twice in the archive")
                seen.add(member.name)
                if member.name not in listed:
                    raise BackupError(f"{member.name!r} is in the archive but not listed in its manifest")
            for name in listed:
                safe_member_name(name, kind)
                if name not in seen:
                    raise BackupError(f"{name!r} is listed in the manifest but missing from the archive")
            root = Path(stack.enter_context(tempfile.TemporaryDirectory(prefix=".restore-", dir=work_dir)))
            for member in members:
                expected = listed[member.name]
                target = root.joinpath(*member.name.split("/"))
                target.parent.mkdir(parents=True, exist_ok=True)
                source = tar.extractfile(member)
                assert source is not None
                digest, size = hashlib.sha256(), 0
                with target.open("wb") as out:
                    for block in iter(lambda: source.read(1024 * 1024), b""):
                        digest.update(block)
                        size += len(block)
                        out.write(block)
                if digest.hexdigest() != expected.get("sha256") or size != expected.get("size"):
                    raise BackupError(f"checksum mismatch: {member.name!r} is not what was backed up (damaged or altered)")
        except (tarfile.TarError, OSError, EOFError):
            raise BackupError("not a backup archive: it is damaged and cannot be read to the end") from None
        yield VerifiedArchive(manifest, root)


def verify_archive(archive: Path, expected_kind: Optional[str] = None, *, key: Optional[bytes] = None,
                   allow_unencrypted: bool = False) -> ArchiveInfo:
    """Read every member and compare it with the manifest (an encrypted archive is authenticated first). Changes nothing."""
    with extracted_archive(archive, expected_kind, key=key, allow_unencrypted=allow_unencrypted) as ok:
        return ArchiveInfo(archive, ok.kind, str(ok.manifest.get("created_at", "")), len(ok.names), archive.stat().st_size,
                           backup_crypto.is_encrypted(archive))


# ----------------------------------------------------------------------------- SQLite and Chroma: backup
def resolve_sqlite_sources(*, source: Optional[Path], chroma_dir: Optional[Path],
                           no_chroma: bool) -> Tuple[Path, Optional[Path]]:
    """What a SQLite backup copies. Nothing is guessed: an install that keeps its data elsewhere is refused with the reason."""
    if source is None:
        if get_database_url() is not None:
            raise BackupConfigError("DATABASE_URL is set: this installation keeps its data in PostgreSQL (use the postgres "
                                    "command). To back up an old SQLite file, name it with --source")
        source = Path(get_db_path())
    if no_chroma:
        return source, None
    if chroma_dir is None:
        if is_chroma_server_set():
            raise BackupConfigError("CHROMA_SERVER_URL is set: the vectors live on a Chroma server, which this tool does not "
                                    "back up (back up that server's volume) and pass --no-chroma")
        if get_database_url() is not None:
            raise BackupConfigError("DATABASE_URL is set: the vectors are in PostgreSQL, not in a Chroma folder. Pass "
                                    "--no-chroma, or name the folder with --chroma-dir")
        chroma_dir = default_chroma_dir()
    if not chroma_dir.is_dir():
        raise BackupConfigError(f"vector store folder not found: {chroma_dir} (pass --no-chroma if there are no vectors)")
    return source, chroma_dir


def _copy_database(source: Path, copy: Path) -> None:
    """A consistent snapshot of `source`, taken through a read-only connection."""
    try:
        reader = sqlite3.connect(f"{source.resolve().as_uri()}?mode=ro", uri=True, timeout=30)
    except sqlite3.Error as exc:
        raise BackupError(f"cannot read the database {source.name}: {type(exc).__name__}") from None
    try:
        writer = sqlite3.connect(copy)
        try:
            reader.backup(writer)
            if writer.execute("PRAGMA integrity_check").fetchall() != [("ok",)]:
                raise BackupError(f"the database {source.name} fails SQLite's integrity check: it is not backed up")
        except sqlite3.Error as exc:
            raise BackupError(f"cannot read the database {source.name} (is it a SQLite file?): {type(exc).__name__}") from None
        finally:
            writer.close()
    finally:
        reader.close()


def _walk_files(folder: Path) -> Dict[str, Path]:
    found: Dict[str, Path] = {}
    for current, dirs, files in os.walk(folder, followlinks=False):
        for entry in [*dirs, *files]:
            full = os.path.join(current, entry)
            if os.path.islink(full):
                raise BackupError(f"{full} is a symbolic link: the vector store is not copied (a link could pull in a file "
                                  "from anywhere)")
        for entry in files:
            path = Path(current, entry)
            found[PurePosixPath(*path.relative_to(folder).parts).as_posix()] = path
    return found


def _snapshot(files: Mapping[str, Path]) -> Dict[str, Tuple[int, int]]:
    return {name: _fingerprint(path) for name, path in files.items()}


def backup_sqlite(destination: Path, *, source: Path, chroma_dir: Optional[Path],
                  clock: Clock = system_clock, key: Optional[bytes] = None) -> ArchiveInfo:
    """Archive the SQLite file `source` and, when named, Chroma's folder, into `destination` (a new file), encrypted when a
    `key` is given."""
    if not source.is_file():
        raise BackupConfigError(f"database file not found: {source}")
    prepare_destination(destination)
    with tempfile.TemporaryDirectory(prefix=".backup-", dir=destination.parent) as work:
        copy = Path(work) / "database.db"
        sources: Dict[str, Path] = {SQLITE_MEMBER: copy}
        vectors: Dict[str, Path] = {}
        if chroma_dir is not None:
            vectors = _walk_files(chroma_dir)
            sources.update({CHROMA_PREFIX + name: path for name, path in vectors.items()})
        before = _snapshot(vectors)
        _copy_database(source, copy)
        info = write_archive(destination, "sqlite", sources, {"chroma": chroma_dir is not None}, clock, key=key)
        if chroma_dir is not None and (_walk_files(chroma_dir).keys() != vectors.keys() or _snapshot(vectors) != before):
            destination.unlink()
            raise BackupError("the vector store changed while it was copied: stop the application and the worker and run "
                              "the backup again")
    logger.info("backup_written kind=sqlite archive=%s files=%s bytes=%s encrypted=%s", destination.name, info.files, info.size,
                info.encrypted)
    return info


# ----------------------------------------------------------------------------- SQLite and Chroma: restore
def _aside_path(path: Path, stamp: str) -> Path:
    candidate = path.with_name(f"{path.name}.before-restore-{stamp}")
    number = 1
    while candidate.exists():
        number += 1
        candidate = path.with_name(f"{path.name}.before-restore-{stamp}-{number}")
    return candidate


def _check_database(path: Path) -> int:
    """`PRAGMA integrity_check` must say ok; returns the number of foreign key violations."""
    try:
        conn = sqlite3.connect(f"{path.resolve().as_uri()}?mode=ro", uri=True)
    except sqlite3.Error as exc:
        raise BackupError(f"the restored database cannot be opened: {type(exc).__name__}") from None
    try:
        if conn.execute("PRAGMA integrity_check").fetchall() != [("ok",)]:
            raise BackupError("the database in the archive fails SQLite's integrity check: nothing was changed")
        return len(conn.execute("PRAGMA foreign_key_check").fetchall())
    except sqlite3.Error as exc:
        raise BackupError(f"the database in the archive cannot be checked: {type(exc).__name__}") from None
    finally:
        conn.close()


def restore_sqlite(archive: Path, *, target: Path, chroma_dir: Optional[Path], skip_chroma: bool = False,
                   force: bool = False, work_dir: Optional[Path] = None, clock: Clock = system_clock,
                   key: Optional[bytes] = None, allow_unencrypted: bool = False) -> RestoreInfo:
    """Put the database (and, unless `skip_chroma`, the vector store) of `archive` in place of `target` / `chroma_dir`."""
    with extracted_archive(archive, "sqlite", work_dir, key=key, allow_unencrypted=allow_unencrypted) as ok:
        has_chroma = bool(ok.manifest.get("chroma"))
        if has_chroma and chroma_dir is None and not skip_chroma:
            raise BackupError("the archive holds a vector store: name the folder to restore it to (--chroma-dir) or pass "
                              "--no-chroma to leave the vectors out")
        if not has_chroma and chroma_dir is not None:
            raise BackupError("the archive holds no vector store, but a folder was named for it")
        restore_vectors = has_chroma and not skip_chroma
        old_files = [p for p in (target, *(target.with_name(target.name + s) for s in ("-wal", "-shm", "-journal")))
                     if p.exists()]
        old_vectors = chroma_dir is not None and restore_vectors and chroma_dir.exists() and any(chroma_dir.iterdir())
        if (old_files or old_vectors) and not force:
            raise BackupError("the restore target already exists (" + ", ".join(
                [p.name for p in old_files] + ([chroma_dir.name] if old_vectors and chroma_dir is not None else []))
                + "): nothing was changed. Run it again with --force to move it aside and restore")
        _check_database(ok.path(SQLITE_MEMBER))

        target.parent.mkdir(parents=True, exist_ok=True)
        new_db = target.with_name(target.name + ".restore-tmp")
        new_vectors = None if chroma_dir is None or not restore_vectors else chroma_dir.with_name(chroma_dir.name + ".restore-tmp")
        stamp = clock().strftime("%Y%m%dT%H%M%SZ")
        moved: List[Tuple[Path, Path]] = []
        placed: List[Path] = []
        try:
            shutil.copyfile(ok.path(SQLITE_MEMBER), new_db)
            os.chmod(new_db, 0o600)
            if new_vectors is not None:
                if new_vectors.exists():
                    raise BackupError(f"{new_vectors.name} is left over from an interrupted restore: remove it first")
                shutil.copytree(ok.root / "chroma", new_vectors)
            violations = _check_database(new_db)
            to_move = old_files + ([chroma_dir] if old_vectors and chroma_dir is not None else [])
            for path in to_move:
                aside = _aside_path(path, stamp)
                os.replace(path, aside)
                moved.append((path, aside))
            os.replace(new_db, target)
            placed.append(target)
            if new_vectors is not None and chroma_dir is not None:
                os.replace(new_vectors, chroma_dir)
                placed.append(chroma_dir)
        except BaseException as exc:
            _roll_back(placed, moved, [new_db] + ([new_vectors] if new_vectors is not None else []))
            if isinstance(exc, BackupError):
                raise
            if isinstance(exc, (OSError, shutil.Error)):
                raise BackupError(f"the restore failed ({type(exc).__name__}) and was rolled back: nothing was changed") from None
            raise
    logger.info("restore_done kind=sqlite archive=%s moved_aside=%s", archive.name, len(moved))
    return RestoreInfo("sqlite", str(ok.manifest.get("created_at", "")), target, chroma_dir if restore_vectors else None,
                       [aside for _, aside in moved], violations)


def _roll_back(placed: Sequence[Path], moved: Sequence[Tuple[Path, Path]], leftovers: Sequence[Path]) -> None:
    """Undo a half-finished swap: remove what was put in place, bring back what was moved aside, delete the scratch copies."""
    for path in reversed(placed):
        _remove(path)
    for original, aside in reversed(moved):
        with contextlib.suppress(OSError):
            os.replace(aside, original)
    for path in leftovers:
        _remove(path)


def _remove(path: Path) -> None:
    with contextlib.suppress(OSError):
        if path.is_dir():
            shutil.rmtree(path)
        elif path.exists():
            path.unlink()

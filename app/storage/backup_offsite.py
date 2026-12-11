"""The optional copy of a backup off the host, with `rclone` (ADR 0022).

`rclone` is an external program, like `pg_dump`: nothing here is a Python dependency. The remote is one that rclone already knows
(`BACKUP_OFFSITE_REMOTE=<remote>:<path>`); its credentials stay in rclone's own configuration or in `RCLONE_*` variables of the
scheduler's shell, never in `.env`, an argument, a log line or an archive.

- Only an **encrypted** archive is ever sent: the remote is a place the operator does not control as tightly as the host.
- Only two rclone commands are ever run on the remote, `copyto --immutable` (it never overwrites a file) and `lsjson` (to compare
  the size of the copy with the local file), plus `version` (a check that rclone runs). Never `delete`, `sync`, `purge` or
  `move`: the credential needs write access only, so a stolen one cannot erase the history. What expires on the remote is the
  bucket's lifecycle rule, not this tool.
- rclone gets the scheduler's environment minus every setting of this application and of the backup (`BACKUP_*`, `PG*`,
  `DATABASE_URL`, `ERASURE_KEY`, `GEMINI_*`, `AUTH_*`, `SMTP_*`, `TWILIO_*`, `POSTGRES_*`, `TEST_*`): it needs `RCLONE_*`, its proxy and
  `HOME`, nothing of ours. What rclone prints can quote paths, so it is logged at DEBUG only and never put in an error.
"""
from __future__ import annotations

import json
import logging
import os
import subprocess
from pathlib import Path
from typing import Callable, Dict, List, Mapping, NamedTuple, Optional, Sequence

from app.storage import backup_crypto
from app.storage.backup import BackupConfigError, BackupError

logger = logging.getLogger(__name__)

RCLONE = "rclone"
ALLOWED_COMMANDS = ("copyto", "lsjson", "version")
WITHHELD_PREFIXES = ("BACKUP_", "PG", "GEMINI_", "AUTH_", "SMTP_", "TWILIO_", "ERASURE_", "POSTGRES_", "TEST_")
WITHHELD_NAMES = ("DATABASE_URL",)
MAX_STDERR = 400


class Completed(NamedTuple):
    returncode: int
    stdout: bytes
    stderr: str


Runner = Callable[[Sequence[str], Mapping[str, str]], Completed]


def run_rclone(argv: Sequence[str], env: Mapping[str, str]) -> Completed:
    """Run one rclone command and return what it said."""
    try:
        done = subprocess.run(list(argv), env=dict(env), stdin=subprocess.DEVNULL, capture_output=True, check=False)
    except FileNotFoundError:
        raise BackupConfigError(f"{RCLONE!r} was not found: install rclone and configure the remote, or unset "
                                "BACKUP_OFFSITE_REMOTE") from None
    return Completed(done.returncode, done.stdout or b"", (done.stderr or b"").decode("utf-8", errors="replace"))


def environment_for_rclone(environ: Mapping[str, str]) -> Dict[str, str]:
    """`environ` without any setting of this application or of the backup."""
    return {name: value for name, value in environ.items()
            if not name.upper().startswith(WITHHELD_PREFIXES) and name.upper() not in WITHHELD_NAMES}


def destination_for(remote: str, archive_name: str) -> str:
    """`<remote>:<path>` and a file name: where the archive goes."""
    if remote.endswith(":"):
        return remote + archive_name
    return remote.rstrip("/") + "/" + archive_name


def _call(runner: Runner, env: Mapping[str, str], command: str, *args: str) -> Completed:
    if command not in ALLOWED_COMMANDS:                      # a guard against a future edit: nothing else is ever run
        raise ValueError(f"rclone {command} is not one of the commands this tool may run")
    done = runner([RCLONE, command, *args], env)
    if done.stderr.strip():
        logger.debug("rclone_messages command=%s %s", command, done.stderr.strip()[:MAX_STDERR])
    return done


def push(archive: Path, remote: str, *, runner: Optional[Runner] = None,
         environ: Optional[Mapping[str, str]] = None) -> None:
    """Copy the encrypted `archive` to `remote` and check that the remote holds a file of the same size. Raises `BackupError`
    when the archive is not encrypted, the copy fails, or the size is not what was sent; the local archive is never touched."""
    if not backup_crypto.is_encrypted(archive):
        raise BackupError("only an encrypted archive is ever sent off the host: this one is not (or not readable)")
    active = runner if runner is not None else run_rclone
    env = environment_for_rclone(os.environ if environ is None else environ)
    destination = destination_for(remote, archive.name)
    size = archive.stat().st_size
    copied = _call(active, env, "copyto", "--immutable", str(archive), destination)
    if copied.returncode != 0:
        raise BackupError(f"rclone copyto failed (exit {copied.returncode}): the archive was not copied to the remote "
                          "(LOG_LEVEL=DEBUG shows rclone's messages)")
    listed = _call(active, env, "lsjson", destination)
    if listed.returncode != 0:
        raise BackupError(f"could not check the copy on the remote (rclone lsjson exit {listed.returncode})")
    try:
        entries = json.loads(listed.stdout.decode("utf-8"))
    except (UnicodeDecodeError, ValueError):
        entries = None
    sizes: List[object] = []
    if isinstance(entries, list):
        sizes = [entry.get("Size") for entry in entries if isinstance(entry, dict) and not entry.get("IsDir")]
    if not isinstance(entries, list) or len(entries) != 1 or sizes != [size]:
        raise BackupError("the copy on the remote is not the size of the archive (or cannot be listed): do not rely on it")
    logger.info("offsite_copied archive=%s bytes=%s", archive.name, size)


def make_offsite(remote: str, *, runner: Optional[Runner] = None,
                 environ: Optional[Mapping[str, str]] = None) -> Callable[[Path], None]:
    """The copy function of a run for `remote`. Checks first that rclone runs, so that a missing program stops the run before a
    backup is taken (a configuration error, exit 2)."""
    active = runner if runner is not None else run_rclone
    env_source = os.environ if environ is None else environ
    done = _call(active, environment_for_rclone(env_source), "version")
    if done.returncode != 0:
        raise BackupConfigError(f"rclone did not run (`rclone version` exit {done.returncode}): install it, or unset "
                                "BACKUP_OFFSITE_REMOTE")

    def send(archive: Path) -> None:
        push(archive, remote, runner=active, environ=env_source)
    return send


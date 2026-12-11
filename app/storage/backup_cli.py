"""Command line of the backup tool (ADR 0019, ADR 0022).

    python -m app.storage.backup_cli sqlite backup  [--output-dir DIR] [--source FILE] [--chroma-dir DIR | --no-chroma]
    python -m app.storage.backup_cli sqlite verify  ARCHIVE [--allow-unencrypted]
    python -m app.storage.backup_cli sqlite restore ARCHIVE [--target FILE] [--chroma-dir DIR | --no-chroma] [--force]
                                                            [--allow-unencrypted]

    python -m app.storage.backup_cli postgres backup     [--output-dir DIR]
    python -m app.storage.backup_cli postgres verify     ARCHIVE [--allow-unencrypted]
    python -m app.storage.backup_cli postgres restore    ARCHIVE [--target-database NAME] [--create-target] [--replace]
                                                                 [--allow-unencrypted]
    python -m app.storage.backup_cli postgres verify-rls [--database NAME]

    python -m app.storage.backup_cli sqlite run   [--output-dir DIR] [--source FILE] [--chroma-dir DIR | --no-chroma]
                                                  [--allow-unencrypted]
    python -m app.storage.backup_cli postgres run [--output-dir DIR] [--allow-unencrypted]

    python -m app.storage.backup_cli prune [--output-dir DIR] [--dry-run]

`run` is the entry point of a host scheduler (cron, a systemd timer, Task Scheduler): backup, verify it, copy it off the host
(BACKUP_OFFSITE_REMOTE), prune (BACKUP_RETENTION_*), then write `<output-dir>/.last-success-<kind>`; it needs a key unless
`--allow-unencrypted`. `prune` applies BACKUP_RETENTION_COUNT / BACKUP_RETENTION_DAYS to the archives of a folder (ADR 0022): it deletes only archives it
verified, always keeps the newest valid one, and never touches a file it could not verify (exit 1 when a kind has none valid).

With `BACKUP_ENCRYPTION_KEY` (or `BACKUP_ENCRYPTION_KEY_FILE`, a path) a backup is written encrypted (`*.tar.gz.enc`) and
`verify` / `restore` authenticate it first; without a key a backup stays plain, with a warning. While a key is set a plain archive
is refused unless `--allow-unencrypted` is given. The key and any `RCLONE_*` / AWS credential must not be defined in `.env`:
compose would hand them to the application containers, so the tool refuses to start (exit 2).

The postgres commands connect as the database administrator named by BACKUP_DATABASE_URL (never the application's
DATABASE_URL) and run `pg_dump`, `pg_restore` and `psql` on this machine, or inside the container of the compose stack with
`--docker-service postgres` (`--compose-file` for each compose file in use), or in any container with `--docker-container`.

Stop the application, the API, the workers and the alerts CLI before a backup of the vector store and before every restore.
Exit codes, as for `python -m app.storage.migrate`: 0 success, 1 refused or failed (the message says why; nothing was
changed), 2 it could not start (configuration, a missing source). This is an entry point: with `migrate.py`, the only
module of `app.storage` that configures logging.
"""
from __future__ import annotations

import argparse
import logging
import re
from pathlib import Path
from typing import Callable, Optional, Sequence

from app.config import (ROOT_DIR, get_backup_database_url, get_backup_encryption_key, get_backup_offsite_remote,
                        get_backup_retention, get_database_url, get_db_path)
from app.logging_config import configure_logging
from app.storage import backup, backup_offsite, backup_retention, backup_run, pg_backup
from app.storage.backup import BackupConfigError, BackupError
from app.storage.clock import system_clock
from app.storage.errors import StorageError
from app.storage.pg_schema import PROTECTED_TABLES

# Fixed name, not __name__: under `python -m` __name__ is "__main__", which is outside the `app` logger tree.
logger = logging.getLogger("app.storage.backup_cli")

ENV_FILE = ROOT_DIR / ".env"

AFTER_RESTORE = (
    "restore_next_steps: keep `beat` and the worker stopped and ALERT_DISPATCH_TIME unset until you have run "
    "`python -m app.alerts.run --all-tenants --dry-run`: an alert sent after this backup is not in the restored log and "
    "would be sent again. Jobs that were running are failed by the stale-job check once the worker starts.")


SECRET_SETTINGS = re.compile(
    r"^\s*(?:export\s+)?(BACKUP_ENCRYPTION_KEY|RCLONE_[A-Za-z0-9_]*|AWS_ACCESS_KEY_ID|AWS_SECRET_ACCESS_KEY|AWS_SESSION_TOKEN)\s*=",
    re.MULTILINE)


def _refuse_backup_secrets_in_env_file() -> None:
    """The encryption key and the off-host credentials (ADR 0022) must not be in `.env` either: compose hands that file to the
    application containers. Only the name of the setting is looked for and reported; no value is read into a message. The
    key's file path (`BACKUP_ENCRYPTION_KEY_FILE`) is not the secret and is allowed."""
    try:
        text = ENV_FILE.read_text(encoding="utf-8")
    except OSError:
        return
    found = SECRET_SETTINGS.search(text)
    if found:
        raise BackupConfigError(f".env defines {found.group(1)}, and docker compose would pass it to the application containers, "
                                "which must never hold a backup secret. Remove it from .env and set it in the shell (or a "
                                "root-only file) that runs the backup")


def _key() -> Optional[bytes]:
    """The backup encryption key of the configuration (`None`: unset). A bad setting is a `ValueError`: exit 2."""
    return get_backup_encryption_key()


def _sqlite_backup(args: argparse.Namespace) -> int:
    source, chroma = backup.resolve_sqlite_sources(
        source=args.source, chroma_dir=args.chroma_dir, no_chroma=args.no_chroma)
    key = _key()
    if key is None:
        logger.warning("backup_unencrypted: no BACKUP_ENCRYPTION_KEY is set, so the archive holds personal data in clear text")
    destination = args.output_dir / backup.default_archive_name("sqlite", system_clock(), encrypted=key is not None)
    backup.backup_sqlite(destination, source=source, chroma_dir=chroma, key=key)
    logger.info("backup_done archive=%s", destination)
    return 0


def _sqlite_restore(args: argparse.Namespace) -> int:
    target = args.target if args.target is not None else Path(get_db_path())
    backup.restore_sqlite(args.archive, target=target, chroma_dir=args.chroma_dir, skip_chroma=args.no_chroma,
                          force=args.force, key=_key(), allow_unencrypted=args.allow_unencrypted)
    logger.warning(AFTER_RESTORE)
    return 0


def _refuse_administrator_url_in_env_file() -> None:
    """`docker compose` hands every setting of `.env` to the application containers (`env_file`): the administrator's password
    must not be one of them. Only the name of the setting is looked for; no value is read into a message."""
    try:
        text = ENV_FILE.read_text(encoding="utf-8")
    except OSError:
        return
    if re.search(r"^\s*(export\s+)?BACKUP_DATABASE_URL\s*=", text, re.MULTILINE):
        raise BackupConfigError(".env defines BACKUP_DATABASE_URL, and docker compose would pass it to the application "
                                "containers, which must never hold the administrator's password. Remove it from .env and "
                                "export it in the shell that runs the backup")


def _pg_tools(args: argparse.Namespace) -> pg_backup.PgTools:
    _refuse_administrator_url_in_env_file()
    url = get_backup_database_url()
    if url is None:
        raise BackupConfigError("BACKUP_DATABASE_URL is not set: it names the database administrator (not the application's "
                                "DATABASE_URL)")
    if url == get_database_url():
        raise BackupConfigError("BACKUP_DATABASE_URL is the application's own DATABASE_URL: a backup needs the administrator "
                                "(the application's role is bound by row-level security)")
    return pg_backup.PgTools(pg_backup.parse_url(url),
                             pg_backup.Launcher(args.docker_service, tuple(args.compose_file), args.docker_container))


def _postgres_backup(args: argparse.Namespace) -> int:
    tools = _pg_tools(args)
    key = _key()
    if key is None:
        logger.warning("backup_unencrypted: no BACKUP_ENCRYPTION_KEY is set, so the archive holds personal data in clear text")
    destination = args.output_dir / backup.default_archive_name("postgres", system_clock(), encrypted=key is not None)
    pg_backup.backup_postgres(destination, tools, key=key)
    logger.info("backup_done archive=%s", destination)
    return 0


def _postgres_restore(args: argparse.Namespace) -> int:
    pg_backup.restore_postgres(args.archive, _pg_tools(args), target_database=args.target_database,
                               create_target=args.create_target, replace=args.replace, key=_key(),
                               allow_unencrypted=args.allow_unencrypted)
    logger.warning(AFTER_RESTORE)
    return 0


def _postgres_verify_rls(args: argparse.Namespace) -> int:
    tools = _pg_tools(args)
    database = tools.account.database if args.database is None else args.database
    problems = pg_backup.verify_row_security(tools, database)
    for problem in problems:
        logger.error("row_security_problem %s", problem)
    if not problems:
        logger.info("row_security_ok database=%s tables=%s", database, len(PROTECTED_TABLES))
    return 1 if problems else 0


def _sqlite_run(args: argparse.Namespace) -> int:
    source, chroma = backup.resolve_sqlite_sources(
        source=args.source, chroma_dir=args.chroma_dir, no_chroma=args.no_chroma)
    key, (days, count), remote = _key(), get_backup_retention(), get_backup_offsite_remote()
    offsite = backup_offsite.make_offsite(remote) if remote is not None else None

    def step(destination: Path) -> backup.ArchiveInfo:
        return backup.backup_sqlite(destination, source=source, chroma_dir=chroma, clock=system_clock, key=key)

    backup_run.run_scheduled(kind="sqlite", output_dir=args.output_dir, backup_step=step, key=key, days=days, count=count,
                             remote=remote, allow_unencrypted=args.allow_unencrypted, offsite=offsite, clock=system_clock)
    return 0


def _postgres_run(args: argparse.Namespace) -> int:
    tools = _pg_tools(args)
    key, (days, count), remote = _key(), get_backup_retention(), get_backup_offsite_remote()
    offsite = backup_offsite.make_offsite(remote) if remote is not None else None

    def step(destination: Path) -> backup.ArchiveInfo:
        return pg_backup.backup_postgres(destination, tools, system_clock, key=key)

    backup_run.run_scheduled(kind="postgres", output_dir=args.output_dir, backup_step=step, key=key, days=days, count=count,
                             remote=remote, allow_unencrypted=args.allow_unencrypted, offsite=offsite, clock=system_clock)
    return 0


def _prune(args: argparse.Namespace) -> int:
    days, count = get_backup_retention()
    report = backup_retention.prune(args.output_dir, key=_key(), now=system_clock(), days=days, count=count, dry_run=args.dry_run)
    return 0 if report.ok else 1


def _verify(args: argparse.Namespace) -> int:
    info = backup.verify_archive(args.archive, args.store, key=_key(), allow_unencrypted=args.allow_unencrypted)
    logger.info("archive_ok kind=%s created_at=%s files=%s encrypted=%s", info.kind, info.created_at, info.files, info.encrypted)
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="python -m app.storage.backup_cli", description=__doc__.split("\n\n")[0])
    stores = parser.add_subparsers(dest="store", required=True)

    sqlite = stores.add_parser("sqlite", help="SQLite database file and Chroma folder").add_subparsers(
        dest="action", required=True)
    make = sqlite.add_parser("backup", help="write a new archive")
    make.add_argument("--output-dir", type=Path, default=Path("backups"), help="folder for the archive (default: backups/)")
    make.add_argument("--source", type=Path, help="database file (default: ASSISTANT_DB_PATH)")
    _vector_options(make)
    make.set_defaults(run=_sqlite_backup)
    run_sqlite = sqlite.add_parser("run", help="scheduled run: backup, verify, copy off the host, prune, mark")
    run_sqlite.add_argument("--output-dir", type=Path, default=Path("backups"), help="folder of the archives (default: backups/)")
    run_sqlite.add_argument("--source", type=Path, help="database file (default: ASSISTANT_DB_PATH)")
    _vector_options(run_sqlite)
    run_sqlite.set_defaults(run=_sqlite_run)
    check = sqlite.add_parser("verify", help="read every member of an archive and compare it with its manifest")
    check.add_argument("archive", type=Path)
    check.set_defaults(run=_verify)
    put = sqlite.add_parser("restore", help="restore an archive (a target that exists is moved aside, with --force)")
    put.add_argument("archive", type=Path)
    put.add_argument("--target", type=Path, help="database file to write (default: ASSISTANT_DB_PATH)")
    put.add_argument("--force", action="store_true", help="move an existing database or vector folder aside, then restore")
    _vector_options(put)
    put.set_defaults(run=_sqlite_restore)

    postgres = stores.add_parser("postgres", help="PostgreSQL database (pg_dump / pg_restore / psql)").add_subparsers(
        dest="action", required=True)
    pg_make = postgres.add_parser("backup", help="write a new archive of the whole database")
    pg_make.add_argument("--output-dir", type=Path, default=Path("backups"), help="folder for the archive (default: backups/)")
    pg_make.set_defaults(run=_postgres_backup)
    pg_run = postgres.add_parser("run", help="scheduled run: backup, verify, copy off the host, prune, mark")
    pg_run.add_argument("--output-dir", type=Path, default=Path("backups"), help="folder of the archives (default: backups/)")
    pg_run.set_defaults(run=_postgres_run)
    pg_check = postgres.add_parser("verify", help="read every member of an archive and compare it with its manifest")
    pg_check.add_argument("archive", type=Path)
    pg_check.set_defaults(run=_verify)
    pg_put = postgres.add_parser("restore", help="restore an archive into an empty database (stop the services first)")
    pg_put.add_argument("archive", type=Path)
    pg_put.add_argument("--target-database", help="database to restore into (default: the one in BACKUP_DATABASE_URL)")
    pg_put.add_argument("--create-target", action="store_true", help="create the database first (it must not exist)")
    pg_put.add_argument("--replace", action="store_true", help="overwrite the objects of a database that holds tables")
    pg_put.set_defaults(run=_postgres_restore)
    pg_rls = postgres.add_parser("verify-rls", help="check row-level security of a database (reads the catalog only)")
    pg_rls.add_argument("--database", help="database to check (default: the one in BACKUP_DATABASE_URL)")
    pg_rls.set_defaults(run=_postgres_verify_rls)
    prune = stores.add_parser("prune", help="delete the archives the retention rules release (verified ones only)")
    prune.add_argument("--output-dir", type=Path, default=Path("backups"), help="folder of the archives (default: backups/)")
    prune.add_argument("--dry-run", action="store_true", help="say what would be deleted, delete nothing")
    prune.set_defaults(run=_prune)
    for command in (check, put, pg_check, pg_put):
        command.add_argument("--allow-unencrypted", action="store_true",
                             help="accept a plain archive although a backup encryption key is set (it cannot be authenticated)")
    for command in (run_sqlite, pg_run):
        command.add_argument("--allow-unencrypted", action="store_true",
                             help="run without a backup encryption key: the archives hold personal data in clear text")
    for command in (pg_make, pg_run, pg_put, pg_rls):
        command.add_argument("--docker-service", help="run the PostgreSQL programs in this service of the compose project")
        command.add_argument("--compose-file", action="append", default=[], help="a compose file of the project (repeatable)")
        command.add_argument("--docker-container", help="run them in this container (docker exec) instead of a compose service")
    return parser


def _vector_options(parser: argparse.ArgumentParser) -> None:
    group = parser.add_mutually_exclusive_group()
    group.add_argument("--chroma-dir", type=Path, help="Chroma folder (backup default: the project's chroma_data/)")
    group.add_argument("--no-chroma", action="store_true", help="leave the vector store out")


def main(argv: Optional[Sequence[str]] = None) -> int:
    args = build_parser().parse_args(argv)
    configure_logging()
    run: Callable[[argparse.Namespace], int] = args.run
    try:
        _refuse_backup_secrets_in_env_file()
        return run(args)
    except BackupConfigError as exc:
        logger.error("backup_not_started: %s", exc)
        return 2
    except BackupError as exc:
        logger.error("backup_refused: %s", exc)
        return 1
    except (StorageError, ValueError) as exc:               # configuration messages never contain a URL (app.config)
        logger.error("backup_not_started: %s", exc)
        return 2
    except Exception as exc:  # noqa: BLE001 - an unexpected message may quote data: only its class is reported
        logger.error("backup_failed error=%s (LOG_LEVEL=DEBUG shows the details)", type(exc).__name__)
        logger.debug("backup_failed_details", exc_info=True)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())

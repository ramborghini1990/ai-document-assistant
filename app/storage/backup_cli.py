"""Command line of the backup tool (ADR 0019).

    python -m app.storage.backup_cli sqlite backup  [--output-dir DIR] [--source FILE] [--chroma-dir DIR | --no-chroma]
    python -m app.storage.backup_cli sqlite verify  ARCHIVE
    python -m app.storage.backup_cli sqlite restore ARCHIVE [--target FILE] [--chroma-dir DIR | --no-chroma] [--force]

    python -m app.storage.backup_cli postgres backup     [--output-dir DIR]
    python -m app.storage.backup_cli postgres verify     ARCHIVE
    python -m app.storage.backup_cli postgres restore    ARCHIVE [--target-database NAME] [--create-target] [--replace]
    python -m app.storage.backup_cli postgres verify-rls [--database NAME]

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

from app.config import ROOT_DIR, get_backup_database_url, get_database_url, get_db_path
from app.logging_config import configure_logging
from app.storage import backup, pg_backup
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


def _sqlite_backup(args: argparse.Namespace) -> int:
    source, chroma = backup.resolve_sqlite_sources(
        source=args.source, chroma_dir=args.chroma_dir, no_chroma=args.no_chroma)
    destination = args.output_dir / backup.default_archive_name("sqlite", system_clock())
    backup.backup_sqlite(destination, source=source, chroma_dir=chroma)
    logger.info("backup_done archive=%s", destination)
    return 0


def _sqlite_restore(args: argparse.Namespace) -> int:
    target = args.target if args.target is not None else Path(get_db_path())
    backup.restore_sqlite(args.archive, target=target, chroma_dir=args.chroma_dir, skip_chroma=args.no_chroma,
                          force=args.force)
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
    destination = args.output_dir / backup.default_archive_name("postgres", system_clock())
    pg_backup.backup_postgres(destination, tools)
    logger.info("backup_done archive=%s", destination)
    return 0


def _postgres_restore(args: argparse.Namespace) -> int:
    pg_backup.restore_postgres(args.archive, _pg_tools(args), target_database=args.target_database,
                               create_target=args.create_target, replace=args.replace)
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


def _verify(args: argparse.Namespace) -> int:
    info = backup.verify_archive(args.archive, args.store)
    logger.info("archive_ok kind=%s created_at=%s files=%s", info.kind, info.created_at, info.files)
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
    for command in (pg_make, pg_put, pg_rls):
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

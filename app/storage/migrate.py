"""One-time cut-over of the repository tables from SQLite to PostgreSQL (ADR 0005).

    python -m app.storage.migrate --dry-run     # check and count, write nothing
    python -m app.storage.migrate               # copy, verify, commit

Source: `ASSISTANT_DB_PATH`, opened read-only. Target: `DATABASE_URL`. Add-only and all or nothing: a missing row is
inserted, an identical row is skipped, and an invalid source row, a differing target row or a failed read-back leaves
the target without any new row. Stop the application, the API, the workers and the alerts CLI before running it.

Exit codes: 0 success, 1 blocked or rolled back, 2 the migration could not start (configuration, source, connection).
This is an entry point: the only module of `app.storage` that configures logging.
"""
from __future__ import annotations

import argparse
import logging
from collections import Counter
from dataclasses import dataclass
from typing import Callable, Dict, List, Optional, Protocol, Sequence, Set

from app.config import get_database_url, get_db_path, get_default_tenant_id
from app.logging_config import configure_logging
from app.storage import migration_plan as mp
from app.storage.errors import MigrationRolledBack, StorageError
from app.storage.pg_connection import Connect, PgSession, connection
from app.storage.pg_migrate import PostgresMigrationTarget
from app.storage.pg_schema import ensure_postgres_tables
from app.storage.sqlite_migration import read_source

# Fixed name, not __name__: under `python -m` __name__ is "__main__", which is outside the `app` logger tree.
logger = logging.getLogger("app.storage.migrate")

MAX_LISTED = 50


class MigrationTarget(Protocol):
    def set_read_only(self) -> None: ...

    def lock(self) -> None: ...

    def present_tables(self) -> Set[str]: ...

    def fetch(self, table: str, wanted: mp.Lookup) -> List[mp.Row]: ...

    def insert(self, table: str, row: mp.Row) -> None: ...


@dataclass(frozen=True)
class MigrationReport:
    """`comparison` is `None` when the source alone already blocks: the target was not contacted."""

    dry_run: bool
    plan: mp.SourcePlan
    comparison: Optional[mp.Comparison]

    @property
    def blocked(self) -> bool:
        return bool(self.plan.problems) or (self.comparison is not None and bool(self.comparison.conflicts))

    @property
    def written(self) -> bool:
        """The run committed: the target holds every source row."""
        return not self.dry_run and not self.blocked


def _read_target(target: MigrationTarget, plan: mp.SourcePlan, tables: Set[str]) -> Dict[str, List[mp.Row]]:
    return {t.name: target.fetch(t.name, mp.lookup(plan, t.name)) for t in mp.TABLES if t.name in tables}


def run_migration(source_path: str, *, dry_run: bool, connect: Optional[Connect] = None,
                  ensure_schema: Optional[Callable[[], None]] = None,
                  target: Optional[Callable[[PgSession], MigrationTarget]] = None) -> MigrationReport:
    """Check the source, compare it with the target and, unless `dry_run`, insert what is missing in one transaction
    that is read back before it commits. The keyword arguments are for tests.

    Raises `MigrationError` for an unreadable source and `MigrationRolledBack` when the transaction had to be undone.
    """
    plan = mp.build_plan(read_source(source_path), get_default_tenant_id())
    if plan.problems:
        return MigrationReport(dry_run, plan, None)
    open_session = connect or connection
    make_target = target or PostgresMigrationTarget
    if not dry_run:
        if ensure_schema is None:
            ensure_postgres_tables(open_session)
        else:
            ensure_schema()
    with open_session() as db:
        destination = make_target(db)
        if dry_run:
            destination.set_read_only()
            tables = destination.present_tables()             # a dry run creates nothing: a missing table has no rows
        else:
            destination.lock()
            tables = {t.name for t in mp.TABLES}
        comparison = mp.compare(plan, _read_target(destination, plan, tables))
        if dry_run or comparison.conflicts:
            return MigrationReport(dry_run, plan, comparison)
        for spec in mp.TABLES:
            for row in comparison.to_insert[spec.name]:
                destination.insert(spec.name, row)
        wrong = mp.verify(plan, comparison, _read_target(destination, plan, tables))
        if wrong:
            found = ", ".join(sorted({f"{i.table}:{i.code}" for i in wrong}))
            raise MigrationRolledBack(f"the read-back does not match the source ({found}): nothing was committed")
    return MigrationReport(dry_run, plan, comparison)


# ----------------------------------------------------------------------------- command line
def _log_issues(label: str, level: int, issues: Sequence[mp.Issue]) -> None:
    for issue in issues[:MAX_LISTED]:
        logger.log(level, "%s table=%s key=%s code=%s columns=%s", label, issue.table, issue.key, issue.code,
                   ",".join(issue.columns) or "-")
    if len(issues) > MAX_LISTED:
        logger.log(level, "%s_not_listed total=%d listed=%d", label, len(issues), MAX_LISTED)


def _log_report(report: MigrationReport) -> None:
    plan, comparison = report.plan, report.comparison
    if comparison is not None:
        verb = "inserted" if report.written else "to_insert"
        for spec in mp.TABLES:
            logger.info("migration_table table=%s source=%d %s=%d identical=%d", spec.name, len(plan.rows[spec.name]),
                        verb, len(comparison.to_insert[spec.name]), comparison.identical[spec.name])
    per_tenant = Counter((str(r["tenant_id"]), t.name) for t in mp.TABLES for r in plan.rows[t.name])
    for (tenant, table), count in sorted(per_tenant.items()):
        logger.info("migration_tenant tenant=%s table=%s rows=%d", tenant, table, count)
    if plan.users_without_activity:
        logger.info("migration_users_without_activity count=%d assigned_tenant=%s",
                    plan.users_without_activity, get_default_tenant_id())
    if plan.active_jobs:
        logger.warning("migration_active_jobs count=%d: queued or running jobs are copied unchanged and will be failed "
                       "by the expiry rules; check that the application and the workers are stopped", plan.active_jobs)
    _log_issues("migration_warning", logging.WARNING,
                [*plan.warnings, *(comparison.warnings if comparison is not None else ())])
    _log_issues("migration_problem", logging.ERROR, plan.problems)
    if comparison is not None:
        _log_issues("migration_conflict", logging.ERROR, comparison.conflicts)
    if report.blocked:
        logger.error("migration_blocked problems=%d conflicts=%d: nothing was written", len(plan.problems),
                     0 if comparison is None else len(comparison.conflicts))
    elif report.dry_run:
        logger.info("migration_dry_run_scope: only the target rows of the source's tenants are visible and were compared "
                    "(row-level security, ADR 0010); an id or key held by another tenant stops the apply")
        logger.info("migration_dry_run_ok: nothing was written")
    else:
        logger.info("migration_done: committed and verified")


def main(argv: Optional[Sequence[str]] = None) -> int:
    parser = argparse.ArgumentParser(
        prog="python -m app.storage.migrate",
        description="Copy the SQLite repository tables (ASSISTANT_DB_PATH) into PostgreSQL (DATABASE_URL). Add-only and "
                    "all or nothing. Stop the application, the API and the workers first.")
    parser.add_argument("--dry-run", action="store_true", help="Check and count; write nothing, create nothing.")
    args = parser.parse_args(argv)
    configure_logging()
    try:
        if get_database_url() is None:
            logger.error("migration_not_started: DATABASE_URL is not set (it names the PostgreSQL target)")
            return 2
        get_default_tenant_id()
    except ValueError as exc:                                       # these messages never contain the URL
        logger.error("migration_not_started: %s", exc)
        return 2
    source = get_db_path()
    logger.info("migration_start mode=%s source=%s", "dry_run" if args.dry_run else "apply", source)
    try:
        report = run_migration(source, dry_run=args.dry_run)
    except MigrationRolledBack as exc:
        logger.error("migration_rolled_back: %s", exc)
        return 1
    except StorageError as exc:                                     # our own messages; the connection one is redacted
        logger.error("migration_not_started: %s", exc)
        return 2
    except Exception as exc:  # noqa: BLE001 - a driver message can quote a whole row: only its class is reported
        logger.error("migration_failed error=%s sqlstate=%s: run --dry-run to see the state of the target "
                     "(LOG_LEVEL=DEBUG shows the details, which may quote stored data)",
                     type(exc).__name__, getattr(exc, "sqlstate", None) or "-")
        logger.debug("migration_failed_details", exc_info=True)
        return 1
    _log_report(report)
    return 1 if report.blocked else 0


if __name__ == "__main__":
    raise SystemExit(main())

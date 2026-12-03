"""CLI entrypoint for running the daily deadline scanner and alert dispatcher.

An entry point, not domain code: it goes through the composition root and the alerts service, so the deadlines come
from the backend `DATABASE_URL` selects (ADR 0004). It runs for the default tenant.
"""
import argparse
import dataclasses
import logging
from datetime import date

from app.logging_config import configure_logging
from app.services import alerts as alert_service
from app.services.bootstrap import build_default_context, ensure_schema

# Fixed name, not __name__: under `python -m app.alerts.run` __name__ is "__main__", which is outside the `app` logger tree.
logger = logging.getLogger("app.alerts.run")


def main() -> None:
    parser = argparse.ArgumentParser(description="Run daily compliance deadline alerts.")
    parser.add_argument("--dry-run", action="store_true", help="Simulate without sending or writing logs.")
    parser.add_argument("--today", type=str, help="Override today's date (YYYY-MM-DD) for testing.")
    args = parser.parse_args()

    configure_logging()
    ensure_schema()
    scan_date = date.fromisoformat(args.today) if args.today else date.today()
    ctx = dataclasses.replace(build_default_context(with_jobs=False), today=lambda: scan_date)

    logger.info("scanner_start date=%s dry_run=%s", scan_date, args.dry_run)
    skipped = alert_service.skipped_deadline_count(ctx)
    if skipped:
        logger.warning("deadlines_skipped_other_tenants count=%d: only the default tenant's deadlines are dispatched, "
                       "because the recipients are shared by the whole installation", skipped)
    results = alert_service.scheduled_dispatch(ctx, dry_run=args.dry_run)
    logger.info("scanner_results %s", results)
    logger.info("scanner_done")


if __name__ == "__main__":
    main()

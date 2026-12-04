"""CLI entrypoint for running the daily deadline scanner and alert dispatcher.

An entry point, not domain code: it goes through the composition root and the alerts service, so deadlines, recipients
and the alert log come from the backend `DATABASE_URL` selects (ADR 0004). One run serves one tenant: the default one,
or `--tenant` (ADR 0007).
"""
import argparse
import dataclasses
import logging
from datetime import date

from app.config import get_default_tenant_id
from app.logging_config import configure_logging
from app.services import alerts as alert_service
from app.services.bootstrap import build_default_context, ensure_schema

# Fixed name, not __name__: under `python -m app.alerts.run` __name__ is "__main__", which is outside the `app` logger tree.
logger = logging.getLogger("app.alerts.run")


def _tenant(value: str) -> str:
    if not value.strip():
        raise argparse.ArgumentTypeError("a tenant id cannot be blank (omit --tenant for the default tenant)")
    return value


def main() -> None:
    parser = argparse.ArgumentParser(description="Run daily compliance deadline alerts.")
    parser.add_argument("--dry-run", action="store_true", help="Simulate without sending or writing logs.")
    parser.add_argument("--today", type=str, help="Override today's date (YYYY-MM-DD) for testing.")
    parser.add_argument("--tenant", type=_tenant, help="Tenant to run for (default: DEFAULT_TENANT_ID).")
    args = parser.parse_args()

    configure_logging()
    ensure_schema()
    scan_date = date.fromisoformat(args.today) if args.today else date.today()
    ctx = dataclasses.replace(build_default_context(with_jobs=False), tenant_id=args.tenant, today=lambda: scan_date)

    logger.info("scanner_start date=%s dry_run=%s tenant=%s", scan_date, args.dry_run,
                args.tenant or get_default_tenant_id())
    skipped = alert_service.skipped_deadline_count(ctx)
    if skipped:
        logger.warning("deadlines_skipped_other_tenants count=%d: this run serves one tenant; schedule one run per "
                       "tenant with --tenant", skipped)
    results = alert_service.scheduled_dispatch(ctx, dry_run=args.dry_run)
    logger.info("scanner_results %s", results)
    logger.info("scanner_done")


if __name__ == "__main__":
    main()

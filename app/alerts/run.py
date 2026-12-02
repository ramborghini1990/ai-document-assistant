"""CLI entrypoint for running the daily deadline scanner and alert dispatcher."""
import argparse
import logging
from datetime import date
from app.alerts.store import ensure_alert_tables
from app.alerts.dispatcher import dispatch_alerts
from app.logging_config import configure_logging

# Fixed name, not __name__: under `python -m app.alerts.run` __name__ is "__main__", which is outside the `app` logger tree.
logger = logging.getLogger("app.alerts.run")


def main() -> None:
    parser = argparse.ArgumentParser(description="Run daily compliance deadline alerts.")
    parser.add_argument("--dry-run", action="store_true", help="Simulate without sending or writing logs.")
    parser.add_argument("--today", type=str, help="Override today's date (YYYY-MM-DD) for testing.")
    args = parser.parse_args()

    configure_logging()
    ensure_alert_tables()
    scan_date = date.fromisoformat(args.today) if args.today else date.today()

    logger.info("scanner_start date=%s dry_run=%s", scan_date, args.dry_run)
    results = dispatch_alerts(today=scan_date, dry_run=args.dry_run)
    logger.info("scanner_results %s", results)
    logger.info("scanner_done")


if __name__ == "__main__":
    main()

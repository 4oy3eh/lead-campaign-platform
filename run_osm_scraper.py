"""Standalone OSM scraper — runs without the main UI.

Reads DB connection from config.json (same as the app).
Logs progress to stdout.  Safe to run while the app is closed.

Usage:
    python run_osm_scraper.py --country DE --level 6
    python run_osm_scraper.py --country DE --level 6 --categories office_biz shop craft
    python run_osm_scraper.py --country DE --level 6 --delay 3.0
"""
from __future__ import annotations

import argparse
import logging
import sys
from pathlib import Path

# Qt is required only as an event loop host for QThread
from PyQt6.QtCore import QCoreApplication, QTimer

# Project imports
sys.path.insert(0, str(Path(__file__).parent))

from config_manager import ConfigManager
from database.connection import Database
from workers.osm_import_worker import (
    DEFAULT_CATEGORIES,
    OSM_CATEGORIES,
    OsmImportConfig,
    OsmImportWorker,
)

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s  %(levelname)-7s  %(message)s",
    datefmt="%H:%M:%S",
)
logger = logging.getLogger(__name__)


def _parse_args() -> argparse.Namespace:
    p = argparse.ArgumentParser(description="OSM scraper — standalone console runner")
    p.add_argument("--country", default="DE", help="ISO-2 country code (default: DE)")
    p.add_argument("--level", type=int, default=6, help="OSM admin_level (default: 6)")
    p.add_argument("--delay", type=float, default=2.0, help="Delay between requests in seconds (default: 2.0)")
    p.add_argument(
        "--categories",
        nargs="*",
        default=None,
        help=(
            "Category keys to scrape.  Omit for all-excl-legal (default). "
            f"Available: {', '.join(OSM_CATEGORIES.keys())}"
        ),
    )
    p.add_argument("--all", dest="all_cats", action="store_true", help="Include lawyers/notary/gov too")
    p.add_argument("--no-skip", dest="skip_existing", action="store_false", help="Disable skip-existing check")
    p.set_defaults(skip_existing=True)
    return p.parse_args()


def main() -> None:
    args = _parse_args()

    # Resolve categories
    if args.categories:
        unknown = set(args.categories) - set(OSM_CATEGORIES.keys())
        if unknown:
            logger.error(f"Unknown categories: {unknown}.  Available: {list(OSM_CATEGORIES.keys())}")
            sys.exit(1)
        categories = args.categories
    elif args.all_cats:
        categories = list(OSM_CATEGORIES.keys())
    else:
        categories = list(DEFAULT_CATEGORIES)

    logger.info(f"Country: {args.country}  |  admin_level: {args.level}  |  categories: {categories}")

    # Open DB
    db_cfg = ConfigManager().get_database_config()
    db = Database(db_cfg)
    if not db.connect():
        logger.error("Cannot connect to PostgreSQL — check config.json database settings")
        sys.exit(1)
    logger.info(f"DB: {db_cfg['host']}:{db_cfg['port']}/{db_cfg['database']}")

    config = OsmImportConfig(
        country=args.country,
        categories=categories,
        delay=args.delay,
        skip_existing=args.skip_existing,
        admin_level=args.level,
    )

    # Qt event loop (needed for QThread)
    app = QCoreApplication(sys.argv)
    worker = OsmImportWorker(config, db)

    worker.log_line.connect(lambda msg: print(msg, flush=True))
    worker.stats_updated.connect(
        lambda s: print(
            f"  → found={s['found']}  saved={s['saved']}  "
            f"skipped={s['skipped']}  errors={s['errors']}",
            flush=True,
        )
    )

    def on_finished(stats: dict) -> None:
        print(
            f"\nDone.  found={stats['found']}  saved={stats['saved']}  "
            f"skipped={stats['skipped']}  errors={stats['errors']}",
            flush=True,
        )
        app.quit()

    worker.finished_stats.connect(on_finished)
    QTimer.singleShot(0, worker.start)

    sys.exit(app.exec())


if __name__ == "__main__":
    main()

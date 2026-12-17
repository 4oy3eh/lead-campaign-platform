"""CLI: analyse company websites for contact forms and update DB.

Usage:
    python enrichment/run_contact_form_analyzer.py
    python enrichment/run_contact_form_analyzer.py --limit 500
    python enrichment/run_contact_form_analyzer.py --delay 5
    python enrichment/run_contact_form_analyzer.py --dry-run
"""
import argparse
import logging
import sys
import time
from pathlib import Path

# Add project root to path so all modules resolve
sys.path.insert(0, str(Path(__file__).parent.parent))

from config_manager import ConfigManager
from database.connection import Database
from enrichment.contact_form_analyzer import ContactFormAnalyzer
from shared.llm.client import make_llm

logging.basicConfig(
    level=logging.INFO,
    format='%(asctime)s %(levelname)-8s %(message)s',
    datefmt='%H:%M:%S',
)
logger = logging.getLogger(__name__)


def _build_db() -> Database:
    """Instantiate and connect PostgreSQL manager from config.json."""
    cfg = ConfigManager()
    meta = cfg.get_database_config()
    pg_cfg = {
        k: v for k, v in meta.items()
        if k in ('host', 'port', 'database', 'user', 'password') and v is not None
    }
    db = Database(pg_cfg)
    if not db.connect():
        logger.error("Cannot connect to PostgreSQL — check config.json settings")
        sys.exit(1)
    return db


def run(db: Database, analyzer: ContactFormAnalyzer,
        limit: int, delay: int, dry_run: bool) -> None:
    """
    Main loop: load companies → analyze → upsert results.

    Companies are pre-filtered by the DB query:
      - is_excluded = FALSE
      - website is not NULL / empty
      - no contact_forms record yet (or status='unknown')
    """
    companies = db.forms.get_companies_for_forms_preparer(limit)
    total = len(companies)
    logger.info(f"Loaded {total} companies to analyse")

    if not total:
        logger.info("Nothing to do — all companies already analysed or no websites found")
        return

    stats = {'ready': 0, 'none': 0, 'captcha': 0, 'js_only': 0, 'error': 0}

    for i, company in enumerate(companies, 1):
        name    = company.get('name', '?')
        website = company.get('website', '')
        company_id = company.get('id')

        logger.info(f"[{i}/{total}] {name} — {website}")

        try:
            result = analyzer.analyze(website)
        except Exception as e:
            logger.error(f"  Analyzer raised for {name}: {e}")
            result = {
                'status':           'none',
                'contact_page_url': None,
                'form_action':      None,
                'form_method':      'POST',
                'form_fields':      {},
                'has_captcha':      False,
                'is_js_only':       False,
                'prepared_at':      None,
                'error':            str(e),
            }

        status = result.get('status', 'none')
        logger.info(f"  → {status}")

        # Track stats
        if status in stats:
            stats[status] += 1
        else:
            stats['error'] += 1

        if not dry_run:
            try:
                db.forms.upsert_contact_form(
                    company_id=company_id,
                    data={**result, 'website': website},
                )
            except Exception as e:
                logger.error(f"  upsert_contact_form failed for {name} (id={company_id}): {e}")

        if i < total and delay > 0:
            time.sleep(delay)

    logger.info(
        f"Done.  ready={stats['ready']}  none={stats['none']}  "
        f"captcha={stats['captcha']}  js_only={stats['js_only']}  error={stats['error']}"
        + ("  [DRY RUN — no DB writes]" if dry_run else "")
    )


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description='Analyse company websites for contact forms')
    parser.add_argument(
        '--limit', type=int, default=0,
        help='Max companies to process (default: 0 = all)',
    )
    parser.add_argument(
        '--delay', type=int, default=3,
        help='Seconds to wait between companies (default: 3)',
    )
    parser.add_argument(
        '--dry-run', action='store_true',
        help='Analyse but do not write results to DB',
    )
    args = parser.parse_args()

    cfg = ConfigManager()
    llm = make_llm(cfg.settings)
    if not llm.entries.entries:
        logger.error("No AI entry in config.json (llm.entries): add one under Settings > AI")
        sys.exit(1)

    analyzer = ContactFormAnalyzer(llm=llm)

    db = _build_db()
    try:
        run(
            db=db,
            analyzer=analyzer,
            limit=args.limit if args.limit > 0 else 999_999,
            delay=args.delay,
            dry_run=args.dry_run,
        )
    finally:
        db.disconnect()

"""CLI: run all validators on companies and update DB.

Usage:
    python enrichment/run_validators.py
    python enrichment/run_validators.py --limit 1000
    python enrichment/run_validators.py --dry-run
"""
import argparse
import logging
import re
import sys
from pathlib import Path

# Add project root to path so all modules resolve
sys.path.insert(0, str(Path(__file__).parent.parent))

from validators.website_presence_validator import WebsitePresenceValidator
from validators.junk_website_validator import JunkWebsiteValidator
from validators.country_validator import CountryValidator
from validators.germany_validator import GermanyValidator, _PLZ_CITIES

logging.basicConfig(
    level=logging.INFO,
    format='%(asctime)s %(levelname)-8s %(message)s',
    datefmt='%H:%M:%S',
)
logger = logging.getLogger(__name__)

VALIDATORS = [
    WebsitePresenceValidator(),    # 0. no website → exclude immediately
    JunkWebsiteValidator(),        # 1. exclude junk/aggregator sites
    CountryValidator(),            # 2. TLD / phone / keywords → tag or exclude
    GermanyValidator(),            # 3. PLZ + city → confirm DE (never excludes)
]

# Generic TLDs that CountryValidator cannot determine country from
_GENERIC_TLDS = {
    'com', 'net', 'org', 'eu', 'co', 'io',
    'info', 'biz', 'online', 'shop', 'store', 'digital',
}

# All country-specific TLDs CountryValidator knows
_COUNTRY_TLDS = {
    'de', 'at', 'ch', 'fr', 'nl', 'be', 'pl', 'cz', 'sk',
    'dk', 'se', 'no', 'fi', 'it', 'es', 'pt', 'hu', 'ro',
    'bg', 'hr', 'ua', 'ru', 'tr', 'cn', 'jp', 'in', 'us', 'uk', 'gb',
}


def _build_db():
    """Connect to the PostgreSQL database configured in config.json."""
    from database.connection import Database
    from config_manager import ConfigManager
    cfg = ConfigManager()
    meta = cfg.get_database_config()
    pg_cfg = {k: v for k, v in meta.items()
              if k in ('host', 'port', 'database', 'user', 'password') and v is not None}
    db = Database(pg_cfg)
    if not db.connect():
        logger.error("Cannot connect to PostgreSQL — check settings")
        sys.exit(1)
    return db


def _tld(website: str) -> str:
    """Extract TLD from website URL for display."""
    if not website:
        return '—'
    host = website.strip().lower()
    host = host.split('://')[-1].split('/')[0]
    parts = host.split('.')
    return f".{parts[-1]}" if parts else '—'


def _analyze_passed_signals(company: dict) -> dict:
    """Analyse WHY a company was not tagged by any validator.

    Returns a dict with signal info explaining what was present/missing.
    """
    signals = {}

    # Website / TLD
    website = (company.get('website') or '').strip()
    if website:
        host = re.sub(r'^https?://', '', website).split('/')[0].lower()
        tld = host.rsplit('.', 1)[-1] if '.' in host else ''
        signals['tld'] = tld or 'no_tld'
        signals['tld_type'] = (
            'generic' if tld in _GENERIC_TLDS else
            'country' if tld in _COUNTRY_TLDS else
            'unknown'
        )
    else:
        signals['tld'] = 'no_website'
        signals['tld_type'] = 'no_website'

    # Phone
    phone = (company.get('phone') or '').strip()
    if not phone:
        signals['phone_status'] = 'no_phone'
    else:
        cleaned = re.sub(r'[\s\-\(\)\/\.\u00a0]', '', phone)
        if cleaned.startswith('00'):
            cleaned = '+' + cleaned[2:]
        if cleaned.startswith('+'):
            signals['phone_status'] = 'intl_no_match'  # had + prefix but no matching country code
        else:
            signals['phone_status'] = 'national_format'

    # PLZ
    plz = (company.get('plz') or '').strip()
    if not plz:
        signals['plz_status'] = 'no_plz'
    elif not re.match(r'^\d{5}$', plz) or not (1001 <= int(plz) <= 99998):
        signals['plz_status'] = 'invalid_format'
    elif plz not in _PLZ_CITIES:
        signals['plz_status'] = 'not_in_dataset'
    else:
        # GermanyValidator would have tagged this — city mismatch must be the reason
        signals['plz_status'] = 'valid_city_mismatch'

    return signals


def run(db, limit: int, dry_run: bool, verbose: bool = False,
        show_validator: str | None = None) -> None:
    """Run all validators on companies.

    Args:
        verbose:        Log a line for every company tagged/excluded.
        show_validator: If set, verbose output is filtered to companies where THIS
                        validator was the FIRST to detect a country (or the one that
                        excluded). All validators still run — only the log is filtered.
                        Examples: 'germany', 'country', 'junk', 'website'
                        Use 'none' to see ONLY UNTAGGED companies (passed all validators).
    """
    companies = db.enrichment.get_companies_for_validation(limit)
    logger.info(f"Loaded {len(companies)} companies for validation")

    stats = {'excluded': 0, 'country_set': 0, 'passed': 0, 'unfit': 0}
    country_dist: dict[str, int] = {}
    method_dist: dict[str, int] = {}
    # Validators that reported a company unfit without asking for exclusion —
    # "no website at all", "country is not DE". Counted separately because
    # calling them "passed" claimed they had been checked and were fine.
    unfit_dist: dict[str, int] = {}

    # Breakdown of WHY untagged companies (passed, no country set) slipped through
    passed_tld_dist: dict[str, int] = {}    # tld value → count
    passed_phone_dist: dict[str, int] = {}  # phone_status → count
    passed_plz_dist: dict[str, int] = {}    # plz_status → count

    for i, company in enumerate(companies, 1):
        name = company.get('name', '?')
        website = company.get('website') or ''
        excluded = False
        first_detector: str | None = None   # validator that FIRST set country
        first_result = None
        exclude_validator: str | None = None
        exclude_result = None
        unfit: dict[str, str] = {}          # validator name → its reason

        for validator in VALIDATORS:
            vname = validator.__class__.__name__
            result = validator.validate(company)

            detected = result.metadata.get('detected_country')
            if detected:
                stats['country_set'] += 1
                country_dist[detected] = country_dist.get(detected, 0) + 1
                method = result.metadata.get('detection_method', vname)
                method_dist[method] = method_dist.get(method, 0) + 1
                if not dry_run:
                    db.enrichment.set_company_country(company['id'], detected)
                if first_detector is None:      # record only the FIRST detection
                    first_detector = vname
                    first_result = result
                    # Update in-memory dict so subsequent validators see the country.
                    # GermanyValidator checks company.get('country') to skip
                    # companies already tagged by CountryValidator.
                    company['country'] = detected

            if result.exclude:
                # Only JunkWebsiteValidator asks for this, and only that verdict
                # may write junk_website: the flag means "this domain is not the
                # company's own mailbox". A missing website or a foreign country
                # is a different fact, each with its own column, so those stay
                # out of this branch by design.
                logger.info(f"EXCLUDE [{vname}] {name}: {result.reason}")
                if not dry_run:
                    db.enrichment.set_company_junk_website(company['id'])
                stats['excluded'] += 1
                excluded = True
                exclude_validator = vname
                exclude_result = result
                break

            if not result.valid:
                unfit[vname] = result.reason or (
                    f"country {result.metadata.get('detected_country')}"
                    if result.metadata.get('detected_country') else 'not valid'
                )

        if not excluded:
            if unfit:
                stats['unfit'] += 1
                for vname in unfit:
                    unfit_dist[vname] = unfit_dist.get(vname, 0) + 1
            else:
                stats['passed'] += 1

            # Accumulate WHY this company wasn't tagged (only for truly untagged)
            if first_result is None:
                sig = _analyze_passed_signals(company)
                tld_key = sig['tld']
                passed_tld_dist[tld_key] = passed_tld_dist.get(tld_key, 0) + 1
                ps = sig['phone_status']
                passed_phone_dist[ps] = passed_phone_dist.get(ps, 0) + 1
                plz_s = sig['plz_status']
                passed_plz_dist[plz_s] = passed_plz_dist.get(plz_s, 0) + 1

        # --verbose: log companies handled by the requested validator
        if verbose:
            tld  = _tld(website)
            plz  = company.get('plz') or '-'
            city = company.get('city') or '-'

            if exclude_result is not None:
                vname_for_filter = exclude_validator
                if show_validator is None or show_validator.lower() in vname_for_filter.lower():
                    reason = exclude_result.reason
                    logger.info(
                        f"  [{exclude_validator}] {'EXCLUDE':<8} {name!r:40s} "
                        f"tld={tld:<6} plz={plz:<6} city={city!r:<20} reason={reason}"
                    )

            elif first_result is not None:
                if show_validator is None or show_validator.lower() in first_detector.lower():
                    detected = first_result.metadata.get('detected_country', '?')
                    method   = first_result.metadata.get('detection_method', '?')
                    logger.info(
                        f"  [{first_detector}] {'TAGGED':<8} {name!r:40s} "
                        f"tld={tld:<6} plz={plz:<6} city={city!r:<20} country={detected} method={method}"
                    )

            else:
                # UNTAGGED: show when filter is 'none' or no filter
                if show_validator is None or show_validator.lower() == 'none':
                    sig = _analyze_passed_signals(company)
                    logger.info(
                        f"  [none]   {'UNTAGGED':<8} {name!r:40s} "
                        f"tld={tld:<8} phone={sig['phone_status']:<22} "
                        f"plz={sig['plz_status']}"
                    )

        # Progress every 10 000 companies (suppress in verbose to reduce noise)
        if not verbose and i % 10000 == 0:
            logger.info(f"Progress: {i}/{len(companies)} processed ...")

    dist_str  = '  '.join(f"{c}:{n}" for c, n in sorted(country_dist.items()))
    method_str = '  '.join(f"{m}:{n}" for m, n in sorted(method_dist.items()))
    unfit_str = '  '.join(f"{v}:{n}" for v, n in sorted(unfit_dist.items()))
    logger.info(
        f"Done.  excluded={stats['excluded']}  "
        f"country_set={stats['country_set']}  "
        f"passed={stats['passed']}  "
        f"unfit={stats['unfit']}  "
        f"countries=[{dist_str}]  "
        f"methods=[{method_str}]"
        + ("  [DRY RUN — no DB writes]" if dry_run else "")
    )
    if unfit_dist:
        # These were reported as "passed" before: a company with no website, or
        # one whose country is not DE, is not a checked-and-fine company.
        logger.info(f"  unfit by validator: {unfit_str}")

    # ── Breakdown of UNTAGGED companies (passed with no country detected) ─────
    untagged_total = sum(passed_tld_dist.values())
    if untagged_total:
        logger.info(f"{'─'*70}")
        # The untagged tally is accumulated for every company that was not
        # excluded, so the base is passed + unfit, not passed alone.
        not_excluded = stats['passed'] + stats['unfit']
        tagged_and_passed = not_excluded - untagged_total
        logger.info(
            f"Not-excluded breakdown: {not_excluded} total  "
            f"→  tagged={tagged_and_passed} (country detected)  "
            f"→  untagged={untagged_total} (no country signal found)"
        )

        # TLD distribution — top 20, sorted by count
        top_tlds = sorted(passed_tld_dist.items(), key=lambda x: -x[1])[:20]
        tld_str = '  '.join(f".{t}:{n}" for t, n in top_tlds)
        logger.info(f"  TLDs (top 20):  {tld_str}")

        # Phone status
        ph_str = '  '.join(
            f"{k}:{v}" for k, v in sorted(passed_phone_dist.items(), key=lambda x: -x[1])
        )
        logger.info(f"  Phone status:   {ph_str}")

        # PLZ status
        plz_str = '  '.join(
            f"{k}:{v}" for k, v in sorted(passed_plz_dist.items(), key=lambda x: -x[1])
        )
        logger.info(f"  PLZ status:     {plz_str}")
        logger.info(f"{'─'*70}")


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description='Run company validators')
    parser.add_argument('--limit',          type=int, default=0,
                        help='Max companies to process (default: 0 = all)')
    parser.add_argument('--dry-run',        action='store_true',
                        help='Show what would happen without writing to DB')
    parser.add_argument('--verbose', '-v',    action='store_true',
                        help='Log every company that gets a country tag or exclusion')
    parser.add_argument('--show-validator',   metavar='NAME',
                        help='With --verbose: filter output to a specific validator. '
                             'Examples: germany, country, junk, website. '
                             'Use "none" to see only UNTAGGED companies. '
                             'All validators still run regardless.')
    args = parser.parse_args()

    db = _build_db()
    try:
        run(db, args.limit, args.dry_run,
            verbose=args.verbose,
            show_validator=args.show_validator)
    finally:
        db.disconnect()
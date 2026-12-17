#!/usr/bin/env python3
"""Test-data reset script.

Deletes all sent / scheduled / tracking records while keeping every
analysed company and contact-form analysis result intact.

WHAT IS DELETED
---------------
  emails_sent_<uuid>          — per-profile email send history
  contact_forms_sent_<uuid>   — per-profile contact-form send history
  emails_sent                 — legacy global send table (if present)
  contact_forms_sent          — legacy global send table (if present)
  scheduled_campaigns         — all scheduled campaigns
  scheduled_campaign_companies — company-level rows inside campaigns
  app_stats                   — daily counters (email / form counts, etc.)

WHAT IS PRESERVED
-----------------
  companies                   — ALL company data (addresses, CEO, AI tags…)
  contact_forms               — contact-form analysis (scraped URLs, fields…)
  profile.json files          — profile settings on disk

Usage:
    python reset_test_data.py [--yes]

Pass --yes to skip the interactive confirmation prompt (CI / scripting).
"""

from __future__ import annotations

import sys
import json
import logging
from pathlib import Path

logging.basicConfig(level=logging.INFO, format="%(levelname)s  %(message)s")
log = logging.getLogger("reset")

# ---------------------------------------------------------------------------
# Locate config.json  (same logic as ConfigManager / get_app_data_dir)
# ---------------------------------------------------------------------------

def _find_config() -> Path:
    """Return path to config.json next to this script (portable layout)."""
    here = Path(__file__).parent
    cfg = here / "config.json"
    if cfg.exists():
        return cfg
    raise FileNotFoundError(f"config.json not found next to {__file__}")


def _read_config(cfg_path: Path) -> dict:
    with cfg_path.open(encoding="utf-8") as fh:
        return json.load(fh)


def _get(cfg: dict, *keys, default=None):
    node = cfg
    for k in keys:
        if not isinstance(node, dict):
            return default
        node = node.get(k, default)
    return node


# ---------------------------------------------------------------------------
# PostgreSQL reset
# ---------------------------------------------------------------------------

def _reset_postgresql(pg_cfg: dict) -> None:
    try:
        import psycopg2
    except ImportError:
        log.error("psycopg2 not installed — cannot reset PostgreSQL.")
        sys.exit(1)

    conn_params = {
        "host": pg_cfg.get("postgres_host", "localhost"),
        "port": pg_cfg.get("postgres_port", 5432),
        "dbname": pg_cfg.get("postgres_database", "lead_campaign"),
        "user": pg_cfg.get("postgres_user", "postgres"),
        "password": pg_cfg.get("postgres_password", ""),
        "options": "-c search_path=public",
    }
    log.info(
        f"Connecting to PostgreSQL: {conn_params['host']}:{conn_params['port']}"
        f"/{conn_params['dbname']}"
    )
    con = psycopg2.connect(**conn_params)
    cur = con.cursor()

    # Discover per-profile tables
    cur.execute(
        """
        SELECT table_name FROM information_schema.tables
        WHERE table_schema = 'public'
          AND (table_name LIKE 'emails_sent_%%' OR table_name LIKE 'contact_forms_sent_%%')
        ORDER BY table_name
        """
    )
    profile_tables = [row[0] for row in cur.fetchall()]

    # All public tables for presence check
    cur.execute(
        "SELECT table_name FROM information_schema.tables WHERE table_schema='public'"
    )
    all_tables = {row[0] for row in cur.fetchall()}

    preserved = {"companies", "contact_forms"}

    tables_to_clear: list[str] = list(profile_tables)
    for tbl in (
        "emails_sent",
        "contact_forms_sent",
        "sent_log",  # mirror index over the sent tables — must reset with them
        "scheduled_campaign_companies",
        "scheduled_campaigns",
        "app_stats",
    ):
        if tbl in all_tables:
            tables_to_clear.append(tbl)

    _print_plan(tables_to_clear, preserved & all_tables)

    if not _confirm():
        log.info("Aborted — nothing changed.")
        cur.close()
        con.close()
        return

    for tbl in tables_to_clear:
        cur.execute(f"TRUNCATE {tbl} RESTART IDENTITY CASCADE")
        log.info(f"  truncated  {tbl}")

    con.commit()
    cur.close()
    con.close()
    log.info("✅ PostgreSQL reset complete.")


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def _print_plan(to_clear: list[str], preserved: set[str]) -> None:
    print()
    print("=" * 60)
    print("  LEAD CAMPAIGN PLATFORM: TEST-DATA RESET")
    print("=" * 60)
    print()
    print("  WILL BE CLEARED:")
    for t in to_clear:
        print(f"    DEL  {t}")
    print()
    print("  WILL BE PRESERVED:")
    for t in sorted(preserved):
        print(f"    OK   {t}  (all company + contact-form analysis data)")
    print()


def _confirm() -> bool:
    if "--yes" in sys.argv:
        return True
    try:
        answer = input("Type  YES  to proceed, anything else to abort: ").strip()
    except (EOFError, KeyboardInterrupt):
        print()
        return False
    return answer == "YES"


# ---------------------------------------------------------------------------
# Entry point
# ---------------------------------------------------------------------------

def main() -> None:
    try:
        cfg_path = _find_config()
    except FileNotFoundError as exc:
        log.error(str(exc))
        sys.exit(1)

    cfg = _read_config(cfg_path)
    _reset_postgresql(_get(cfg, "database", default={}))


if __name__ == "__main__":
    main()

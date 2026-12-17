#!/usr/bin/env python3
"""Migration 010: normalise existing industry_ai_category values.

Before the enum constraint (shared/industry_taxonomy.py) Gemini invented
free-form category labels ("Handel", "Politik", "Umweltorganisation", …) that
the profile AI matrix can never match. This script maps known strays to their
canonical category and blanks everything unmappable (those companies re-enter
the enrichment selection and get re-classified under the constrained prompt).

Works on the PostgreSQL database config.json points at.

Archived: applied once to production. Usage (from the repository root):
    python migrations/archive/010_normalize_industry_ai.py            # dry run (report only)
    python migrations/archive/010_normalize_industry_ai.py --apply    # write changes
"""
from __future__ import annotations

import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))

from shared.industry_taxonomy import normalize_category  # noqa: E402


def plan_changes(conn, paramstyle: str) -> list[tuple[str, str, int]]:
    """Return the normalisation plan: (raw_label, new_label, row_count).

    Args:
        conn: Open DB-API connection (psycopg2 in the app).
        paramstyle: The driver's placeholder, "%s" for psycopg2.

    Returns:
        One tuple per distinct non-canonical label, new_label "" = blank.
    """
    cursor = conn.cursor()
    try:
        cursor.execute(
            "SELECT industry_ai_category, COUNT(*) FROM companies "
            "WHERE industry_ai_category IS NOT NULL AND industry_ai_category != '' "
            "GROUP BY industry_ai_category"
        )
        rows = cursor.fetchall()
    finally:
        cursor.close()

    plan: list[tuple[str, str, int]] = []
    for raw, count in rows:
        new = normalize_category(raw)
        # Skip labels that would not change: canonical values AND legacy
        # passthrough categories (v1 splits awaiting batch re-classification —
        # normalize returns them unchanged, so rewriting would be a no-op).
        if new == raw:
            continue
        plan.append((raw, new, int(count)))
    return sorted(plan, key=lambda item: -item[2])


def apply_changes(conn, paramstyle: str, plan: list[tuple[str, str, int]]) -> int:
    """Execute the plan; returns the number of company rows updated.

    Unmappable labels are blanked together with their free-form subcategory
    so the company is re-classified cleanly on the next enrichment run.
    """
    p = paramstyle
    total = 0
    cursor = conn.cursor()
    try:
        for raw, new, _count in plan:
            if new:
                cursor.execute(
                    f"UPDATE companies SET industry_ai_category = {p} "
                    f"WHERE industry_ai_category = {p}",
                    (new, raw),
                )
            else:
                cursor.execute(
                    f"UPDATE companies SET industry_ai_category = '', "
                    f"industry_ai_subcategory = '' "
                    f"WHERE industry_ai_category = {p}",
                    (raw,),
                )
            total += cursor.rowcount
        conn.commit()
    finally:
        cursor.close()
    return total


def main() -> None:
    """Entry point: connect via app config, report or apply."""
    from config_manager import ConfigManager

    apply = "--apply" in sys.argv
    cfg = ConfigManager()
    from database.connection import Database

    # Map the flat config.json "database" block to psycopg2 connection
    # kwargs exactly like main.py — passing the raw block would feed
    # non-DSN keys ("postgres_*") to psycopg2 and fail with
    # "invalid connection option".
    pg_config = {
        "host": cfg.get("database", "postgres_host", default="localhost"),
        "port": cfg.get("database", "postgres_port", default=5432),
        "database": cfg.get("database", "postgres_database", default="lead_campaign"),
        "user": cfg.get("database", "postgres_user", default="postgres"),
        "password": cfg.get("database", "postgres_password", default=""),
    }
    manager = Database(pg_config)
    paramstyle = "%s"

    if not manager.connect():
        print("ERROR: could not connect to the database")
        sys.exit(1)

    try:
        plan = plan_changes(manager.conn, paramstyle)
        if not plan:
            print("Nothing to normalise — all categories are canonical.")
            return

        print(f"{'rows':>7}  {'current label':<40} → new label")
        for raw, new, count in plan:
            print(f"{count:>7}  {raw:<40} → {new or '(blank — re-classify)'}")

        if not apply:
            print("\nDry run — nothing written. Re-run with --apply to execute.")
            return

        updated = apply_changes(manager.conn, paramstyle, plan)
        print(f"\nDone: {updated} company rows updated.")
    finally:
        manager.disconnect()


if __name__ == "__main__":
    main()

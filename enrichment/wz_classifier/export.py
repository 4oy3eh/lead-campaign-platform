#!/usr/bin/env python3
"""Write one run's verdicts as a SQL script for another database.

The pilot runs on the development PC; the customer's database gets the
result as a self-contained script applied with psql or pgAdmin::

    psql -v ON_ERROR_STOP=1 -h HOST -U USER -d DATABASE -f run.sql

**Self-contained.** The script creates the WZ tables when they are missing,
with exactly ``WzStore.WZ_DDL`` (the statements of the Alembic
baseline revision), inside a ``DO`` block that runs nothing when every table
and index exists, the same check the revision makes.

**Ids are resolved on the target.** Run ids differ between databases, so the
script upserts the run by ``config_key`` and every later statement finds it
with ``(SELECT id FROM wz_runs WHERE config_key = ...)``.

**Idempotent.** Run, verdicts and codes are upserted with ``ON CONFLICT``;
a website's codes are replaced as a whole. Applying the script twice leaves
the same state as applying it once. Only coded and refused verdicts travel:
an error is not an answer, and the target retries nothing. Pointers
(``wz_site_current``) are recomputed for every website the run has a
verdict for on the target, with the statement the manager itself runs
(``WzStore.wz_recompute_sql``), under the same advisory lock, so the
target ends up exactly as if the verdicts had been stored there. "Newest
published run" means the highest run id on the target: apply exports in the
order their runs were created.

**Crawl cache.** ``--with-crawl-cache`` adds the ``site_crawl_cache`` rows of
the exported websites, so the target holds the documents behind the
verdicts. A row only replaces a target row fetched earlier.

**What applying it changes on the target**, all in one transaction:

* the WZ tables, created when missing;
* the run (by ``config_key``): inserted with the source's settings,
  ``published`` flag, status, counters and notes; a later apply refreshes
  status, counters and notes from the source but keeps the target's
  ``published`` flag, so a run unpublished on the target is not published
  again (publish it there with ``publish ID --db-name ...``);
* the run's coded and refused verdicts: inserted, or overwritten for the
  same website (clearing pending tries); errors and verdicts of other runs
  are left alone;
* the codes of every exported website for that run, replaced whole;
* with ``--with-crawl-cache``, crawl rows newer than the target's;
* ``wz_site_current`` for every website the run has a verdict for on the
  target, recomputed: a published run takes the pointer where it is the
  newest published one, and the companies of those websites show its codes.

``companies`` is never written.

**Quoting.** Every value is rendered by psycopg2 (``render_sql``, i.e.
``cursor.mogrify``); nothing is quoted by hand. The script sets
``client_encoding`` and ``standard_conforming_strings`` itself, so umlauts
and backslashes survive a Windows console's code page.
"""
from __future__ import annotations

import json
import re
import socket
from datetime import datetime, timezone
from pathlib import Path

from database.wz import WzStore

#: Rows per INSERT statement, so pgAdmin and psql handle the file in pieces.
STATEMENT_ROWS = 500
#: Crawl cache rows per statement; each carries a whole document.
CRAWL_ROWS = 50
#: Run columns a re-export updates; the configuration columns are the key.
#: ``published`` is not among them: it travels with the first apply only,
#: and after that it belongs to the target, so a run someone unpublished
#: there stays unpublished when a script is applied again.
RUN_UPDATE = (
    "status", "sites_coded", "sites_refused", "sites_failed",
    "sites_reused", "prompt_tokens", "output_tokens", "thinking_tokens",
    "cached_tokens", "embed_chars", "cost_usd", "notes", "updated_at",
    "finished_at", "contacts_prompt_tokens", "contacts_output_tokens",
    "contacts_cost_usd",
)
#: Verdict columns exported, in VALUES order, with the type each is cast to.
RESULT_COLUMNS = (
    ("website", "text"), ("content_hash", "text"), ("outcome", "text"),
    ("language", "text"), ("language_mismatch", "boolean"),
    ("score_margin", "real"), ("evidence", "text"), ("reasoning", "text"),
    ("error", "text"), ("attempts", "smallint"), ("prompt_tokens", "integer"),
    ("output_tokens", "integer"), ("thinking_tokens", "integer"),
    ("contacts", "jsonb"), ("classified_at", "timestamptz"),
)
#: Code columns exported, in VALUES order, with their casts.
CODE_COLUMNS = (
    ("website", "text"), ("rank", "smallint"), ("code", "text"),
    ("confidence", "real"), ("self_confidence", "text"),
    ("retriever_rank", "smallint"),
)
#: site_crawl_cache columns exported.
CRAWL_COLUMNS = ("website", "final_url", "compact_doc", "content_hash",
                 "signal_score", "fetch_method", "status", "fetched_at")


def _comment(text: object) -> str:
    """Make a value safe inside a ``--`` comment line."""
    return re.sub(r"[\r\n]+", " ", str(text))


def _chunks(items: list, size: int):
    """Consecutive slices of at most *size* items."""
    for start in range(0, len(items), size):
        yield items[start:start + size]


def _values(db, rows: list[tuple]) -> str:
    """A VALUES list, every literal quoted by psycopg2."""
    template = "(" + ", ".join(["%s"] * len(rows[0])) + ")"
    return ",\n".join(db.render_sql(template, row) for row in rows)


def _run_ref(db, config_key: str) -> str:
    """``(SELECT id FROM wz_runs WHERE config_key = '...')``."""
    return db.render_sql("(SELECT id FROM wz_runs WHERE config_key = %s)",
                         (config_key,))


def schema_block(db) -> str:
    """The WZ DDL, run only when a table or index is missing, then added columns."""
    wz = WzStore(db)
    ddl = wz.WZ_DDL
    names = re.findall(r"CREATE (?:TABLE|INDEX) IF NOT EXISTS (\w+)", "\n".join(ddl))
    statements = "\n".join(f"        {statement.strip()};" for statement in ddl)
    missing = db.render_sql("%s::text[]", (names,))
    # Tables an older app created lack the columns added since, and the run
    # insert below names them. Each is added only when the catalogue says it
    # is missing: ALTER TABLE ... IF NOT EXISTS still waits for an exclusive
    # lock, which a running app on the target would hold up.
    added = "".join(
        "    IF NOT EXISTS (SELECT 1 FROM information_schema.columns\n"
        "                   WHERE table_schema = current_schema()\n"
        + db.render_sql("                     AND table_name = %s "
                        "AND column_name = %s) THEN\n", (table, column))
        + f"        ALTER TABLE {table} ADD COLUMN {column} {kind};\n"
        "    END IF;\n"
        for table, column, kind in wz._WZ_ADDED_COLUMNS)
    return (
        "DO $wz_schema$\nBEGIN\n"
        f"    IF EXISTS (SELECT 1 FROM unnest({missing}) AS t(name)\n"
        "               WHERE to_regclass(t.name) IS NULL) THEN\n"
        f"{statements}\n"
        "    END IF;\n"
        f"{added}"
        "END\n$wz_schema$;\n"
    )


def _crawl_guard() -> str:
    """Fail clearly when the target has no crawl cache table."""
    return (
        "DO $wz_crawl$\nBEGIN\n"
        "    IF to_regclass('site_crawl_cache') IS NULL THEN\n"
        "        RAISE EXCEPTION 'site_crawl_cache does not exist: start the app "
        "once on this database, or apply migrations/archive/012_site_crawl_cache_pg.sql';\n"
        "    END IF;\nEND\n$wz_crawl$;\n"
    )


def build_script(db, run_id: int, *, with_crawl_cache: bool = False,
                 source: str = "") -> tuple[str, dict]:
    """Build the script text.

    Args:
        db: A connected manager on the source database (UTF8).
        run_id: The run to export.
        with_crawl_cache: Also export the exported websites' crawl rows.
        source: Where the run comes from, for the header.

    Returns:
        ``(script, counts)`` with ``results``, ``codes`` and ``crawls``.

    Raises:
        ValueError: The run does not exist.
    """
    wz = WzStore(db)
    run = next((row for row in wz.list_wz_runs() if row["id"] == run_id), None)
    if run is None:
        raise ValueError(f"there is no WZ run {run_id}")
    key = run["config_key"]
    results = [{**row, "contacts": (json.dumps(row["contacts"], ensure_ascii=False)
                                    if row.get("contacts") is not None else None)}
               for row in wz.get_wz_results(run_id=run_id)
               if row["outcome"] in ("coded", "refused")]
    crawls = (db.site_crawl.get_site_crawls([row["website"] for row in results])
              if with_crawl_cache else [])
    run_ref = _run_ref(db, key)
    run_source = db.render_sql(
        "(SELECT id FROM wz_runs WHERE config_key = %s) AS run(id)", (key,))
    codes = [(row["website"], code["rank"], code["code"], code["confidence"],
              code["self_confidence"], code["retriever_rank"])
             for row in results for code in row["codes"]]
    coded = sum(1 for row in results if row["outcome"] == "coded")
    out = [
        "-- WZ 2025 classification export",
        f"-- run {run_id} ({_comment(run['judge_model'])}, "
        f"{_comment(run.get('execution_mode', ''))}), config_key {key}",
        f"-- {len(results)} verdicts (coded {coded}, refused "
        f"{len(results) - coded}), {len(codes)} codes"
        + (f", {len(crawls)} crawl cache rows" if with_crawl_cache else ""),
        f"-- generated {datetime.now(timezone.utc):%Y-%m-%d %H:%M} UTC on "
        f"{_comment(socket.gethostname())}" + (f" from {_comment(source)}" if source
                                                else ""),
        "-- Apply: psql -v ON_ERROR_STOP=1 -h HOST -U USER -d DATABASE -f THIS_FILE",
        "-- Idempotent: applying it again changes nothing. One transaction.",
        "-- Writes the WZ tables (created when missing), this run, its coded and",
        "-- refused verdicts and their codes"
        + (", newer crawl cache rows" if with_crawl_cache else "")
        + ", and recomputes",
        "-- wz_site_current for the run's websites. The run's published flag is",
        "-- set on the first apply only; a run unpublished here stays so.",
        "",
        "SET client_encoding = 'UTF8';",
        "SET standard_conforming_strings = on;",
        "BEGIN;",
        db.render_sql("SET LOCAL lock_timeout = %s;", (wz.WZ_LOCK_TIMEOUT,)),
        "",
        "-- 1. The WZ tables, when they are missing (migration 014).",
        schema_block(db),
    ]
    if with_crawl_cache:
        out.append(_crawl_guard())
    out += [
        "-- 2. The same lock every pointer write of the app takes.",
        db.render_sql("SELECT pg_advisory_xact_lock(%s);", (wz.WZ_POINTER_LOCK,)),
        "",
        "-- 3. The run, matched by config_key.",
    ]
    columns = [column for column in run if column not in ("id", "current_sites")]
    updates = ", ".join(f"{column} = EXCLUDED.{column}" for column in RUN_UPDATE
                        if column in columns)
    out.append(db.render_sql(
        f"INSERT INTO wz_runs ({', '.join(columns)})\n"
        f"VALUES ({', '.join(['%s'] * len(columns))})\n"
        f"ON CONFLICT (config_key) DO UPDATE SET {updates};",
        [run[column] for column in columns]))
    if crawls:
        out += ["", "-- 4. Crawl cache rows; a newer row on the target is kept."]
        for chunk in _chunks(crawls, CRAWL_ROWS):
            values = _values(db, [tuple(row[column] for column in CRAWL_COLUMNS)
                                  for row in chunk])
            out.append(
                f"INSERT INTO site_crawl_cache ({', '.join(CRAWL_COLUMNS)})\n"
                f"VALUES\n{values}\n"
                "ON CONFLICT (website) DO UPDATE SET\n    "
                + ",\n    ".join(f"{c} = EXCLUDED.{c}" for c in CRAWL_COLUMNS[1:])
                + "\nWHERE site_crawl_cache.fetched_at < EXCLUDED.fetched_at;")
    out += ["", "-- 5. Verdicts."]
    names = [name for name, _ in RESULT_COLUMNS]
    selects = ", ".join(f"v.{name}::{cast}" if cast != "text" else f"v.{name}"
                        for name, cast in RESULT_COLUMNS[1:])
    for chunk in _chunks(results, STATEMENT_ROWS):
        values = _values(db, [tuple(row[name] for name in names) for row in chunk])
        out.append(
            "INSERT INTO wz_site_results AS r (website, run_id, "
            + ", ".join(names[1:]) + ")\n"
            f"SELECT v.website, run.id, {selects}\n"
            f"FROM (VALUES\n{values}\n) AS v({', '.join(names)})\n"
            f"CROSS JOIN {run_source}\n"
            "ON CONFLICT (website, run_id) DO UPDATE SET\n    "
            + ",\n    ".join(f"{name} = EXCLUDED.{name}" for name in names[1:])
            + ",\n    pending_hash = NULL, pending_attempts = 0, "
              "pending_error = NULL;")
    out += ["", "-- 6. Codes: each exported website's codes are replaced whole."]
    for chunk in _chunks(results, STATEMENT_ROWS):
        websites = _values(db, [(row["website"],) for row in chunk])
        out.append(
            f"DELETE FROM wz_site_codes k\nUSING (VALUES\n{websites}\n) AS v(website)\n"
            f"WHERE k.run_id = {run_ref} AND k.website = v.website;")
    code_names = [name for name, _ in CODE_COLUMNS]
    code_selects = ", ".join(f"v.{name}::{cast}" if cast != "text" else f"v.{name}"
                             for name, cast in CODE_COLUMNS[1:])
    for chunk in _chunks(codes, STATEMENT_ROWS):
        out.append(
            "INSERT INTO wz_site_codes (website, run_id, rank, code, confidence, "
            "self_confidence, retriever_rank)\n"
            f"SELECT v.website, run.id, {code_selects}\n"
            f"FROM (VALUES\n{_values(db, chunk)}\n) AS v({', '.join(code_names)})\n"
            f"CROSS JOIN {run_source}\n"
            "ON CONFLICT (website, run_id, rank) DO UPDATE SET\n"
            "    code = EXCLUDED.code, confidence = EXCLUDED.confidence,\n"
            "    self_confidence = EXCLUDED.self_confidence,\n"
            "    retriever_rank = EXCLUDED.retriever_rank;")
    out += [
        "",
        "-- 7. Pointers: recomputed for every website the run has a verdict for",
        "--    here, with the statement the app runs itself.",
        "DROP TABLE IF EXISTS pg_temp._wz_affected;",
        "CREATE TEMP TABLE _wz_affected (website TEXT PRIMARY KEY) ON COMMIT DROP;",
        f"INSERT INTO _wz_affected SELECT website FROM wz_site_results\n"
        f"WHERE run_id = {run_ref};",
        wz.wz_recompute_sql("_wz_affected").strip() + ";",
        "",
        "-- 8. What the target holds now.",
        "SELECT r.id AS run_id, r.published,\n"
        "       (SELECT count(*) FROM wz_site_results x WHERE x.run_id = r.id)"
        " AS verdicts,\n"
        "       (SELECT count(*) FROM wz_site_current c WHERE c.run_id = r.id)"
        " AS current_sites\n"
        + db.render_sql("FROM wz_runs r WHERE r.config_key = %s;", (key,)),
        "COMMIT;",
        "",
    ]
    return "\n".join(out), {"results": len(results), "codes": len(codes),
                            "crawls": len(crawls)}


def export_run(db, run_id: int, out_path: str | Path, *,
               with_crawl_cache: bool = False) -> dict:
    """Write the script for one run.

    Args:
        db: A connected manager on the source database.
        run_id: The run.
        out_path: Destination ``.sql`` file (UTF-8, no BOM: psql would read a
            BOM as part of the first statement).
        with_crawl_cache: Also export the crawl cache rows.

    Returns:
        Counts: ``results``, ``codes``, ``crawls``.
    """
    dbname = getattr(db, "config", {}).get("dbname") or getattr(db, "config", {}).get(
        "database", "")
    script, counts = build_script(db, run_id, with_crawl_cache=with_crawl_cache,
                                  source=f"database {dbname}" if dbname else "")
    path = Path(out_path)
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", encoding="utf-8", newline="\n") as handle:
        handle.write(script)
    return counts

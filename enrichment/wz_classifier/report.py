#!/usr/bin/env python3
"""Look at stored WZ 2025 verdicts: runs, report, CSV, compare, show, publish.

Read-only except ``publish`` / ``unpublish``. The report covers the sample a
run last worked on: the run's notes record each invocation's sample (scope,
size, seed, weights, and the digest of the websites drawn), and the sample is
drawn again from them, so websites that came back dead or empty from the
crawl appear too, with their crawl status instead of a verdict. When the new
draw is not the run's (the digest differs, or for older notes it leaves out
websites the run worked on) the report covers the websites the run worked
on instead and says so in a WARNING.

The CSV is written for German Excel: UTF-8 with a byte order mark, ``;`` as
the separator and a decimal comma. A text cell that starts with ``=``,
``+``, ``-`` or ``@`` gets a leading apostrophe, because evidence quotes come
from scraped websites and Excel would otherwise run them as formulas.
"""
from __future__ import annotations

import csv
import json
import logging
from collections import Counter
from collections.abc import Mapping
from pathlib import Path

from database.wz import WzStore
from enrichment.wz_classifier.batch import (
    DEFAULT_SCOPE,
    PILOT_EMBED_USD_PER_DOC,
    JudgeSettings,
    Sample,
    TokenUsage,
    draw_sample,
    parse_part_weights,
)
from database.wz.scope import scope_parts
from shared.wz_taxonomy import get_node

logger = logging.getLogger(__name__)

#: CSV columns, one row per website.
CSV_COLUMNS = (
    "website", "companies", "scope_parts", "crawl_status", "outcome",
    "primary_code", "primary_title", "secondary_codes", "secondary_titles",
    "self_confidence", "confidence", "retriever_rank", "evidence", "reasoning",
    "language", "language_mismatch", "score_margin", "error", "attempts",
    "classified_at",
)
#: Company names listed per website; a franchise domain can carry hundreds.
MAX_NAMES = 5
#: Characters that make Excel treat a cell as a formula.
_FORMULA_START = ("=", "+", "-", "@", "\t", "\r")


def title_of(code: str) -> str:
    """Official German title of a code, ``""`` when unknown."""
    node = get_node(code) if code else None
    return node.title if node else ""


def find_run(db, run_id: int) -> dict:
    """The stored run with this id.

    Raises:
        ValueError: There is no such run.
    """
    wz = WzStore(db)
    if not wz.wz_tables_exist():
        raise ValueError("this database has no WZ tables, so no runs")
    for run in wz.list_wz_runs():
        if run["id"] == run_id:
            return run
    raise ValueError(f"there is no WZ run {run_id}")


def last_sample_spec(notes: str | None) -> dict | None:
    """The sample of the last invocation recorded in a run's notes.

    Args:
        notes: ``wz_runs.notes``: one JSON object per invocation.

    Returns:
        The last entry with a scope and a seed, or None.
    """
    for line in reversed((notes or "").splitlines()):
        try:
            entry = json.loads(line)
        except ValueError:
            continue
        if isinstance(entry, dict) and "scope" in entry and "seed" in entry:
            return entry
    return None


def redraw_sample(db, spec: dict) -> Sample:
    """Draw a recorded sample again.

    Args:
        db: The manager.
        spec: ``Sample.spec()`` as stored in the notes.

    Returns:
        The same websites, as long as the scope's companies did not change.
    """
    wz = WzStore(db)
    scope = spec.get("scope") or DEFAULT_SCOPE
    parts = [name for name, _ in scope_parts(scope)]
    return draw_sample(wz.get_wz_scope_website_parts(scope), parts,
                       spec.get("sample"), int(spec["seed"]),
                       spec.get("weights") or None, scope)


def run_websites(db, run_id: int, results: Mapping[str, dict]) -> set[str]:
    """Every website a run worked on: a stored verdict, or a batch request.

    Args:
        db: The manager.
        run_id: The run.
        results: Its stored verdicts by website.

    Returns:
        The websites, including those still in flight or released.
    """
    wz = WzStore(db)
    websites = set(results)
    for job in wz.get_wz_batch_jobs(run_id=run_id, task="judge"):
        websites.update(row["website"] for row in
                        wz.get_wz_batch_requests(job["id"], unresolved_only=False))
    return websites


def check_redraw(spec: dict, redrawn: Sample, worked_on: set[str]) -> str | None:
    """Why a sample drawn again cannot stand for the one the run drew.

    The notes record the drawn websites' digest (:meth:`batch.Sample.digest`);
    the same parameters draw other websites once the scope's companies
    change, or did before the tie-break fix. Notes written before digests
    existed are checked against the websites the run worked on instead.

    Args:
        spec: The notes' sample entry.
        redrawn: The sample drawn again from it.
        worked_on: :func:`run_websites`.

    Returns:
        The reason, or None when the redrawn sample is the run's.
    """
    digest = spec.get("digest")
    if digest:
        if redrawn.digest() == digest:
            return None
        count = spec.get("count")
        drawn = f"{count:,}" if isinstance(count, int) else "?"
        return (f"the sample drawn again from the run's notes (seed "
                f"{spec.get('seed')}, {len(redrawn.websites):,} websites) is not "
                f"the one the run drew ({drawn} websites): their digests differ, "
                f"so the scope's companies or the sampling changed since")
    outside = worked_on - set(redrawn.websites)
    if outside:
        return (f"the sample drawn again from the run's notes (seed "
                f"{spec.get('seed')}) leaves out {len(outside):,} of the "
                f"{len(worked_on):,} websites the run worked on (its notes "
                f"predate sample digests)")
    return None


def build_report(db, run_id: int, sample: Sample | None = None) -> dict:
    """Collect everything the report and the CSV show.

    By default the report covers the run's last sample, drawn again from
    its notes, so websites that came back dead or empty from the crawl
    appear too; but only when that draw is provably the run's own
    (:func:`check_redraw`). Otherwise it covers the websites the run worked
    on (:func:`run_websites`) and says why in ``warning``.

    Args:
        db: The manager.
        run_id: The run.
        sample: The websites to cover; by default see above.

    Returns:
        ``run``, ``sample`` (or None), ``covers`` (a description),
        ``warning`` (or None), ``rows`` (one dict per website with
        ``website``, ``companies``, ``parts``, ``crawl_status`` and
        ``result`` or None) and ``outside`` (verdicts of the run outside the
        covered websites).
    """
    wz = WzStore(db)
    run = find_run(db, run_id)
    results = {row["website"]: row for row in wz.get_wz_results(run_id=run_id)}
    worked_on = run_websites(db, run_id, results)
    covers = "every website the run worked on (a verdict or a batch request)"
    warning = None
    scope = DEFAULT_SCOPE
    if sample is None:
        spec = last_sample_spec(run.get("notes"))
        if spec is not None:
            scope = spec.get("scope") or DEFAULT_SCOPE
            redrawn = redraw_sample(db, spec)
            warning = check_redraw(spec, redrawn, worked_on)
            if warning is None:
                sample = redrawn
                covers = ("the run's last sample, drawn again from its notes"
                          + (" (digest verified)" if spec.get("digest") else ""))
    else:
        covers = "the sample given on the command line"
    if sample is not None:
        scope = sample.scope
    website_parts = wz.get_wz_scope_website_parts(scope)
    websites = list(sample.websites) if sample is not None else sorted(worked_on)
    overview = wz.get_wz_site_overview(websites)
    rows = []
    for website in websites:
        site = overview.get(website, {})
        rows.append({
            "website": website,
            "companies": site.get("companies") or [],
            "parts": website_parts.get(website, ()),
            "crawl_status": site.get("crawl_status"),
            "result": results.get(website),
        })
    covered = set(websites)
    if warning:
        logger.warning("run %d: %s", run_id, warning)
    return {"run": run, "sample": sample, "covers": covers, "warning": warning,
            "rows": rows,
            "outside": sum(1 for website in results if website not in covered)}


def _pct(part: int, whole: int) -> str:
    """A share as text."""
    return f"{part / whole:6.1%}" if whole else "     -"


def _quantiles(values: list[float]) -> str:
    """p10, p25, median and p75 of values."""
    if not values:
        return "-"
    ordered = sorted(values)

    def at(share: float) -> float:
        return ordered[min(len(ordered) - 1, int(share * len(ordered)))]

    return (f"p10 {at(0.10):.2f}  p25 {at(0.25):.2f}  median {at(0.50):.2f}  "
            f"p75 {at(0.75):.2f}")


def format_report(report: dict, top: int = 15) -> str:
    """The summary printed by ``report``.

    Args:
        report: :func:`build_report`'s result.
        top: How many primary codes to list.

    Returns:
        The text.
    """
    run, rows = report["run"], report["rows"]
    settings = JudgeSettings.from_run(run)
    sample: Sample | None = report["sample"]
    lines = [f"WZ run {run['id']}: {settings.describe()}",
             f"  status {run['status']}, "
             f"{'published' if run['published'] else 'unpublished'}; created "
             f"{run['created_at']:%Y-%m-%d %H:%M} on {run.get('host') or '?'}"]
    if sample is not None:
        weights = ", ".join(f"{part}={weight:g}" for part, weight
                            in (sample.weights or {}).items())
        lines.append(f"  covers {report['covers']}: {len(sample.websites):,} "
                     f"websites (seed {sample.seed}"
                     + (f"; {weights}" if weights else "") + ")")
    else:
        lines.append(f"  covers {report['covers']}: {len(rows):,} websites")
    if report.get("warning"):
        lines.append(f"  WARNING: {report['warning']}. Sites of the sample the "
                     f"run never reached (dead or empty crawls) are therefore "
                     f"missing here")
    if report["outside"]:
        lines.append(f"  ({report['outside']:,} verdicts of this run lie outside "
                     f"these websites)")

    total = len(rows)
    crawl = Counter(row["crawl_status"] or "not crawled" for row in rows)
    lines += ["", f"{'crawl status':<28}{'websites':>9}{'share':>9}"]
    for status, count in crawl.most_common():
        lines.append(f"  {status:<26}{count:>9,}{_pct(count, total):>9}")

    ok_rows = [row for row in rows if row["crawl_status"] == "ok"]
    results = [row["result"] for row in rows if row["result"] is not None]
    outcomes = Counter(result["outcome"] for result in results)
    unclassified = sum(1 for row in ok_rows if row["result"] is None)
    lines += ["", f"outcome of the {len(ok_rows):,} classifiable websites"]
    for outcome in ("coded", "refused", "error"):
        lines.append(f"  {outcome:<26}{outcomes.get(outcome, 0):>9,}"
                     f"{_pct(outcomes.get(outcome, 0), len(ok_rows)):>9}")
    lines.append(f"  {'not classified yet':<26}{unclassified:>9,}"
                 f"{_pct(unclassified, len(ok_rows)):>9}")

    coded = [result for result in results if result["outcome"] == "coded"]
    multi = sum(1 for result in coded if len(result["codes"]) >= 2)
    primaries = [result["codes"][0] for result in coded if result["codes"]]
    rank_one = sum(1 for code in primaries if code.get("retriever_rank") == 1)
    overruled = sum(1 for code in primaries
                    if (code.get("retriever_rank") or 0) > 3)
    levels = Counter(code.get("self_confidence") or "?" for code in primaries)
    languages = Counter(result["language"] or "?" for result in results
                        if result["outcome"] != "error")
    mismatch = sum(1 for result in results if result.get("language_mismatch"))
    lines += [
        "", "codes",
        f"  {'with 2 or more codes':<26}{multi:>9,}{_pct(multi, len(coded)):>9}"
        f"  of coded",
        f"  {'primary = retriever top-1':<26}{rank_one:>9,}"
        f"{_pct(rank_one, len(primaries)):>9}",
        f"  {'judge overruled (rank > 3)':<26}{overruled:>9,}"
        f"{_pct(overruled, len(primaries)):>9}",
        "  self-confidence           " + ", ".join(
            f"{level} {count:,}" for level, count in levels.most_common()),
        "  combined confidence       " + _quantiles(
            [float(code["confidence"]) for code in primaries
             if code.get("confidence") is not None]),
        "  language                  " + ", ".join(
            f"{language} {count:,}" for language, count
            in languages.most_common(5)) + f"; mismatch flagged {mismatch:,}",
    ]

    by_code = Counter(code["code"] for code in primaries)
    if by_code:
        lines += ["", f"top {min(top, len(by_code))} primary codes "
                      f"({len(by_code):,} distinct)"]
        for code, count in by_code.most_common(top):
            lines.append(f"  {code}  {title_of(code)[:52]:<52}{count:>6,}"
                         f"{_pct(count, len(primaries)):>8}")

    errors = Counter((result.get("error") or "?")[:90] for result in results
                     if result["outcome"] == "error")
    if errors:
        lines += ["", "errors"]
        lines += [f"  {count:>5,}  {message}" for message, count
                  in errors.most_common(8)]

    parts = [name for name, _ in scope_parts(sample.scope if sample else
                                             DEFAULT_SCOPE)]
    lines += ["", "per scope part (a website in several parts counts in each)",
              f"  {'part':<14}{'websites':>9}{'ok':>7}{'coded':>7}{'refused':>8}"
              f"{'error':>7}{'open':>7}"]
    for part in parts:
        members = [row for row in rows if part in row["parts"]]
        counts = Counter(row["result"]["outcome"] for row in members
                         if row["result"] is not None)
        ok_count = sum(1 for row in members if row["crawl_status"] == "ok")
        still = sum(1 for row in members
                    if row["crawl_status"] == "ok" and row["result"] is None)
        lines.append(f"  {part:<14}{len(members):>9,}{ok_count:>7,}"
                     f"{counts.get('coded', 0):>7,}{counts.get('refused', 0):>8,}"
                     f"{counts.get('error', 0):>7,}{still:>7,}")

    verdicts = run["sites_coded"] + run["sites_refused"]
    per_verdict = run["cost_usd"] / verdicts if verdicts else 0.0
    from enrichment.wz_classifier.contacts_stage import contacts_report_lines

    lines += contacts_report_lines([row["result"] for row in rows
                                    if row["result"] is not None], run)
    lines += ["", "cost (the whole run, every invocation)",
              f"  ${run['cost_usd']:.4f}: prompt {run['prompt_tokens']:,} tokens "
              f"(cached {run.get('cached_tokens', 0):,}), output "
              f"{run['output_tokens']:,}, thinking {run['thinking_tokens']:,}; "
              f"embedding {run['embed_chars']:,} characters",
              f"  judged {verdicts:,} (coded {run['sites_coded']:,}, refused "
              f"{run['sites_refused']:,}), failed {run['sites_failed']:,}, "
              f"reused {run['sites_reused']:,}"]
    if verdicts:
        lines.append(f"  ${per_verdict:.5f} per judged verdict, all costs of "
                     f"the run included")
        per_doc = _projected_usd_per_doc(run, verdicts)
        if per_doc is not None:
            lines.append(f"  10,000 more websites (~7,900 usable) would cost about "
                         f"${per_doc * 7_900:,.2f} (${per_doc:.5f} per document: "
                         f"the judge's tokens per verdict, plus "
                         f"${PILOT_EMBED_USD_PER_DOC:.5f} embedding)")
    return "\n".join(lines)


def _projected_usd_per_doc(run: Mapping, verdicts: int) -> float | None:
    """What one more document would cost, judged with this run's settings.

    The run's ``cost_usd`` also holds the embedding of every document it ever
    retrieved, judged or not (a pilot embeds candidates for documents that
    end as errors or stay open), so dividing it by the verdicts overstated a
    projection. This prices the judge's tokens per verdict and adds one
    document's embedding.

    Args:
        run: The run row.
        verdicts: Coded plus refused verdicts, at least 1.

    Returns:
        USD per document, or None when the run's settings cannot be read.
    """
    try:
        settings = JudgeSettings.from_run(run)
    except (KeyError, TypeError, ValueError) as exc:
        logger.warning("no cost projection: the run's settings are unreadable "
                       "(%s)", exc)
        return None
    judge_usd = settings.cost_usd(TokenUsage(
        prompt=int(run["prompt_tokens"]), output=int(run["output_tokens"]),
        thinking=int(run["thinking_tokens"]),
        cached=int(run.get("cached_tokens") or 0)))
    return judge_usd / verdicts + PILOT_EMBED_USD_PER_DOC


def _excel_text(value: object) -> str:
    """A text cell that Excel shows as text, never runs as a formula."""
    text = "" if value is None else str(value)
    return "'" + text if text.startswith(_FORMULA_START) else text


def _excel_number(value: object, digits: int) -> str:
    """A number with a decimal comma, as German Excel reads it."""
    if value is None:
        return ""
    return f"{float(value):.{digits}f}".replace(".", ",")


def csv_rows(report: dict) -> list[list[str]]:
    """The CSV body: one row per covered website."""
    out = []
    for row in report["rows"]:
        result = row["result"] or {}
        codes = result.get("codes") or []
        primary = codes[0] if codes else {}
        secondary = codes[1:]
        names = row["companies"]
        name_text = " | ".join(names[:MAX_NAMES])
        if len(names) > MAX_NAMES:
            name_text += f" | (+{len(names) - MAX_NAMES})"
        outcome = result.get("outcome") or (
            "not classified" if row["crawl_status"] == "ok" else "")
        classified_at = result.get("classified_at")
        out.append([
            _excel_text(row["website"]),
            _excel_text(name_text),
            _excel_text(" + ".join(row["parts"])),
            _excel_text(row["crawl_status"] or "not crawled"),
            _excel_text(outcome),
            _excel_text(primary.get("code", "")),
            _excel_text(title_of(primary.get("code", ""))),
            _excel_text(", ".join(code["code"] for code in secondary)),
            _excel_text(" | ".join(title_of(code["code"]) for code in secondary)),
            _excel_text(primary.get("self_confidence", "")),
            _excel_number(primary.get("confidence"), 2),
            _excel_text(primary.get("retriever_rank", "") or ""),
            _excel_text(result.get("evidence")),
            _excel_text(result.get("reasoning")),
            _excel_text(result.get("language", "")),
            ("yes" if result.get("language_mismatch") else "no") if result else "",
            _excel_number(result.get("score_margin"), 4),
            _excel_text(result.get("error")),
            _excel_text(result.get("attempts", "")),
            classified_at.strftime("%Y-%m-%d %H:%M") if classified_at else "",
        ])
    return out


def write_csv(report: dict, path: Path) -> int:
    """Write the report's CSV for German Excel.

    Args:
        report: :func:`build_report`'s result.
        path: Destination file.

    Returns:
        Rows written, header excluded.
    """
    rows = csv_rows(report)
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", encoding="utf-8-sig", newline="") as handle:
        writer = csv.writer(handle, delimiter=";", quoting=csv.QUOTE_MINIMAL)
        writer.writerow(CSV_COLUMNS)
        writer.writerows(rows)
    return len(rows)


def compare_runs(db, run_a: int, run_b: int) -> dict:
    """Pair two runs' primary codes on the documents both judged.

    Args:
        db: The manager.
        run_a: First run.
        run_b: Second run.

    Returns:
        ``pairs`` (website, primary A, primary B; ``""`` is a refusal),
        ``compared``, ``identical`` and ``differences``.
    """
    wz = WzStore(db)
    find_run(db, run_a)
    find_run(db, run_b)
    pairs = wz.compare_wz_runs(run_a, run_b)
    differences = [pair for pair in pairs if pair[1] != pair[2]]
    return {"run_a": run_a, "run_b": run_b, "pairs": pairs,
            "compared": len(pairs), "identical": len(pairs) - len(differences),
            "differences": differences}


def format_compare(comparison: dict) -> str:
    """Render :func:`compare_runs`."""
    compared = comparison["compared"]
    identical = comparison["identical"]
    lines = [f"runs {comparison['run_a']} and {comparison['run_b']}: "
             f"{compared:,} documents judged by both (same content, no errors)",
             f"identical primary codes  {identical:,}/{compared:,}"
             f" ({identical / compared:.1%})" if compared else
             "identical primary codes  - (nothing to compare)"]
    for website, code_a, code_b in comparison["differences"]:
        lines.append(f"  {website}: {code_a or 'KEINER'} {title_of(code_a)[:40]} "
                     f"-> {code_b or 'KEINER'} {title_of(code_b)[:40]}")
    return "\n".join(lines)


def write_compare_csv(comparison: dict, path: Path) -> int:
    """Write every compared pair for German Excel."""
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", encoding="utf-8-sig", newline="") as handle:
        writer = csv.writer(handle, delimiter=";")
        writer.writerow(["website", "primary_a", "title_a", "primary_b",
                         "title_b", "identical"])
        for website, code_a, code_b in comparison["pairs"]:
            writer.writerow([_excel_text(website), code_a, title_of(code_a),
                             code_b, title_of(code_b),
                             "yes" if code_a == code_b else "no"])
    return len(comparison["pairs"])


def format_show(db, website: str) -> str:
    """Everything stored about one website.

    Args:
        db: The manager.
        website: The ``companies.website`` value, exactly as stored.

    Returns:
        The text.
    """
    wz = WzStore(db)
    site = wz.get_wz_site_overview([website]).get(website, {})
    names = site.get("companies") or []
    lines = [f"website   {website}",
             f"companies {' | '.join(names[:MAX_NAMES]) or '-'}"
             + (f" (+{len(names) - MAX_NAMES})" if len(names) > MAX_NAMES else "")]
    if site.get("crawl_status"):
        lines.append(f"crawl     {site['crawl_status']}, fetched "
                     f"{site['fetched_at']:%Y-%m-%d %H:%M}, signal "
                     f"{site['signal_score']}, hash "
                     f"{(site['content_hash'] or '')[:12]}")
    else:
        lines.append("crawl     never crawled")
    if not wz.wz_tables_exist():
        lines.append("verdicts  none (no WZ tables in this database)")
        return "\n".join(lines)
    results = wz.get_wz_results(websites=[website])
    if not results:
        lines.append("verdicts  none")
        return "\n".join(lines)
    for result in results:
        flags = ["published" if result["published"] else "unpublished"]
        if result["is_current"]:
            flags.append("CURRENT")
        lines.append(f"run {result['run_id']:<4} {result['judge_model']} "
                     f"({result['execution_mode']}) {', '.join(flags)}: "
                     f"{result['outcome']}, {result['classified_at']:%Y-%m-%d %H:%M}"
                     + ("" if result["content_hash"] == site.get("content_hash")
                        else "  [made for an older document]"))
        for code in result["codes"]:
            confidence = code.get("confidence")
            lines.append(
                f"   {code['rank']}. {code['code']}  {title_of(code['code'])[:56]}"
                f"  confidence {'-' if confidence is None else f'{confidence:.2f}'}"
                f", self {code.get('self_confidence') or '-'}, retriever "
                f"#{code.get('retriever_rank') or '-'}")
        if result.get("evidence"):
            lines.append(f"   evidence:  {result['evidence']}")
        if result.get("reasoning"):
            lines.append(f"   reasoning: {result['reasoning']}")
        if result.get("error"):
            lines.append(f"   error:     {result['error']}")
    return "\n".join(lines)


def format_runs(runs: list[dict]) -> str:
    """Render ``list_wz_runs`` as a table."""
    if not runs:
        return "no runs"
    lines = [f"{'id':>4}  {'status':<15} {'pub':<4} {'mode':<11} {'model':<22} "
             f"{'thinking':<11} {'coded':>7} {'refus.':>6} {'failed':>6} "
             f"{'reused':>6} {'cost':>9} {'current':>8}  created"]
    for run in runs:
        settings = JudgeSettings.from_run(run)
        lines.append(
            f"{run['id']:>4}  {run['status']:<15} "
            f"{'yes' if run['published'] else 'no':<4} {settings.mode:<11} "
            f"{run['judge_model']:<22} {settings.thinking_label():<11} "
            f"{run['sites_coded']:>7,} {run['sites_refused']:>6,} "
            f"{run['sites_failed']:>6,} {run['sites_reused']:>6,} "
            f"${run['cost_usd']:>8.4f} {run['current_sites']:>8,}  "
            f"{run['created_at']:%Y-%m-%d %H:%M}"
            + (f"  [{run['variant']}]" if run.get("variant") else ""))
    return "\n".join(lines)


def _report_sample(db, args) -> Sample | None:
    """The sample ``report`` was told to cover, or None for the default."""
    wz = WzStore(db)
    if args.sample is None:
        return None
    scope = args.scope or DEFAULT_SCOPE
    parts = [name for name, _ in scope_parts(scope)]
    weights = (parse_part_weights(args.part_weights, parts)
               if args.part_weights else None)
    if args.seed is None:
        raise ValueError("--sample needs --seed")
    return draw_sample(wz.get_wz_scope_website_parts(scope), parts, args.sample,
                       args.seed, weights, scope)


def _apply_contacts(db, run_id: int) -> int:
    """Apply a run's stored Impressum contacts and print what it did.

    Returns:
        How many websites carried contacts; nothing is printed for none.
    """
    from enrichment.wz_classifier.contacts import apply_run_contacts, format_contacts

    summary = apply_run_contacts(db, run_id)
    if summary.websites:
        print(format_contacts(run_id, summary))
    return summary.websites


def command_report(args, config) -> int:
    """``runs``, ``publish``, ``unpublish``, ``contacts``, ``compare``, ``show``,
    ``report``, ``export``.

    Args:
        args: Parsed arguments.
        config: The read-only configuration.

    Returns:
        Exit code.
    """
    from enrichment.wz_classifier.batch import open_database

    db = open_database(config, args.db_name)
    wz = WzStore(db)
    try:
        if args.command == "show":
            print(format_show(db, args.website))
            return 0
        if not wz.wz_tables_exist():
            print("this database has no WZ tables: nothing has been classified "
                  "here yet")
            return 1
        if args.command == "runs":
            print(format_runs(wz.list_wz_runs()))
        elif args.command in ("publish", "unpublish"):
            find_run(db, args.run_id)
            changed = wz.set_wz_run_published(args.run_id, args.command == "publish")
            print(f"run {args.run_id} {args.command}ed; {changed:,} websites' "
                  f"current codes changed")
            if args.command == "publish":
                _apply_contacts(db, args.run_id)
        elif args.command == "contacts":
            find_run(db, args.run_id)
            if not _apply_contacts(db, args.run_id):
                print(f"run {args.run_id} has no stored contacts: run its "
                      f"contacts stage first (run ... --stage contacts)")
                return 1
        elif args.command == "compare":
            comparison = compare_runs(db, args.run_a, args.run_b)
            print(format_compare(comparison))
            if args.csv:
                count = write_compare_csv(comparison, args.csv)
                print(f"wrote {count:,} pairs to {args.csv}")
        elif args.command == "report":
            report = build_report(db, args.run_id, _report_sample(db, args))
            print(format_report(report))
            if args.csv:
                count = write_csv(report, args.csv)
                print(f"\nwrote {count:,} rows to {args.csv} (UTF-8 with BOM, "
                      f"';' separated, decimal comma)")
        elif args.command == "export":
            from enrichment.wz_classifier.export import export_run

            summary = export_run(db, args.run_id, args.out,
                                 with_crawl_cache=args.with_crawl_cache)
            print(f"wrote {args.out}: run {args.run_id}, {summary['results']:,} "
                  f"verdicts, {summary['codes']:,} codes"
                  + (f", {summary['crawls']:,} crawl cache rows"
                     if args.with_crawl_cache else ""))
            print(f"apply with: psql -v ON_ERROR_STOP=1 -h HOST -U USER -d DATABASE "
                  f"-f {args.out}")
        return 0
    except ValueError as exc:
        print(exc)
        return 1
    finally:
        db.disconnect()

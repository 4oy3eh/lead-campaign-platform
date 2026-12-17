#!/usr/bin/env python3
"""Command line for the evaluation harness.

The whole loop, in the order it is used::

    python -m eval.run_eval sample --n 300      # draw a worklist + reading sheet
    <fill in eval/golden/sheet_doc_quality.txt>
    python -m eval.run_eval ingest --annotator NK
    python -m eval.run_eval judge               # label the same documents by LLM
    python -m eval.run_eval calibrate           # judge vs human, held-out only
    python -m eval.run_eval score                # extractor vs human, reweighted
    python -m eval.run_eval whatif --signal-threshold 8

Only ``sample`` touches the database, and only to read. Every later step runs
off the files that step wrote, which is what makes a run reproducible and the
unit tests possible.
"""
from __future__ import annotations

import argparse
import json
import logging
import random
import sys
from dataclasses import dataclass
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from config_manager import ConfigManager  # noqa: E402
from enrichment.site_extractor.cache import from_json, to_json  # noqa: E402
from enrichment.site_extractor.models import (  # noqa: E402
    STATUS_OK,
    CompactSiteDoc,
    ExtractConfig,
    config_from_mapping,
)
from eval import frame as site_frame  # noqa: E402
from eval import labels as label_store  # noqa: E402
from eval import ci, metrics, replay, sampler, whatif  # noqa: E402
from eval.tasks import Task, get_task  # noqa: E402

logger = logging.getLogger("eval")


@dataclass(frozen=True)
class Paths:
    """Every file one task's evaluation reads or writes.

    Attributes:
        worklist: Blind sample the annotator and the judge both work from.
        sheet: Stem of the human reading sheets; the sheets themselves are
            numbered chunks beside it (see :meth:`sheet_chunk`).
        golden: Hand labels — the reference everything is measured against.
        judged: The judge's labels for the same documents.
        snapshot: Full cached documents for the sampled sites, so scoring and
            simulation never need the database again.
        meta: Sampling parameters, for reproducibility.
    """

    worklist: Path
    sheet: Path
    golden: Path
    judged: Path
    snapshot: Path
    meta: Path

    @classmethod
    def for_task(cls, task: Task) -> Paths:
        """Return the default file set for *task*.

        Args:
            task: The labelling task.

        Returns:
            The paths.
        """
        golden_dir = label_store.GOLDEN_DIR
        reports = label_store.REPORTS_DIR
        return cls(
            worklist=golden_dir / f"worklist_{task.name}.jsonl",
            sheet=golden_dir / f"sheet_{task.name}.txt",
            golden=golden_dir / f"{task.name}.jsonl",
            judged=reports / f"judged_{task.name}.jsonl",
            snapshot=reports / f"snapshot_{task.name}.jsonl",
            meta=reports / f"sample_meta_{task.name}.json",
        )

    def sheet_chunk(self, index: int, round_: int = 1) -> Path:
        """Return the path of one numbered sheet.

        Args:
            index: 1-based chunk number.
            round_: 1 for the first pass, 2 for a blind re-label.

        Returns:
            ``sheet_<task>_03.txt``, or ``sheet_<task>_r2_03.txt`` for round 2.
        """
        suffix = "" if round_ == 1 else f"_r{round_}"
        return self.sheet.with_name(f"{self.sheet.stem}{suffix}_{index:02d}.txt")

    def sheet_chunks(self, round_: int = 1) -> list[Path]:
        """Return the sheets that exist on disk for *round_*, in order.

        Args:
            round_: Which labelling round.

        Returns:
            Sorted paths; empty when the sheets were never rendered.
        """
        suffix = "" if round_ == 1 else f"_r{round_}"
        pattern = f"{self.sheet.stem}{suffix}_[0-9][0-9].txt"
        return sorted(self.sheet.parent.glob(pattern))


def main(argv: list[str] | None = None) -> int:
    """Run one harness command.

    Args:
        argv: Command-line arguments; defaults to ``sys.argv[1:]``.

    Returns:
        Process exit code.
    """
    parser = _build_parser()
    args = parser.parse_args(argv)
    logging.basicConfig(
        level=logging.DEBUG if args.verbose else logging.INFO,
        format="%(levelname)-8s %(message)s",
    )
    task = get_task(args.task)
    paths = Paths.for_task(task)
    handlers = {
        "sample": cmd_sample,
        "sheet": cmd_sheet,
        "ingest": cmd_ingest,
        "judge": cmd_judge,
        "calibrate": cmd_calibrate,
        "score": cmd_score,
        "whatif": cmd_whatif,
    }
    return handlers[args.command](args, task, paths)


def _build_parser() -> argparse.ArgumentParser:
    """Build the argument parser.

    Returns:
        The parser, with one subcommand per stage of the loop.
    """
    parser = argparse.ArgumentParser(prog="python -m eval.run_eval")
    parser.add_argument("--task", default="doc_quality", help="Labelling task")
    parser.add_argument("--verbose", action="store_true", help="Debug logging")
    subparsers = parser.add_subparsers(dest="command", required=True)

    sample = subparsers.add_parser("sample", help="Draw a stratified worklist")
    sample.add_argument("--n", type=int, default=300, help="Documents to draw")
    sample.add_argument("--seed", type=int, default=20260822, help="Sampling seed")
    sample.add_argument("--holdout", type=float, default=0.4, help="Held-out share")
    sample.add_argument("--limit", type=int, default=None, help="Cap the corpus read")
    sample.add_argument(
        "--statuses",
        default="",
        help=(
            "Comma-separated statuses to sample from; default all. "
            "'ok,empty,junk' skips dead sites, whose documents are empty and "
            "can only be judged by visiting the site"
        ),
    )
    sample.add_argument(
        "--max-chars",
        type=int,
        default=sampler.DEFAULT_MAX_TEXT_CHARS,
        help="Reading cap per document",
    )
    sample.add_argument(
        "--chunk-size", type=int, default=50, help="Documents per sheet file"
    )
    sample.add_argument(
        "--exclude-legacy",
        action="store_true",
        help=(
            "Skip sites whose every company carries the legacy is_excluded flag. "
            "Operator's call: the flag is noisy and has false positives"
        ),
    )
    sample.add_argument(
        "--max-host-companies",
        type=int,
        default=0,
        help=(
            "Skip chain and franchise pages: sites on a host that carries more "
            "than N companies (rossmann.de carries 1,914). 0 disables"
        ),
    )

    sheet = subparsers.add_parser("sheet", help="Render reading sheets")
    sheet.add_argument(
        "--round",
        type=int,
        default=1,
        help="1 re-renders the worklist; 2 draws a blind re-label of labelled docs",
    )
    sheet.add_argument(
        "--n", type=int, default=40, help="Round 2 only: how many to re-label"
    )
    sheet.add_argument("--seed", type=int, default=20260822, help="Round 2 draw seed")
    sheet.add_argument(
        "--chunk-size", type=int, default=50, help="Documents per sheet file"
    )

    ingest = subparsers.add_parser("ingest", help="Read filled sheets into golden")
    ingest.add_argument(
        "--sheet", default="", help="One sheet file; default reads every chunk"
    )
    ingest.add_argument("--annotator", required=True, help="Who labelled these")
    ingest.add_argument(
        "--round",
        type=int,
        default=1,
        help="2 for a blind re-label, measured as intra-annotator consistency",
    )

    judge = subparsers.add_parser("judge", help="Label the worklist with the LLM")
    judge.add_argument("--split", default="all", choices=("all", "calib", "holdout"))
    judge.add_argument("--limit", type=int, default=None, help="Judge at most N docs")

    calibrate = subparsers.add_parser("calibrate", help="Judge vs human agreement")
    calibrate.add_argument(
        "--split", default="holdout", choices=("all", "calib", "holdout")
    )

    subparsers.add_parser("score", help="Extractor vs human, reweighted to corpus")

    what = subparsers.add_parser("whatif", help="Simulate a threshold or filter change")
    what.add_argument("--signal-threshold", type=int, default=None)
    what.add_argument("--junk-off", default="", help="Comma-separated junk verdicts")
    what.add_argument(
        "--labels",
        default="golden",
        choices=("golden", "judged"),
        help="Which labels to simulate against",
    )
    return parser


def cmd_sample(args, task: Task, paths: Paths) -> int:
    """Draw a worklist from the crawl cache and write it out.

    Args:
        args: Parsed arguments.
        task: The labelling task.
        paths: Output files.

    Returns:
        Exit code.
    """
    config = ConfigManager()
    statuses = tuple(s.strip() for s in args.statuses.split(",") if s.strip())
    docs, dropped = _read_corpus(config, args.limit, statuses, args)
    if not docs:
        logger.error("The crawl cache is empty — nothing to sample")
        return 1
    items = sampler.stratify(
        docs,
        size=args.n,
        seed=args.seed,
        holdout_share=args.holdout,
        max_text_chars=args.max_chars,
    )
    sampled = {item.website for item in items}

    _write_jsonl(paths.worklist, (item.to_row() for item in items))
    _write_jsonl(
        paths.snapshot, (json.loads(to_json(d)) for d in docs if d.website in sampled)
    )
    _write_meta(paths.meta, args, task, docs, items)
    sheets = _write_sheets(
        paths, [item.to_row() for item in items], task, args.chunk_size
    )

    print(f"corpus: {len(docs)} documents, {len(sampler.stratum_sizes(docs))} strata")
    if any(dropped.values()):
        print(
            f"        frame dropped {dropped['legacy_excluded']} legacy-excluded "
            f"and {dropped['chain_host']} chain-host sites"
        )
    stale = replay.stale_count(docs)
    if stale:
        worst = ", ".join(f"{a}->{b}: {n}" for (a, b), n in list(stale.items())[:3])
        print(
            f"        {sum(stale.values())} stored statuses are stale ({worst}); "
            "strata and scores replay the current code"
        )
    held_out = sum(1 for item in items if item.split == sampler.SPLIT_HOLDOUT)
    print(f"sample: {len(items)} documents, {held_out} held out")
    print(f"worklist  {paths.worklist}")
    print(f"sheets    {len(sheets)} files, {sheets[0].name} … {sheets[-1].name}")
    return 0


def cmd_sheet(args, task: Task, paths: Paths) -> int:
    """Render reading sheets: the first pass, or a blind re-label of it.

    Round 2 is the honest substitute for a second annotator. The same documents
    are handed back in a different order, with no answers and no note of what
    was said the first time; the agreement between the two rounds is an upper
    bound on how far any of these labels can be trusted.

    Args:
        args: Parsed arguments.
        task: The labelling task.
        paths: Input and output files.

    Returns:
        Exit code; 1 when there is nothing to render.
    """
    rows = _read_jsonl(paths.worklist)
    if not rows:
        logger.error("No worklist — run 'sample' first")
        return 1
    if args.round != 1:
        rows = _relabel_rows(rows, paths, args.n, args.seed)
        if not rows:
            logger.error("No round-1 labels yet — nothing to re-label")
            return 1

    sheets = _write_sheets(paths, rows, task, args.chunk_size, args.round)
    print(f"round {args.round}: {len(rows)} documents in {len(sheets)} sheets")
    for path in sheets:
        print(f"  {path}")
    if args.round != 1:
        print(
            "fill these in, then: ingest --annotator <the same person> "
            f"--round {args.round}"
        )
    return 0


def cmd_ingest(args, task: Task, paths: Paths) -> int:
    """Read a filled sheet and merge its labels into the golden file.

    Args:
        args: Parsed arguments.
        task: The labelling task.
        paths: Input and output files.

    Returns:
        Exit code; 1 when the sheet held unusable answers.
    """
    sheet_paths = (
        [Path(args.sheet)] if args.sheet else paths.sheet_chunks(args.round)
    )
    missing = [path for path in sheet_paths if not path.exists()]
    if not sheet_paths or missing:
        logger.error(
            f"No sheet to read — run 'sample' (or 'sheet --round {args.round}')"
        )
        return 1
    entries: list[dict[str, str]] = []
    problems: list[str] = []
    for path in sheet_paths:
        found, bad = label_store.parse_sheet(path.read_text(encoding="utf-8"), task)
        entries.extend(found)
        problems.extend(f"{path.name}: {problem}" for problem in bad)
    context = {row["website"]: row for row in _read_jsonl(paths.worklist)}
    records = [
        label_store.LabelRecord(
            website=entry["website"],
            task=task.name,
            task_version=task.version,
            labels={k: v for k, v in entry.items() if k != "website"},
            source=label_store.SOURCE_HUMAN,
            annotator=args.annotator,
            labeled_at=label_store.now_stamp(),
            round=args.round,
            stratum=str(context.get(entry["website"], {}).get("stratum", "")),
            weight=float(context.get(entry["website"], {}).get("weight", 1.0)),
            split=str(context.get(entry["website"], {}).get("split", "")),
        )
        for entry in entries
    ]
    merged = label_store.merge_labels(label_store.read_labels(paths.golden), records)
    label_store.write_labels(paths.golden, merged)

    print(f"ingested {len(records)} labels into {paths.golden} ({len(merged)} total)")
    for problem in problems:
        print(f"  skipped {problem}")
    return 1 if problems else 0


def cmd_judge(args, task: Task, paths: Paths) -> int:
    """Label the worklist with the LLM judge.

    Args:
        args: Parsed arguments.
        task: The labelling task.
        paths: Input and output files.

    Returns:
        Exit code.
    """
    from eval.judge import GeminiJudge

    items = _load_worklist(paths, args.split)
    if args.limit is not None:
        items = items[: args.limit]
    if not items:
        logger.error("Nothing to judge — run 'sample' first")
        return 1

    judge = GeminiJudge.from_config(task, ConfigManager())
    print(
        f"judging {len(items)} documents with {judge.model} "
        f"(prompt {judge.prompt_version})"
    )
    records = judge.judge_all(items, on_progress=_progress)
    print()
    merged = label_store.merge_labels(label_store.read_labels(paths.judged), records)
    label_store.write_labels(paths.judged, merged)
    print(f"wrote {len(records)} judge labels to {paths.judged}")
    print(f"usage: {judge.usage.line()}")
    return 0


def cmd_calibrate(args, task: Task, paths: Paths) -> int:
    """Report judge-versus-human agreement, held-out by default.

    Args:
        args: Parsed arguments.
        task: The labelling task.
        paths: Input files.

    Returns:
        Exit code; 1 when the two sets do not overlap.
    """
    human = label_store.index_by_website(
        label_store.read_labels(paths.golden), label_store.SOURCE_HUMAN, round_=1
    )
    machine = label_store.index_by_website(
        label_store.read_labels(paths.judged), label_store.SOURCE_JUDGE
    )
    shared = _shared_websites(human, machine, args.split)
    if not shared:
        logger.error("No documents carry both a human and a judge label")
        return 1

    print(f"judge vs human on {len(shared)} {args.split} documents")
    for name in task.categorical_fields:
        observations = [
            metrics.Observation(
                gold=human[site].labels.get(name, ""),
                pred=machine[site].labels.get(name, ""),
                weight=human[site].weight,
            )
            for site in shared
        ]
        print("\n".join(metrics.field_report(name, observations).lines()))
        strata = [human[site].stratum for site in shared]
        kappa = ci.bootstrap(observations, metrics.cohen_kappa, strata=strata)
        print(f"    kappa 95% CI  {kappa.render()}")
        if kappa.width > 0.3:
            print(
                "    the interval is wider than 0.30 — too few documents in the "
                "minority class for this number to decide anything"
            )
    print(_calibration_note(args.split))
    return 0


def cmd_score(args, task: Task, paths: Paths) -> int:
    """Score the extractor itself against the human labels.

    Args:
        args: Parsed arguments.
        task: The labelling task.
        paths: Input files.

    Returns:
        Exit code; 1 when there is nothing labelled to score.
    """
    human = label_store.index_by_website(
        label_store.read_labels(paths.golden), label_store.SOURCE_HUMAN, round_=1
    )
    docs = _load_snapshot(paths)
    shared = sorted(set(human) & set(docs))
    if not shared:
        logger.error("No labelled documents in the snapshot — run 'sample' + 'ingest'")
        return 1

    # The stored status is not what the code does today — a third of the cache
    # disagrees with it (see eval.replay), so grading the column would grade a
    # version of the extractor that no longer exists.
    config = _extract_config()
    verdict = {site: replay.current_status(docs[site], config) for site in shared}
    stale = replay.stale_count([docs[site] for site in shared], config)
    if stale:
        print(
            f"note: {sum(stale.values())} of {len(shared)} rows carry a stale "
            "stored status; scored against the replayed verdict"
        )

    observations = [
        metrics.Observation(
            gold=human[site].labels.get("correct_status", ""),
            pred=verdict[site],
            weight=human[site].weight,
        )
        for site in shared
    ]
    print(f"extractor status vs human on {len(shared)} documents, "
          f"reweighted to {sum(o.weight for o in observations):.0f} corpus documents")
    print("\n".join(metrics.field_report("status", observations).lines()))

    cases = [
        metrics.DamageCase(
            website=site,
            kept=verdict[site] == STATUS_OK,
            is_real=human[site].labels.get("is_real_business") == "yes",
            has_signal=human[site].labels.get("has_classifiable_signal") == "yes",
            weight=human[site].weight,
        )
        for site in shared
    ]
    report = metrics.damage(cases)
    print("\nwhat the pipeline keeps and drops (corpus-weighted):")
    print("\n".join(f"  {line}" for line in report.lines()))

    strata = [human[site].stratum for site in shared]
    for label, statistic in (
        ("precision", lambda drawn: metrics.damage(drawn).precision),
        ("recall", lambda drawn: metrics.damage(drawn).recall),
        ("real deleted", lambda drawn: metrics.damage(drawn).real_deleted),
    ):
        interval = ci.bootstrap(cases, statistic, strata=strata)
        print(f"  {label:14} 95% CI  {interval.render()}")

    if report.examples:
        print(f"  deleted real businesses: {', '.join(report.examples)}")
    return 0


def cmd_whatif(args, task: Task, paths: Paths) -> int:
    """Simulate a configuration change against the labelled documents.

    Args:
        args: Parsed arguments.
        task: The labelling task.
        paths: Input files.

    Returns:
        Exit code; 1 when there is nothing labelled to simulate against.
    """
    source = (
        (paths.golden, label_store.SOURCE_HUMAN)
        if args.labels == "golden"
        else (paths.judged, label_store.SOURCE_JUDGE)
    )
    labelled = label_store.index_by_website(
        label_store.read_labels(source[0]), source[1]
    )
    docs = _load_snapshot(paths)
    cases = [
        whatif.LabelledDoc(
            doc=docs[site], labels=record.labels, weight=record.weight
        )
        for site, record in sorted(labelled.items())
        if site in docs
    ]
    if not cases:
        logger.error("No labelled documents in the snapshot")
        return 1

    scenario = whatif.Scenario(
        signal_threshold_words=args.signal_threshold,
        junk_kinds_off=tuple(k for k in args.junk_off.split(",") if k.strip()),
    )
    comparison = whatif.simulate(cases, scenario, _extract_config())
    print(f"{len(cases)} labelled documents ({args.labels})")
    print("\n".join(comparison.lines()))
    return 0


def _write_sheets(
    paths: Paths,
    rows: list[dict],
    task: Task,
    chunk_size: int,
    round_: int = 1,
) -> list[Path]:
    """Render the reading sheets, one file per chunk.

    Split rather than handed over as one file because the annotator works in
    sessions: a chunk is a stopping point, and one botched find-and-replace
    costs fifty documents instead of three hundred.

    Args:
        paths: File set.
        rows: Worklist rows to render.
        task: The labelling task.
        chunk_size: Documents per file; zero or less means one file.
        round_: Which labelling round the sheets belong to.

    Returns:
        The paths written, in order.
    """
    size = chunk_size if chunk_size > 0 else len(rows)
    for stale in paths.sheet_chunks(round_):
        stale.unlink()
    written: list[Path] = []
    for index, start in enumerate(range(0, len(rows), size), 1):
        path = paths.sheet_chunk(index, round_)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(
            label_store.render_sheet(rows[start : start + size], task),
            encoding="utf-8",
        )
        written.append(path)
    return written


def _relabel_rows(rows: list[dict], paths: Paths, count: int, seed: int) -> list[dict]:
    """Pick documents for a blind re-label, in a fresh order.

    Only documents that already carry a round-1 human label are eligible —
    re-labelling something never labelled measures nothing. The order is
    reshuffled so position on the sheet cannot cue the memory of the first pass.

    Args:
        rows: Worklist rows.
        paths: File set, for reading the golden labels.
        count: How many documents to draw.
        seed: Draw seed, so the same subsample can be regenerated.

    Returns:
        The chosen rows.
    """
    labelled = set(
        label_store.index_by_website(
            label_store.read_labels(paths.golden), label_store.SOURCE_HUMAN, round_=1
        )
    )
    eligible = [row for row in rows if row.get("website") in labelled]
    eligible.sort(key=lambda row: str(row.get("website", "")))
    random.Random(f"relabel:{seed}").shuffle(eligible)
    return eligible[:count]


def _progress(done: int, total: int) -> None:
    """Print judging progress on one rewritten line.

    Args:
        done: Documents judged so far.
        total: Documents in the batch.
    """
    print(f"\r  {done}/{total}", end="", flush=True)


def _read_corpus(
    config: ConfigManager,
    limit: int | None,
    statuses: tuple[str, ...] = (),
    args=None,
) -> tuple[list[CompactSiteDoc], dict[str, int]]:
    """Read the crawl cache from PostgreSQL and cut it down to the frame.

    Args:
        config: Application configuration, for the connection parameters.
        limit: Maximum rows to read; None reads everything.
        statuses: Only read rows with one of these statuses; empty reads all.
        args: Parsed arguments, for the frame flags; None keeps every site.

    Returns:
        Pair of (documents, per-reason drop counts). Rows whose stored JSON is
        unreadable are skipped — they are already lost, and one of them must not
        stop a sampling run.

    Raises:
        RuntimeError: When the database cannot be reached.
    """
    from database.connection import Database

    db = Database({**config.get_database_config(), "options": "-c search_path=public"})
    # quiet=True, no startup heal: the harness is a read-only guest and has no business
    # taking DDL locks on the application's tables.
    if not db.connect(quiet=True):
        raise RuntimeError("Cannot connect to PostgreSQL — check config.json")
    try:
        docs = []
        for row in db.site_crawl.iter_site_crawl(limit=limit, statuses=statuses or None):
            doc = from_json(row.get("compact_doc") or "")
            if doc is not None:
                docs.append(doc)
        exclude_legacy = bool(getattr(args, "exclude_legacy", False))
        max_host = int(getattr(args, "max_host_companies", 0) or 0)
        if not exclude_legacy and max_host <= 0:
            return docs, {"legacy_excluded": 0, "chain_host": 0}
        facts = site_frame.load_facts(db)
        return site_frame.apply(docs, facts, exclude_legacy, max_host)
    finally:
        db.disconnect()


def _extract_config() -> ExtractConfig:
    """Return the extractor configuration the application is running with.

    Returns:
        The config, so a simulation is measured against what is deployed rather
        than against the dataclass defaults.
    """
    return config_from_mapping(ConfigManager().settings.extractor.model_dump())


def _load_worklist(paths: Paths, split: str) -> list[sampler.SampleItem]:
    """Read the worklist back as sample items.

    Args:
        paths: File set.
        split: ``all``, ``calib`` or ``holdout``.

    Returns:
        The items, filtered by split.
    """
    items = []
    for row in _read_jsonl(paths.worklist):
        if split != "all" and row.get("split") != split:
            continue
        items.append(
            sampler.SampleItem(
                website=str(row.get("website", "")),
                stratum=str(row.get("stratum", "")),
                weight=float(row.get("weight", 1.0)),
                split=str(row.get("split", "")),
                language=str(row.get("language", "")),
                text=str(row.get("text", "")),
            )
        )
    return items


def _load_snapshot(paths: Paths) -> dict[str, CompactSiteDoc]:
    """Read the sampled documents saved next to the worklist.

    Args:
        paths: File set.

    Returns:
        Website to document.
    """
    docs: dict[str, CompactSiteDoc] = {}
    for row in _read_jsonl(paths.snapshot):
        doc = from_json(json.dumps(row))
        if doc is not None:
            docs[doc.website] = doc
    return docs


def _shared_websites(human: dict, machine: dict, split: str) -> list[str]:
    """Return the websites both sources labelled, filtered by split.

    Args:
        human: Human labels by website.
        machine: Judge labels by website.
        split: ``all``, ``calib`` or ``holdout``.

    Returns:
        Sorted websites.
    """
    return sorted(
        site
        for site in set(human) & set(machine)
        if split == "all" or human[site].split == split
    )


def _calibration_note(split: str) -> str:
    """Return the caveat printed under a calibration report.

    Args:
        split: Which split was measured.

    Returns:
        A warning when the measurement was taken on calibration documents.
    """
    if split == "holdout":
        return "\nMeasured on held-out documents the prompt was not tuned against."
    return (
        "\nWARNING: this split may include documents the prompt was tuned on. "
        "Only the holdout figure is evidence."
    )


def _write_meta(path: Path, args, task: Task, docs: list, items: list) -> None:
    """Record how a sample was drawn, so it can be drawn again.

    Args:
        path: Destination file.
        args: Parsed arguments.
        task: The labelling task.
        docs: The corpus that was sampled.
        items: The resulting sample.
    """
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        json.dumps(
            {
                "task": task.name,
                "task_version": task.version,
                "sampled_at": label_store.now_stamp(),
                "seed": args.seed,
                "size": args.n,
                "statuses": args.statuses or "all",
                "exclude_legacy": bool(args.exclude_legacy),
                "max_host_companies": args.max_host_companies,
                "holdout_share": args.holdout,
                "max_text_chars": args.max_chars,
                "corpus_documents": len(docs),
                "sample_documents": len(items),
                "corpus_strata": sampler.stratum_sizes(docs),
            },
            ensure_ascii=False,
            indent=2,
        ),
        encoding="utf-8",
    )


def _write_jsonl(path: Path, rows) -> int:
    """Write an iterable of JSON-serialisable rows as JSONL.

    Args:
        path: Destination file; parents are created.
        rows: The rows.

    Returns:
        Number of rows written.
    """
    path.parent.mkdir(parents=True, exist_ok=True)
    written = 0
    with path.open("w", encoding="utf-8") as handle:
        for row in rows:
            handle.write(json.dumps(row, ensure_ascii=False) + "\n")
            written += 1
    return written


def _read_jsonl(path: Path) -> list[dict]:
    """Read a JSONL file, skipping damaged lines.

    Args:
        path: File to read; a missing file reads as empty.

    Returns:
        The parsed rows.
    """
    if not path.exists():
        return []
    rows = []
    for number, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
        if not line.strip():
            continue
        try:
            parsed = json.loads(line)
        except ValueError as exc:
            logger.warning(f"{path.name}:{number}: not JSON ({exc})")
            continue
        if isinstance(parsed, dict):
            rows.append(parsed)
    return rows


if __name__ == "__main__":
    raise SystemExit(main())

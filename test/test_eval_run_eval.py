#!/usr/bin/env python3
"""End-to-end tests for the harness CLI, without a database or an API key.

``sample`` is the only command that reads PostgreSQL; everything after it runs
off files. These tests write those files into a temporary directory and drive
the rest of the loop — ingest, score, whatif, calibrate — the way a person does,
which is the only place the glue between the modules is exercised.
"""

from __future__ import annotations

import json
import os
import sys

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from enrichment.site_extractor.cache import to_json  # noqa: E402
from enrichment.site_extractor.models import CompactSiteDoc  # noqa: E402
from eval import run_eval  # noqa: E402
from eval.labels import (  # noqa: E402
    SOURCE_JUDGE,
    LabelRecord,
    render_sheet,
    write_labels,
)
from eval.tasks import DOC_QUALITY_TASK as TASK  # noqa: E402

DOCS = [
    CompactSiteDoc(
        website="thin-real.de",
        assembled_text="TITLE: Tanzschule Beispiel - Tanzkurse in Beispielhausen",
        signal_score=6,
        status="ok",
        language="de",
    ),
    CompactSiteDoc(
        website="fat-real.de",
        assembled_text=" ".join(f"wort{i}" for i in range(400)),
        signal_score=400,
        status="ok",
        language="de",
    ),
    CompactSiteDoc(
        website="thin-junk.de",
        assembled_text="Hello world! Plesk Obsidian 18.0.79",
        signal_score=6,
        status="ok",
        language="en",
    ),
]

ANSWERS = {
    "thin-real.de": ("yes", "yes", "ok"),
    "fat-real.de": ("yes", "yes", "ok"),
    "thin-junk.de": ("no", "no", "junk"),
}


@pytest.fixture
def paths(tmp_path, monkeypatch):
    """Point the CLI at a temporary file set and pre-fill the sample.

    Args:
        tmp_path: pytest's temporary directory.
        monkeypatch: pytest's patcher.

    Returns:
        The :class:`~eval.run_eval.Paths` the commands will use.
    """
    # score and whatif build ConfigManager(), which reads config.json from here.
    monkeypatch.chdir(tmp_path)
    made = run_eval.Paths(
        worklist=tmp_path / "worklist.jsonl",
        sheet=tmp_path / "sheet.txt",
        golden=tmp_path / "golden.jsonl",
        judged=tmp_path / "judged.jsonl",
        snapshot=tmp_path / "snapshot.jsonl",
        meta=tmp_path / "meta.json",
    )
    monkeypatch.setattr(run_eval.Paths, "for_task", classmethod(lambda cls, task: made))
    rows = [
        {
            "website": doc.website,
            "stratum": f"ok|s{index}",
            "weight": 10.0,
            "split": "holdout" if index else "calib",
            "language": doc.language,
            "text": doc.assembled_text,
        }
        for index, doc in enumerate(DOCS)
    ]
    run_eval._write_jsonl(made.worklist, rows)
    run_eval._write_jsonl(made.snapshot, (json.loads(to_json(doc)) for doc in DOCS))
    made.sheet_chunk(1).write_text(render_sheet(rows, TASK), encoding="utf-8")
    return made


def fill_sheet(paths, sites=ANSWERS, round_: int = 1) -> None:
    """Answer every sheet of a round the way an annotator would.

    Args:
        paths: The file set.
        sites: Website to ``(is_real, has_signal, status)`` answers.
        round_: Which round's sheets to fill in.
    """
    separator = "\n### "
    for path in paths.sheet_chunks(round_):
        blocks = path.read_text(encoding="utf-8").split(separator)
        filled = [blocks[0]]
        for block in blocks[1:]:
            website = block.split(None, 1)[1].split("  [")[0]
            real, signal, status = sites[website]
            block = block.replace("is_real_business: \n", f"is_real_business: {real}\n")
            block = block.replace(
                "has_classifiable_signal: \n", f"has_classifiable_signal: {signal}\n"
            )
            block = block.replace("correct_status: \n", f"correct_status: {status}\n")
            if status == "junk":
                block = block.replace(
                    "junk_kind: -\n", "junk_kind: unrendered_template\n"
                )
            filled.append(block)
        path.write_text(separator.join(filled), encoding="utf-8")


def test_ingest_stores_the_sheet_as_golden_labels(paths, capsys):
    """The sheet is the annotator's interface; golden is the artifact."""
    fill_sheet(paths)
    assert run_eval.main(["ingest", "--annotator", "NK"]) == 0
    stored = [json.loads(line) for line in paths.golden.read_text("utf-8").splitlines()]
    assert len(stored) == 3
    assert {row["annotator"] for row in stored} == {"NK"}
    assert {row["weight"] for row in stored} == {10.0}
    by_site = {row["website"]: row["labels"] for row in stored}
    assert by_site["thin-junk.de"]["junk_kind"] == "unrendered_template"
    assert "ingested 3 labels" in capsys.readouterr().out


def test_ingest_reports_a_bad_answer_and_exits_nonzero(paths, capsys):
    """An unusable answer has to be visible, not quietly dropped."""
    fill_sheet(paths)
    sheet = paths.sheet_chunk(1)
    sheet.write_text(
        sheet.read_text("utf-8").replace(
            "correct_status: ok", "correct_status: fine", 1
        ),
        encoding="utf-8",
    )
    assert run_eval.main(["ingest", "--annotator", "NK"]) == 1
    out = capsys.readouterr().out
    assert "skipped" in out
    assert sheet.name in out


def test_sheets_are_split_into_chunks(paths, capsys):
    """The annotator works in sessions, so the sheet comes in stopping points."""
    assert run_eval.main(["sheet", "--chunk-size", "2"]) == 0
    chunks = paths.sheet_chunks()
    assert [path.name for path in chunks] == ["sheet_01.txt", "sheet_02.txt"]
    assert chunks[0].read_text("utf-8").count("\n### ") == 2
    assert chunks[1].read_text("utf-8").count("\n### ") == 1
    assert "3 documents in 2 sheets" in capsys.readouterr().out


def test_ingest_reads_every_chunk(paths):
    """Splitting the sheet must not mean splitting the ingest command."""
    run_eval.main(["sheet", "--chunk-size", "2"])
    fill_sheet(paths)
    assert run_eval.main(["ingest", "--annotator", "NK"]) == 0
    stored = [json.loads(line) for line in paths.golden.read_text("utf-8").splitlines()]
    assert len(stored) == 3


def test_rerendering_sheets_removes_the_stale_ones(paths):
    """A smaller chunk size must not leave orphaned sheets to be ingested twice."""
    run_eval.main(["sheet", "--chunk-size", "1"])
    assert len(paths.sheet_chunks()) == 3
    run_eval.main(["sheet", "--chunk-size", "50"])
    assert len(paths.sheet_chunks()) == 1


def test_round_two_sheet_is_blind_and_only_covers_labelled_documents(paths):
    """The substitute for a second annotator: the same documents, no answers."""
    fill_sheet(paths)
    run_eval.main(["ingest", "--annotator", "NK"])
    paths.golden.write_text(
        "\n".join(
            line
            for line in paths.golden.read_text("utf-8").splitlines()
            if "fat-real.de" not in line
        )
        + "\n",
        encoding="utf-8",
    )
    assert run_eval.main(["sheet", "--round", "2", "--n", "5"]) == 0
    text = "".join(path.read_text("utf-8") for path in paths.sheet_chunks(round_=2))
    assert "thin-real.de" in text and "thin-junk.de" in text
    assert "fat-real.de" not in text
    assert "is_real_business: yes" not in text
    assert paths.sheet_chunks(round_=1) != paths.sheet_chunks(round_=2)


def test_round_two_labels_are_stored_beside_round_one(paths):
    """Consistency is measurable only if the second reading is a separate datum."""
    fill_sheet(paths)
    run_eval.main(["ingest", "--annotator", "NK"])
    run_eval.main(["sheet", "--round", "2", "--n", "3"])
    flipped = dict(ANSWERS, **{"thin-real.de": ("no", "no", "empty")})
    fill_sheet(paths, flipped, round_=2)
    assert run_eval.main(["ingest", "--annotator", "NK", "--round", "2"]) == 0
    stored = [json.loads(line) for line in paths.golden.read_text("utf-8").splitlines()]
    rounds = {(row["website"], row["round"]): row["labels"] for row in stored}
    assert rounds[("thin-real.de", 1)]["correct_status"] == "ok"
    assert rounds[("thin-real.de", 2)]["correct_status"] == "empty"


def test_round_two_without_labels_fails_loudly(paths):
    """Re-labelling documents nobody has labelled measures nothing."""
    assert run_eval.main(["sheet", "--round", "2"]) == 1


def test_score_reports_the_extractor_against_the_labels(paths, capsys):
    """The extractor keeps a junk document here, and the report has to say so."""
    fill_sheet(paths)
    run_eval.main(["ingest", "--annotator", "NK"])
    assert run_eval.main(["score"]) == 0
    out = capsys.readouterr().out
    assert "extractor status vs human on 3 documents" in out
    assert "reweighted to 30 corpus documents" in out
    assert "junk" in out
    assert "thin-junk.de" not in out.split("deleted real businesses")[0].split("\n")[-1]


def test_score_grades_the_current_code_not_the_stored_status(paths, capsys):
    """A third of the real cache is stored under a verdict the code has dropped.

    Scoring the column would grade an extractor that no longer exists, so the
    snapshot's status is replayed and the discrepancy is reported instead.
    """
    stale = json.loads(paths.snapshot.read_text("utf-8").splitlines()[0])
    stale["status"] = "junk"  # what an older version of the filters wrote
    lines = paths.snapshot.read_text("utf-8").splitlines()
    lines[0] = json.dumps(stale, ensure_ascii=False)
    paths.snapshot.write_text("\n".join(lines) + "\n", encoding="utf-8")

    fill_sheet(paths)
    run_eval.main(["ingest", "--annotator", "NK"])
    assert run_eval.main(["score"]) == 0
    out = capsys.readouterr().out
    assert "1 of 3 rows carry a stale stored status" in out
    # thin-real.de is ok under today's threshold, so the replayed verdict keeps
    # it and precision is 20/30. Grading the stored column would have dropped it
    # as junk and reported 10/20 instead — the two numbers tell the versions
    # apart, which is the point of the test.
    assert "precision=0.6667" in out


def test_whatif_prints_the_trade(paths, capsys):
    """The number the harness exists for: real deleted per junk removed."""
    fill_sheet(paths)
    run_eval.main(["ingest", "--annotator", "NK"])
    assert run_eval.main(["whatif", "--signal-threshold", "8"]) == 0
    out = capsys.readouterr().out
    assert "deletes 10.0 real businesses to remove 10.0 junk documents" in out
    assert "thin-real.de" in out


def test_whatif_can_switch_a_junk_detector_off(paths, capsys):
    """Asking what a filter is worth is the same command with another flag."""
    fill_sheet(paths)
    run_eval.main(["ingest", "--annotator", "NK"])
    assert run_eval.main(["whatif", "--junk-off", "consent_banner"]) == 0
    assert "junk detectors off: consent_banner" in capsys.readouterr().out


def test_calibrate_compares_the_judge_with_the_human_on_holdout(paths, capsys):
    """Only held-out documents are evidence, and the report says which."""
    fill_sheet(paths)
    run_eval.main(["ingest", "--annotator", "NK"])
    judged = [
        LabelRecord(
            website=site,
            task=TASK.name,
            task_version=TASK.version,
            labels=TASK.normalize(
                {
                    "is_real_business": answers[0],
                    "has_classifiable_signal": answers[1],
                    "correct_status": answers[2],
                    "junk_kind": "unrendered_template",
                    "note": "",
                }
            ),
            source=SOURCE_JUDGE,
            annotator="gemini-2.5-flash-lite",
            split="holdout",
            weight=10.0,
        )
        for site, answers in ANSWERS.items()
    ]
    write_labels(paths.judged, judged)
    assert run_eval.main(["calibrate"]) == 0
    out = capsys.readouterr().out
    assert "judge vs human on 2 holdout documents" in out
    assert "held-out documents the prompt was not tuned against" in out


def test_calibrate_without_judge_labels_fails_loudly(paths):
    """A missing judging pass must not read as perfect agreement."""
    fill_sheet(paths)
    run_eval.main(["ingest", "--annotator", "NK"])
    assert run_eval.main(["calibrate"]) == 1


def test_score_without_labels_fails_loudly(paths):
    """Nothing labelled means nothing measured, and a non-zero exit code."""
    assert run_eval.main(["score"]) == 1

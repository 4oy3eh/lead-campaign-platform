#!/usr/bin/env python3
"""Unit tests for the task contract and the label store.

Offline, on temporary files. Two properties carry the weight here: a hand-edited
answer can never enter the golden file as a label without being validated, and a
re-label never overwrites the judgement it should be compared against.
"""

from __future__ import annotations

import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from eval.labels import (  # noqa: E402
    SOURCE_HUMAN,
    SOURCE_JUDGE,
    LabelRecord,
    index_by_website,
    merge_labels,
    parse_sheet,
    read_labels,
    render_sheet,
    write_labels,
)
from eval.tasks import DOC_QUALITY_TASK as TASK  # noqa: E402
from eval.tasks import NOT_APPLICABLE, get_task  # noqa: E402

GOOD = {
    "is_real_business": "yes",
    "has_classifiable_signal": "yes",
    "correct_status": "ok",
    "junk_kind": NOT_APPLICABLE,
    "note": "",
}


def record(website: str, **kwargs) -> LabelRecord:
    """Build a label record with sane defaults.

    Args:
        website: Cache key.
        **kwargs: Overrides for any record field.

    Returns:
        The record.
    """
    values = {
        "task": TASK.name,
        "task_version": TASK.version,
        "labels": dict(GOOD),
        "source": SOURCE_HUMAN,
        "annotator": "NK",
    }
    values.update(kwargs)
    return LabelRecord(website=website, **values)


def test_unknown_task_is_refused():
    """A typo on the command line must not evaluate a different task."""
    try:
        get_task("doc_qualitz")
    except KeyError as exc:
        assert "doc_quality" in str(exc)
    else:
        raise AssertionError("an unknown task name was accepted")


def test_schema_constrains_every_field_to_its_answers():
    """Constrained decoding is what makes the judge's reply machine-readable."""
    schema = TASK.response_schema()
    assert schema["properties"]["correct_status"]["enum"] == [
        "ok",
        "empty",
        "junk",
        "dead",
    ]
    assert NOT_APPLICABLE in schema["properties"]["junk_kind"]["enum"]
    assert "enum" not in schema["properties"]["note"]
    assert set(schema["required"]) == {field.name for field in TASK.fields}


def test_junk_kind_is_required_only_for_junk():
    """The conditional field is the one place the label set is not flat."""
    junk = dict(GOOD, correct_status="junk", junk_kind="")
    assert "junk_kind: missing" in TASK.validate(junk)
    assert TASK.validate(dict(junk, junk_kind="parked")) == ()
    assert TASK.validate(GOOD) == ()


def test_normalize_blanks_a_junk_kind_on_a_real_document():
    """An answer that cannot apply is cleared rather than silently kept."""
    cleaned = TASK.normalize(dict(GOOD, junk_kind="parked"))
    assert cleaned["junk_kind"] == NOT_APPLICABLE


def test_parse_response_reads_a_fenced_reply():
    """JSON mode should make this unnecessary; a paid call is worth the belt."""
    raw = '```json\n{"is_real_business": "NO", "has_classifiable_signal": "no", '
    raw += '"correct_status": "junk", "junk_kind": "parked", "note": ""}\n```'
    assert TASK.parse_response(raw)["is_real_business"] == "no"
    assert TASK.parse_response("not json at all") is None
    assert TASK.parse_response("[1, 2]") is None


def test_sheet_round_trip():
    """What the annotator fills in comes back as exactly those labels."""
    rows = [{"website": "cafe.de", "language": "de", "text": "TITLE: Cafe Beispiel"}]
    sheet = render_sheet(rows, TASK)
    filled = (
        sheet.replace("is_real_business: \n", "is_real_business: yes\n")
        .replace("has_classifiable_signal: \n", "has_classifiable_signal: yes\n")
        .replace("correct_status: \n", "correct_status: ok\n")
    )
    entries, problems = parse_sheet(filled, TASK)
    assert problems == []
    assert entries == [{"website": "cafe.de", **GOOD}]


def test_an_untouched_block_is_skipped_not_reported():
    """Stopping halfway through a sheet is normal and must not raise errors."""
    rows = [{"website": "a.de", "language": "de", "text": "x"}]
    entries, problems = parse_sheet(render_sheet(rows, TASK), TASK)
    assert entries == []
    assert problems == []


def test_an_illegal_answer_is_reported_and_never_stored():
    """A typo must not become a label; the annotator has to see it."""
    rows = [{"website": "a.de", "language": "de", "text": "x"}]
    filled = render_sheet(rows, TASK).replace(
        "is_real_business: \n", "is_real_business: propably\n"
    )
    entries, problems = parse_sheet(filled, TASK)
    assert entries == []
    assert problems and "a.de" in problems[0]


def test_labels_survive_a_file_round_trip(tmp_path):
    """The golden file is the artifact; it has to read back identically."""
    path = tmp_path / "doc_quality.jsonl"
    written = [
        record("a.de"),
        record("b.de", labels=dict(GOOD, correct_status="empty")),
    ]
    assert write_labels(path, written) == 2
    back = read_labels(path)
    assert [r.website for r in back] == ["a.de", "b.de"]
    assert back[1].labels["correct_status"] == "empty"


def test_a_damaged_line_costs_one_label_not_the_file(tmp_path):
    """Hand-edited files are the normal case here."""
    path = tmp_path / "doc_quality.jsonl"
    write_labels(path, [record("a.de")])
    with path.open("a", encoding="utf-8") as handle:
        handle.write("{not json\n")
        handle.write('{"website": "", "labels": {}}\n')
    assert [r.website for r in read_labels(path)] == ["a.de"]


def test_merge_replaces_the_same_judgement_and_keeps_a_different_one():
    """Re-reading a document updates it; re-reading it blind is a new datum."""
    first = record("a.de")
    corrected = record("a.de", labels=dict(GOOD, correct_status="empty"))
    second_round = record("a.de", round=2)
    merged = merge_labels([first], [corrected, second_round])
    assert len(merged) == 2
    assert merged[0].labels["correct_status"] == "empty"
    assert merged[1].round == 2


def test_index_filters_by_source_and_round():
    """Calibration compares human round 1 with the judge, never rounds 1 and 2."""
    records = [
        record("a.de"),
        record("a.de", round=2),
        record("a.de", source=SOURCE_JUDGE, annotator="gemini"),
    ]
    assert index_by_website(records, SOURCE_HUMAN, round_=1)["a.de"].round == 1
    assert index_by_website(records, SOURCE_JUDGE)["a.de"].annotator == "gemini"
    assert len(index_by_website(records)) == 1

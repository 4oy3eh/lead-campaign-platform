"""The evaluation sets shipped in git: synthetic, and in the harness's own format.

The real sets (Impressum texts of real sites, verbatim quotes) are kept out of
the repository. What ships instead must stay usable by the code that reads it,
and must stay fictitious: a ``sample`` run against a real crawl cache rewrites
``eval/golden/``, and these tests are what stops that output being committed.
"""

from __future__ import annotations

import json
from pathlib import Path
from urllib.parse import urlsplit

import pytest

from eval import labels
from eval.sampler import DEFAULT_MAX_TEXT_CHARS, SPLIT_CALIB, SPLIT_HOLDOUT
from eval.tasks import DOC_QUALITY_TASK as TASK

ROOT = Path(__file__).resolve().parent.parent
WORKLIST = labels.GOLDEN_DIR / f"worklist_{TASK.name}.jsonl"
MULTI = ROOT / "data" / "wz2025" / "eval" / "multi_activity.jsonl"
CATALOG = ROOT / "data" / "wz2025" / "catalog.json"
SHEET_CHUNK = 5
TRUNCATION_MARK = "\n[... truncated for labelling ...]"
WORKLIST_KEYS = {"website", "stratum", "weight", "split", "language", "text"}
MULTI_KEYS = {"website", "source", "activities", "how", "note"}
ACTIVITY_KEYS = {"activity", "code", "evidence", "main"}


def read_jsonl(path: Path) -> list[dict]:
    """Read one JSON object per line.

    Args:
        path: The JSONL file.

    Returns:
        The rows, in file order.
    """
    with path.open(encoding="utf-8") as handle:
        return [json.loads(line) for line in handle if line.strip()]


def host_of(website: str) -> str:
    """Return the host of a website value, with or without a scheme.

    Args:
        website: ``https://www.x.example/`` or ``www.x.example``.

    Returns:
        The lower-cased host name.
    """
    if "://" not in website:
        website = f"//{website}"
    return (urlsplit(website).hostname or "").lower()


@pytest.fixture(scope="module")
def worklist() -> list[dict]:
    """The shipped doc_quality worklist."""
    return read_jsonl(WORKLIST)


@pytest.fixture(scope="module")
def multi() -> list[dict]:
    """The shipped multi-activity set."""
    return read_jsonl(MULTI)


def test_every_shipped_site_is_on_the_reserved_example_domain(worklist, multi):
    """A real domain in either set means real data was written over the stand-ins."""
    hosts = [host_of(row["website"]) for row in worklist + multi]
    assert hosts
    assert [host for host in hosts if not host.endswith(".example")] == []


def test_worklist_rows_have_the_sampler_shape(worklist):
    """Rows match ``SampleItem.to_row``, so every CLI stage can read them."""
    assert all(set(row) == WORKLIST_KEYS for row in worklist)
    assert {row["split"] for row in worklist} == {SPLIT_CALIB, SPLIT_HOLDOUT}
    assert all(row["weight"] >= 1.0 for row in worklist)
    assert all(
        len(row["text"]) <= DEFAULT_MAX_TEXT_CHARS + len(TRUNCATION_MARK)
        for row in worklist
    )
    statuses = {row["stratum"].split("|")[0] for row in worklist}
    assert statuses == {"ok", "empty", "junk"}


def test_sheets_are_the_rendered_worklist(worklist):
    """The sheets are generated from the worklist, never edited on their own."""
    sheets = sorted(labels.GOLDEN_DIR.glob(f"sheet_{TASK.name}_[0-9][0-9].txt"))
    chunks = [
        worklist[start : start + SHEET_CHUNK]
        for start in range(0, len(worklist), SHEET_CHUNK)
    ]
    assert len(sheets) == len(chunks)
    for path, rows in zip(sheets, chunks, strict=True):
        text = path.read_text(encoding="utf-8")
        assert text.replace("\r\n", "\n") == labels.render_sheet(rows, TASK)
        records, problems = labels.parse_sheet(text, TASK)
        assert (records, problems) == ([], [])


def test_multi_activity_rows_follow_the_documented_schema(multi):
    """Main activity first and only once; an empty list only for a non-business."""
    for row in multi:
        assert set(row) == MULTI_KEYS
        assert row["how"] in {"agreed", "adjudicated"}
        assert row["source"] in {"overture", "osm", "verbaende"}
        activities = row["activities"]
        assert all(set(activity) == ACTIVITY_KEYS for activity in activities)
        assert len(activities) <= 5
        if activities:
            assert [a["main"] for a in activities] == [True] + [False] * (
                len(activities) - 1
            )
    assert any(not row["activities"] for row in multi)
    assert any(len(row["activities"]) >= 3 for row in multi)


def test_multi_activity_codes_are_wz2025_subclasses(multi):
    """Every code exists as an Unterklasse of the shipped catalog."""
    with CATALOG.open(encoding="utf-8") as handle:
        nodes = json.load(handle)["nodes"]
    subclasses = {node["code"] for node in nodes if node["level"] == 5}
    codes = {a["code"] for row in multi for a in row["activities"]}
    assert codes
    assert codes - subclasses == set()

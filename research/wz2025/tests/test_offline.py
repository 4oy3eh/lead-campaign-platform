"""The shipped research data is complete, text-free and scores offline.

No database, no API key, no network: these run in CI on the files committed
under research/wz2025/. They pin the headline numbers of the README, so a
change to the labels, the results or the scoring that moves them fails here.
"""

import json
import os
import re
import subprocess
import sys
from pathlib import Path

import compare
import lab
from shared.wz_taxonomy import is_leaf

LAB = Path(__file__).resolve().parents[1]
REPO = LAB.parents[1]

#: Fields that held scraped site text before the import; none may come back.
TEXT_FIELDS = {"text", "evidence", "note", "reasoning", "fable_note"}
EMAIL = re.compile(r"[\w.+-]+@[\w-]+\.[a-z]{2,}", re.IGNORECASE)


def _offline_env() -> dict[str, str]:
    """An environment in which any network call fails fast.

    Returns:
        A copy of the environment with every proxy pointed at a closed port.
    """
    env = dict(os.environ, PYTHONIOENCODING="utf-8", PYTHONDONTWRITEBYTECODE="1")
    for name in ("HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY",
                 "http_proxy", "https_proxy", "all_proxy"):
        env[name] = "http://127.0.0.1:9"
    env.pop("NO_PROXY", None)
    env.pop("no_proxy", None)
    return env


def _board(*args: str) -> str:
    """Run harness/board.py from the repository root and return its output.

    Args:
        *args: Command-line arguments for board.py.

    Returns:
        Standard output of a successful run.
    """
    result = subprocess.run(
        [sys.executable, str(LAB / "harness" / "board.py"), *args],
        cwd=REPO, env=_offline_env(), capture_output=True, text=True,
        encoding="utf-8", timeout=300, check=False)
    assert result.returncode == 0, result.stderr
    return result.stdout


def _row(output: str, variant: str) -> str:
    """The board line of one variant.

    Args:
        output: board.py's output.
        variant: The variant name.

    Returns:
        The line that starts with the variant name.
    """
    lines = [line for line in output.splitlines() if line.split()[:1] == [variant]]
    assert len(lines) == 1, f"{variant} not on the board"
    return lines[0]


def test_the_golden_label_file_loads_with_every_field():
    """397 scored sites, valid codes, the lab's split, a language each."""
    items = lab.load_items("golden", "all")
    assert len(items) == 397
    assert all(is_leaf(item.gold[0]) for item in items)
    assert all(item.language for item in items)
    assert all(item.text == "" for item in items)  # the texts are not shipped
    dev, test = lab.load_items("golden", "dev"), lab.load_items("golden", "test")
    assert (len(dev), len(test)) == (203, 194)
    splits = json.loads((lab.DATA / "splits.json").read_text("utf-8"))["golden"]
    assert {i.key: "dev" for i in dev} | {i.key: "test" for i in test} == splits
    assert all(lab.split_of(i.key) == "dev" for i in dev)


def test_the_multi_labels_load_without_site_texts():
    """240 sites, 231 of them with at least one labelled activity."""
    items = lab.load_items("multi", "all")
    assert len(items) == 240
    assert sum(bool(i.gold) for i in items) == 231
    assert all(is_leaf(code) for i in items for code in i.gold)


def test_the_leaderboard_runs_offline_on_the_shipped_results():
    """board.py reproduces the README's test-split numbers with no network."""
    output = _board("--split", "test", "--ref", "ref31_v4")
    assert "70.1%" in _row(output, "ref31_v4")
    assert "74.2%" in _row(output, "ret31_snip10")
    assert "68.0%" in _row(output, "lr1_Q_k1m")
    levels = _board("--split", "test", "--levels", "--only", "ret31_snip10")
    assert _row(levels, "ret31_snip10").split()[1:7] == [
        "194", "88.1%", "87.1%", "82.5%", "78.4%", "74.2%"]


def test_a_judge_arm_scores_against_the_golden_offline():
    """compare.py's numbers for gemini-3.1-flash-lite: 290 of 397 at L5."""
    cases, meta = compare.load_cases(
        compare.LAB / "runs" / "wz_pilot_400_31lite.jsonl",
        golden_path=compare.GOLDEN_PATH)
    assert meta["judge_model"] == "gemini-3.1-flash-lite"
    assert meta["golden_rows"] == 400 and meta["golden_not_in_run"] == 0
    assert round(compare.level_accuracy(cases, 5) * 397) == 290
    assert round(compare.level_accuracy(cases, 2) * 397) == 342


def _rows(path: Path) -> list[dict]:
    """Every JSON object of a .json or .jsonl file, nested rows included.

    Args:
        path: The file.

    Returns:
        The top-level objects (a JSON list is flattened).
    """
    text = path.read_text("utf-8")
    if path.suffix == ".jsonl":
        return [json.loads(line) for line in text.splitlines() if line.strip()]
    data = json.loads(text)
    return data if isinstance(data, list) else [data]


def _keys(node: object) -> set[str]:
    """All dict keys anywhere inside a JSON value.

    Args:
        node: A parsed JSON value.

    Returns:
        The set of keys.
    """
    if isinstance(node, dict):
        return set(node) | {k for value in node.values() for k in _keys(value)}
    if isinstance(node, list):
        return {k for value in node for k in _keys(value)}
    return set()


def test_the_shipped_labels_and_runs_carry_no_site_text():
    """No quote, note or page text, and no e-mail address, in the data files."""
    files = [*sorted((LAB / "golden").glob("*.jsonl")),
             *sorted((LAB / "runs").glob("*.jsonl")),
             *sorted((LAB / "data" / "multi").glob("*.jsonl")),
             LAB / "data" / "multi_sites.json"]
    assert len(files) > 20
    for path in files:
        found = set().union(*(_keys(row) for row in _rows(path))) & TEXT_FIELDS
        assert not found, f"{path.name} carries {sorted(found)}"
        assert not EMAIL.search(path.read_text("utf-8")), path.name

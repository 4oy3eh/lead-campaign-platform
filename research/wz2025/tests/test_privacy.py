"""No personal data or pasted page text in the tracked research files.

The research read scraped websites, Impressum pages included. Only codes,
site URLs, counts and the researchers' own prose are published. These checks
run over every tracked text file under research/wz2025/, so a quote, a phone
number or a page pasted back into a label, a run, a log or a report fails the
gate.
"""

import json
import re
import subprocess
from pathlib import Path

LAB = Path(__file__).resolve().parents[1]
REPO = LAB.parents[1]

#: File types that are text and could carry pasted content.
TEXT_SUFFIXES = (".jsonl", ".json", ".txt", ".md", ".tsv", ".py", ".sh")

#: German phone numbers: international form, or an area code (0 then a
#: non-zero digit) followed by a separator and the subscriber number. The
#: lookarounds keep WZ codes (10.13.9), dates and "embedding-001/1536" out.
PHONES = (
    re.compile(r"\+49[\d /()-]{6,}"),
    re.compile(r"(?<![\w.-])0[1-9]\d{1,3}[ /-]\d{4,}(?![\d.])"),
)
EMAIL = re.compile(r"[\w.+-]+@[\w-]+\.[a-z]{2,}", re.IGNORECASE)
#: Words that mark an Impressum or a named person in charge.
PERSON_WORDS = re.compile(r"impressum|geschäftsführer|inhaber", re.IGNORECASE)

#: Files that may use those words as concepts, never as data. Each with why.
PERSON_WORDS_ALLOWED = {
    "README.md": "explains that Impressum pages were read and not published",
    "METHODOLOGY.md": "describes the crawled document's sections",
    "KNOWLEDGE.md": "describes the crawled document's sections",
    "embeddings/README.md": "names what the cleaning step drops",
    "embeddings/REPORT.md": "names what the cleaning step drops",
    "embeddings/clean_docs.py": "the cleaning code drops the Impressum section",
    "tests/README.md": "documents which words this test forbids",
}

#: This file holds planted examples of everything it forbids; it is skipped.
SELF = Path(__file__).resolve()

#: The longest string a label, run or result row may hold. The longest today
#: is a WZ title (158 characters); a pasted page or quote is far longer.
MAX_JSONL_STRING = 300


def _tracked_text_files() -> list[Path]:
    """Every tracked text file under research/wz2025.

    Returns:
        Absolute paths, sorted.
    """
    listing = subprocess.run(
        ["git", "ls-files", "-z", "--", str(LAB)], cwd=REPO,
        capture_output=True, check=True)
    names = [n for n in listing.stdout.decode("utf-8").split("\0") if n]
    files = sorted(REPO / n for n in names if n.endswith(TEXT_SUFFIXES))
    files = [f for f in files if f.resolve() != SELF]
    assert len(files) > 500, "git ls-files found too few research files"
    return files


def _strings(node: object) -> list[str]:
    """All string values anywhere inside a JSON value.

    Args:
        node: A parsed JSON value.

    Returns:
        The strings, keys excluded.
    """
    if isinstance(node, dict):
        return [s for value in node.values() for s in _strings(value)]
    if isinstance(node, list):
        return [s for value in node for s in _strings(value)]
    return [node] if isinstance(node, str) else []


def _problems(path: Path, text: str) -> list[str]:
    """Everything that looks like personal data or page text in one file.

    Args:
        path: The file (absolute).
        text: Its content.

    Returns:
        One message per finding; empty when the file is clean.
    """
    rel = path.relative_to(LAB).as_posix()
    found = [f"{rel}: phone-like {m.group(0)!r}"
             for rx in PHONES for m in rx.finditer(text)]
    found += [f"{rel}: e-mail address" for _ in EMAIL.finditer(text)]
    if rel not in PERSON_WORDS_ALLOWED or path.suffix == ".jsonl":
        found += [f"{rel}: the word {m.group(0)!r}" for m in PERSON_WORDS.finditer(text)]
    if path.suffix == ".jsonl":
        for number, line in enumerate(text.splitlines(), 1):
            if line.strip():
                found += [f"{rel} line {number}: a {len(s)}-character string"
                          for s in _strings(json.loads(line))
                          if len(s) > MAX_JSONL_STRING]
    return found


def test_no_tracked_research_file_carries_personal_data_or_page_text():
    """Phone numbers, e-mail addresses, Impressum words and long strings."""
    problems = [problem for path in _tracked_text_files()
                for problem in _problems(path, path.read_text("utf-8"))]
    assert not problems, "\n".join(problems[:20])


def test_the_checks_catch_what_they_are_for():
    """Each check fires on a planted example, so a clean run means something."""
    row = LAB / "runs" / "planted.jsonl"
    assert _problems(row, '{"key": "a", "x": "Tel. 0421 123456"}\n')
    assert _problems(row, '{"key": "a", "x": "+49 (0)421 1234-56"}\n')
    assert _problems(row, '{"key": "a", "x": "info@example.de"}\n')
    assert _problems(row, '{"key": "a", "x": "Inhaber: M. Muster"}\n')
    assert _problems(row, json.dumps({"key": "a", "x": "Lorem " * 60}) + "\n")
    assert _problems(LAB / "README.md", "call 030/1234567")
    assert not _problems(row, '{"key": "a", "codes": ["10.13.9"], "at": "2026-10-12"}\n')
    assert not _problems(LAB / "README.md", "an Impressum page")

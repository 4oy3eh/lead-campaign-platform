#!/usr/bin/env python3
"""Where labels live: one JSONL line per judgement, in git, never in the DB.

A label is a fact about a document that a person (or a judge) asserted at a
point in time. Keeping them as files makes them reviewable in a diff, revertable,
and comparable across runs — none of which a table gives — and keeps the harness
read-only against production.

Two shapes matter here:

* :class:`LabelRecord` — the stored judgement, one per (website, source, round).
* the **sheet** — the plain-text form a human actually fills in, rendered from a
  worklist and parsed back into records. Deliberately not a spreadsheet: the
  annotator has to read several hundred documents, and the fastest thing to read
  a document in is a text editor.

Blindness is enforced upstream, in the sampler: nothing here ever carries the
machine's own status or signal score, so an annotator cannot be anchored by it.
"""
from __future__ import annotations

import json
import logging
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import asdict, dataclass, field, fields
from datetime import datetime, timezone
from pathlib import Path

from eval.tasks import NOT_APPLICABLE, Task

logger = logging.getLogger(__name__)

GOLDEN_DIR = Path(__file__).resolve().parent / "golden"
REPORTS_DIR = Path(__file__).resolve().parent / "reports"

SOURCE_HUMAN = "human"
SOURCE_JUDGE = "judge"

_SHEET_HEADER = "### "
_SHEET_TEXT_MARK = "--- document ---"
_SHEET_LABEL_MARK = "--- labels ---"


@dataclass
class LabelRecord:
    """One judgement about one document.

    Attributes:
        website: The ``site_crawl_cache`` key the judgement is about.
        task: Task name, e.g. ``doc_quality``.
        task_version: :attr:`~eval.tasks.Task.version` at labelling time, so a
            metrics run can refuse to mix incompatible label vintages.
        labels: Answers keyed by field name.
        source: ``human`` or ``judge``.
        annotator: Who said it — a person's initials, or the judge's model id.
        labeled_at: ISO-8601 UTC timestamp.
        round: 1 for the first pass; 2 for a blind re-label of the same
            document by the same person, which is what intra-annotator
            consistency is measured on.
        stratum: Sampling stratum, carried from the worklist so metrics can
            reweight to corpus priors without re-reading the corpus.
        weight: Corpus weight of this document (see :mod:`eval.sampler`).
        split: ``calib`` or ``holdout``.
        meta: Free-form provenance — prompt version, model, token counts.
    """

    website: str
    task: str
    task_version: str
    labels: dict[str, str]
    source: str = SOURCE_HUMAN
    annotator: str = ""
    labeled_at: str = ""
    round: int = 1
    stratum: str = ""
    weight: float = 1.0
    split: str = ""
    meta: dict = field(default_factory=dict)

    @property
    def key(self) -> tuple[str, str, str, int]:
        """Identity of this judgement: website, source, annotator and round."""
        return (self.website, self.source, self.annotator, self.round)

    def to_json(self) -> str:
        """Return the record as one compact JSON line."""
        return json.dumps(asdict(self), ensure_ascii=False, sort_keys=True)


def now_stamp() -> str:
    """Return the current UTC time as an ISO-8601 string (second precision)."""
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat()


def golden_path(task: Task) -> Path:
    """Return the canonical golden file for *task*.

    Args:
        task: The labelling task.

    Returns:
        ``eval/golden/<task>.jsonl``.
    """
    return GOLDEN_DIR / f"{task.name}.jsonl"


def from_dict(raw: Mapping[str, object]) -> LabelRecord | None:
    """Rebuild a record from a parsed JSONL line.

    Unknown keys are dropped and missing ones default, so a file written by an
    older version of the harness still loads.

    Args:
        raw: Parsed JSON object.

    Returns:
        The record, or None when it is unusable.
    """
    if not isinstance(raw, dict) or not raw.get("website"):
        logger.warning("Skipping a label record with no website")
        return None
    known = {f.name for f in fields(LabelRecord)}
    kwargs = {key: value for key, value in raw.items() if key in known}
    labels = kwargs.get("labels")
    if not isinstance(labels, dict):
        logger.warning(f"Skipping {raw.get('website')!r}: labels are not an object")
        return None
    kwargs["labels"] = {str(k): str(v) for k, v in labels.items()}
    try:
        return LabelRecord(**kwargs)  # type: ignore[arg-type]
    except TypeError as exc:
        logger.warning(f"Skipping a label record of the wrong shape: {exc}")
        return None


def read_labels(path: Path) -> list[LabelRecord]:
    """Read every record in a JSONL label file.

    A damaged line is reported and skipped rather than raising: hand-edited
    golden files are the normal case here, and one bad line must not cost the
    other three hundred.

    Args:
        path: File to read; a missing file reads as empty.

    Returns:
        The records, in file order.
    """
    if not path.exists():
        return []
    records: list[LabelRecord] = []
    for number, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
        stripped = line.strip()
        if not stripped or stripped.startswith("#"):
            continue
        try:
            raw = json.loads(stripped)
        except ValueError as exc:
            logger.warning(f"{path.name}:{number}: not JSON ({exc})")
            continue
        record = from_dict(raw)
        if record is not None:
            records.append(record)
    return records


def write_labels(path: Path, records: Iterable[LabelRecord]) -> int:
    """Write records to *path*, replacing whatever was there.

    Args:
        path: Destination file; parent directories are created.
        records: Records to write.

    Returns:
        Number of records written.
    """
    path.parent.mkdir(parents=True, exist_ok=True)
    lines = [record.to_json() for record in records]
    path.write_text("\n".join(lines) + ("\n" if lines else ""), encoding="utf-8")
    return len(lines)


def merge_labels(
    existing: Sequence[LabelRecord],
    incoming: Sequence[LabelRecord],
) -> list[LabelRecord]:
    """Combine two sets of records, letting *incoming* win on a collision.

    Collision means the same website judged by the same source, annotator and
    round — a re-read of a document the annotator had already labelled. Anything
    that differs in any of those four is a separate judgement and is kept, which
    is what makes double-labelling and re-labelling measurable.

    Args:
        existing: Records already on disk.
        incoming: Newly produced records.

    Returns:
        Merged records: existing order first, then genuinely new ones.
    """
    replacements = {record.key: record for record in incoming}
    merged = [replacements.pop(record.key, record) for record in existing]
    merged.extend(record for record in incoming if record.key in replacements)
    return merged


def index_by_website(
    records: Iterable[LabelRecord],
    source: str = "",
    round_: int = 0,
) -> dict[str, LabelRecord]:
    """Return one record per website, filtered by source and round.

    Args:
        records: Records to index.
        source: Keep only this source when given.
        round_: Keep only this round when non-zero.

    Returns:
        Website to record. On a duplicate the last one wins, matching the
        merge rule that a later judgement supersedes an earlier one.
    """
    picked: dict[str, LabelRecord] = {}
    for record in records:
        if source and record.source != source:
            continue
        if round_ and record.round != round_:
            continue
        picked[record.website] = record
    return picked


def render_sheet(rows: Sequence[Mapping[str, object]], task: Task) -> str:
    """Render a worklist as the plain-text form an annotator fills in.

    Args:
        rows: Worklist entries with ``website``, ``text`` and ``language``.
        task: Supplies the questions and their allowed answers.

    Returns:
        The sheet. Answers are left blank except the conditional field, which
        is pre-filled with :data:`~eval.tasks.NOT_APPLICABLE` so the common
        case (not junk) needs no typing.
    """
    parts = [_sheet_instructions(task)]
    for position, row in enumerate(rows, 1):
        website = str(row.get("website", ""))
        language = str(row.get("language", "") or "?")
        parts.append(
            f"{_SHEET_HEADER}{position:04d} {website}  [language: {language}]\n"
            f"{_SHEET_TEXT_MARK}\n{str(row.get('text', '')).strip()}\n"
            f"{_SHEET_LABEL_MARK}\n{_blank_answers(task)}"
        )
    return "\n\n".join(parts) + "\n"


def _sheet_instructions(task: Task) -> str:
    """Return the sheet's header: what each question means.

    Args:
        task: The labelling task.

    Returns:
        A comment block, ignored by :func:`parse_sheet`.
    """
    lines = [
        f"# Labelling sheet — task {task.name} v{task.version}",
        "# Fill in the value after each colon. Leave a block unanswered to skip",
        "# that document. Do not reorder or delete the ### header lines.",
        "#",
    ]
    for spec in task.fields:
        allowed = "free text" if spec.is_free_text else " | ".join(spec.values)
        lines.append(f"# {spec.name} ({allowed})")
        lines.extend(f"#     {chunk}" for chunk in _wrap(spec.description, 72))
    return "\n".join(lines)


def _wrap(text: str, width: int) -> list[str]:
    """Break *text* into lines of at most *width* characters.

    Args:
        text: Text to wrap.
        width: Maximum line length.

    Returns:
        The wrapped lines; empty text yields no lines.
    """
    lines: list[str] = []
    current = ""
    for word in text.split():
        candidate = f"{current} {word}".strip()
        if len(candidate) > width and current:
            lines.append(current)
            current = word
        else:
            current = candidate
    if current:
        lines.append(current)
    return lines


def _blank_answers(task: Task) -> str:
    """Return the empty answer block for one document.

    Args:
        task: The labelling task.

    Returns:
        One ``field:`` line per question.
    """
    lines = []
    for spec in task.fields:
        prefilled = NOT_APPLICABLE if spec.required_when else ""
        lines.append(f"{spec.name}: {prefilled}")
    return "\n".join(lines)


def parse_sheet(text: str, task: Task) -> tuple[list[dict[str, str]], list[str]]:
    """Read a filled-in sheet back into label dicts.

    Args:
        text: Contents of the sheet.
        task: Supplies the field names and their validation.

    Returns:
        Pair of (entries, problems). Each entry is
        ``{"website": ..., **labels}``. Blocks left entirely unanswered are
        skipped silently — that is how an annotator stops halfway. Blocks
        answered partly or illegally are reported in *problems* and skipped, so
        a typo never enters the golden file as a label.
    """
    entries: list[dict[str, str]] = []
    problems: list[str] = []
    always_asked = [
        spec.name
        for spec in task.fields
        if spec.required_when is None and not spec.is_free_text
    ]
    for block in _sheet_blocks(text):
        website, answers = block
        # An untouched block still carries the pre-filled conditional field, so
        # "did the annotator answer anything" has to ignore that one.
        if not any(answers.get(name, "").strip() for name in always_asked):
            continue
        normalized = task.normalize(answers)
        found = task.validate(normalized)
        if found:
            problems.append(f"{website}: {'; '.join(found)}")
            continue
        entries.append({"website": website, **normalized})
    return entries, problems


def _sheet_blocks(text: str) -> list[tuple[str, dict[str, str]]]:
    """Split a sheet into (website, raw answers) pairs.

    Args:
        text: Contents of the sheet.

    Returns:
        One pair per ``###`` block, in sheet order.
    """
    blocks: list[tuple[str, dict[str, str]]] = []
    website = ""
    answers: dict[str, str] = {}
    in_labels = False
    for line in text.splitlines():
        if line.startswith(_SHEET_HEADER):
            if website:
                blocks.append((website, answers))
            website, answers, in_labels = _parse_sheet_header(line), {}, False
            continue
        if line.strip() == _SHEET_LABEL_MARK:
            in_labels = True
            continue
        if line.strip() == _SHEET_TEXT_MARK:
            in_labels = False
            continue
        if in_labels and ":" in line and not line.startswith("#"):
            key, _, value = line.partition(":")
            answers[key.strip()] = value.strip()
    if website:
        blocks.append((website, answers))
    return blocks


def _parse_sheet_header(line: str) -> str:
    """Extract the website from a ``### 0001 example.de [language: de]`` line.

    Args:
        line: The header line.

    Returns:
        The website, or "" when the line carries none.
    """
    body = line[len(_SHEET_HEADER):].strip()
    parts = body.split(None, 1)
    if len(parts) < 2:
        return ""
    website, _, _ = parts[1].partition("  [")
    return website.strip()

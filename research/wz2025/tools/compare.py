#!/usr/bin/env python3
"""Score the pipeline against independently produced reference labels.

Several labelling sessions each read the same documents from a clean context,
having seen no candidate list, no score and no verdict. Their codes are the
reference. This module joins them to ``wz_pilot.jsonl`` and reports what the
57 self-authored probes never could.

**The agreement between the annotators is reported first, and it is the number
that bounds every other one.** If four independent readers of the same document
choose the same code only 60 % of the time, no classifier can be *measured*
above 60 % — the disagreement is in the task, not in the system. Reporting
accuracy without that ceiling would describe the annotators' noise as the
classifier's error.

**Every returned code is validated against the live catalog.** A session asked
for a WZ code answers from training data, and training data is full of WZ 2008 —
same code shape, different meaning. The off-catalog share is reported per
session as a quality measure of the labelling itself, and those codes are
excluded rather than silently counted as disagreement.

**Against an adjudicated golden** (``--golden``) the reference is one checked
file built by :mod:`golden` (``tools/golden.py``), and nothing in the pack
directory votes beside it. Counting votes is how the golden was *made*; once
the disputes are settled, recounting them — with the third reader and the
operator as two more voters — would undo the settlement. The golden is a
distinct type, :class:`GoldenLabel`, so the label glob never mistakes it for an
annotator and the one-reader guard never mistakes it for one reader.

Offline: it reads only the shipped judge-arm runs (``runs/``) and the golden
(``golden/golden.jsonl``); no database, no API.

Usage:
    python research/wz2025/tools/compare.py               # pilot run vs golden
    python research/wz2025/tools/compare.py \\
        --report research/wz2025/runs/wz_pilot_400_31lite.jsonl
    python research/wz2025/tools/compare.py --votes --labels DIR   # vote mode
"""
from __future__ import annotations

import argparse
import collections
import itertools
import json
import logging
import statistics
import sys
from dataclasses import dataclass, field
from functools import lru_cache
from pathlib import Path

# The app root (research/wz2025/tools -> three levels up): shared/, eval/.
sys.path.insert(0, str(Path(__file__).resolve().parents[3]))

from shared.wz_taxonomy import LEVEL_NAMES, get_node, is_leaf, normalize_code
from shared.wz_taxonomy import path as code_path

logger = logging.getLogger(__name__)

#: research/wz2025: the runs and the golden live below it.
LAB = Path(__file__).resolve().parents[1]
#: The pilot run every judge arm replayed (2.5-flash-lite, the pilot prompt).
REPORT_PATH = LAB / "runs" / "wz_pilot_400.jsonl"
#: The adjudicated golden (built by tools/golden.py); the default reference.
GOLDEN_PATH = LAB / "golden" / "golden.jsonl"
#: A directory of annotator files, for ``--votes`` only.
LABELS_DIR = LAB / "golden"
LABEL_GLOB = "*.jsonl"

#: Files in the pack directory that are inputs, not annotations.
_NOT_LABELS = {"manifest.jsonl"}

#: The field that marks a row as a golden row rather than one reader's answer.
#: Every row :mod:`golden` (``tools/golden.py``) writes carries it, so a
#: golden file is recognised by its content, whatever it is called.
GOLDEN_FIELD = "decided_by"

#: The rules a scored golden row can have been decided by. An excluded row may
#: also carry ``""``: an unresolved dispute was decided by nobody.
GOLDEN_RULES = ("agreed", "majority3", "operator")

#: The five WZ levels a primary code is scored at, Abschnitt to Unterklasse.
LEVELS = (1, 2, 3, 4, 5)

#: The Abschnitt the error analysis singles out, where report 6 found 39 % of
#: all errors. T holds the 94.x associations, but also 95 (repair) and 96
#: (personal services): an association-only figure needs Abteilung 94.
SECTION_OF_INTEREST = "T"


@dataclass
class Annotation:
    """One session's answer for one document.

    Attributes:
        annotator: File stem the answer came from.
        doc: 1-based document number.
        website: Document id.
        primary: Canonical WZ 2025 code, or ``""`` for a refusal.
        confidence: The session's own ordinal.
        secondary: Additional codes it accepted.
        raw_primary: What it actually wrote, before validation.
        off_catalog: The written code is not a live WZ 2025 Unterklasse.
    """

    annotator: str
    doc: int
    website: str
    primary: str
    confidence: str
    secondary: tuple[str, ...]
    raw_primary: str
    off_catalog: bool


@dataclass
class GoldenLabel:
    """The adjudicated reference for one document, as the golden file holds it.

    Built by :mod:`golden` (``tools/golden.py``), never by hand. A separate
    type from :class:`Annotation` on purpose: an annotation is one reader's
    vote and gets counted; a golden row is the outcome of the count and of the
    adjudication after it, and is final.

    Attributes:
        doc: 1-based document number in the pack.
        website: Document id.
        primary: The reference Haupttätigkeit, ``""`` when excluded.
        majority: The strict reference set — codes the deciding majority named.
        union: The permissive reference set — every code a standing voter
            named.
        decided_by: ``agreed``, ``majority3`` or ``operator``.
        excluded: The document is not scored.
        reason: Why it is excluded, ``""`` when it is scored.
        votes: Each reader's own primary, ``""`` for a refusal — the evidence
            the decision was made from.
    """

    doc: int
    website: str
    primary: str
    majority: tuple[str, ...]
    union: tuple[str, ...]
    decided_by: str
    excluded: bool = False
    reason: str = ""
    votes: dict[str, str] = field(default_factory=dict)


@dataclass
class Case:
    """One document, its reference labels and what the pipeline said.

    Attributes:
        doc: 1-based document number.
        website: Document id.
        truncated: The embedder cut this document.
        candidates: Codes the retriever offered, best first.
        predicted: The judge's primary code, ``""`` for KEINER.
        predicted_secondary: Further codes the judge assigned.
        confidence: The pipeline's combined confidence.
        rank: Retriever rank of the predicted code.
        annotations: Reference answers for this document.
        error: The pipeline's error for this document, ``""`` when the judge
            answered. A transport failure is not a KEINER and is not a judge
            decision either.
        golden: The adjudicated reference, when scoring against a golden. It
            replaces the vote: :meth:`consensus`, :meth:`reference_set`,
            :meth:`union_set` and :meth:`agreed_codes` return the golden's
            values, so every metric below scores against it unchanged.
    """

    doc: int
    website: str
    truncated: bool
    candidates: tuple[str, ...]
    predicted: str
    confidence: float
    rank: int | None
    predicted_secondary: tuple[str, ...] = ()
    annotations: list[Annotation] = field(default_factory=list)
    error: str = ""
    golden: GoldenLabel | None = None

    def reference_codes(self) -> list[str]:
        """Primary codes the annotators assigned, refusals excluded.

        Returns:
            One code per annotator that named one.
        """
        return [a.primary for a in self.annotations if a.primary]

    def consensus(self) -> str:
        """The reference code, when the annotators have a majority.

        Against a golden, the golden's primary: the vote was already taken and
        adjudicated, and recounting the readers here would undo that.

        Returns:
            The most common primary code if strictly more than half the
            annotators who answered chose it, else ``""``. A plurality is not
            enough: scoring against a 2-of-5 "majority" would measure the
            classifier against one annotator's opinion. ``""`` for an excluded
            golden document.
        """
        if self.golden is not None:
            return "" if self.golden.excluded else self.golden.primary
        codes = self.reference_codes()
        if not codes:
            return ""
        code, count = collections.Counter(codes).most_common(1)[0]
        return code if count * 2 > len(codes) else ""

    def predicted_set(self) -> set[str]:
        """Every code the pipeline assigned, primary and secondary.

        Returns:
            The predicted set, empty when the judge refused.
        """
        codes = set(self.predicted_secondary)
        if self.predicted:
            codes.add(self.predicted)
        return codes

    def annotator_sets(self) -> dict[str, set[str]]:
        """Each session's full answer as a set, refusals excluded.

        Returns:
            Annotator name to the codes it assigned, primary and secondary.
        """
        sets: dict[str, set[str]] = {}
        for annotation in self.annotations:
            if not annotation.primary:
                continue
            sets[annotation.annotator] = {annotation.primary,
                                          *annotation.secondary}
        return sets

    def reference_set(self) -> set[str]:
        """Codes strictly more than half the answering sessions assigned.

        The set-valued analogue of :meth:`consensus`, and strict for the same
        reason: a code one reader of four thought of is that reader's opinion,
        and scoring against it would charge the classifier for not sharing it.
        :meth:`union_set` is the permissive counterpart — the gap between the
        two is the annotators' disagreement about secondary activities.

        Returns:
            The majority set, empty when nobody answered. Against a golden, the
            golden's majority set, empty when the document is excluded.
        """
        if self.golden is not None:
            return set() if self.golden.excluded else set(self.golden.majority)
        return majority_codes(list(self.annotator_sets().values()))

    def union_set(self) -> set[str]:
        """Every code any answering session assigned.

        Returns:
            The union of the per-session sets. Against a golden, the golden's
            union set, empty when the document is excluded.
        """
        if self.golden is not None:
            return set() if self.golden.excluded else set(self.golden.union)
        return set().union(set(), *self.annotator_sets().values())

    def agreed_codes(self) -> set[str]:
        """Every code any annotator named, primary or secondary.

        Used for retrieval recall: the retriever has done its job if the
        candidate list contains a code a competent reader would accept.

        Returns:
            The union of all assigned codes. Against a golden, its union set —
            the codes a standing voter accepted.
        """
        if self.golden is not None:
            return self.union_set()
        codes: set[str] = set()
        for annotation in self.annotations:
            if annotation.primary:
                codes.add(annotation.primary)
            codes.update(annotation.secondary)
        return codes


def majority_codes(answers: list[set[str]]) -> set[str]:
    """Codes strictly more than half of the given answer sets contain.

    The one definition of a strict majority over code sets, shared by
    :meth:`Case.reference_set` and by the golden builder, so the reference a
    golden file stores and the one a vote computes can never drift apart.

    Args:
        answers: One code set per answering reader. Refusals are left out by
            the caller, so a reader who named nothing does not raise the bar.

    Returns:
        The majority set, empty when there are no answers.
    """
    if not answers:
        return set()
    counts = collections.Counter(code for codes in answers for code in codes)
    return {code for code, hits in counts.items() if hits * 2 > len(answers)}


def load_annotations(directory: Path = LABELS_DIR) -> dict[str, list[Annotation]]:
    """Read every annotation file in the pack directory.

    Args:
        directory: Where the returned label files live.

    Returns:
        ``annotator -> annotations``. Files that hold no recognisable
        annotation rows are skipped, so the pack's own manifest, a golden
        file and any stray JSONL do not become a phantom annotator.
    """
    sessions: dict[str, list[Annotation]] = {}
    for path in sorted(directory.glob(LABEL_GLOB)):
        if path.name in _NOT_LABELS:
            continue
        rows = _read_annotations(path)
        if rows:
            sessions[path.stem] = rows
        else:
            logger.info("skipping %s — no annotation rows", path.name)
    return sessions


def _read_annotations(path: Path) -> list[Annotation]:
    """Parse one annotation file.

    Args:
        path: The ``.jsonl`` file.

    Returns:
        Its annotations; empty when the file is not an annotation file. A
        file that mixes annotation rows with golden rows is read for its
        annotations, and the skipped golden rows are reported — one stray
        ``decided_by`` must not make a vote vanish unannounced.
    """
    rows: list[Annotation] = []
    golden_rows = 0
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            data = json.loads(line)
        except json.JSONDecodeError:
            logger.warning("%s: unparseable line skipped", path.name)
            continue
        if not isinstance(data, dict) or "primary" not in data:
            continue
        # A golden row carries "primary" too, but it is the settled outcome,
        # not one more vote — read as an annotator it would vote on itself.
        if GOLDEN_FIELD in data:
            golden_rows += 1
            continue
        rows.append(_to_annotation(path.stem, data))
    if golden_rows and rows:
        logger.warning("%s mixes %d annotation rows with %d rows carrying %r; "
                       "those were skipped as golden rows — a file is one "
                       "reader's labels or a golden, never both",
                       path.name, len(rows), golden_rows, GOLDEN_FIELD)
    return rows


def _to_annotation(annotator: str, data: dict) -> Annotation:
    """Validate one raw answer against the live catalog.

    Args:
        annotator: File stem.
        data: The parsed JSON object.

    Returns:
        The annotation, with off-catalog codes recorded but not kept.
    """
    raw = str(data.get("primary") or "")
    code = normalize_code(raw)
    return Annotation(
        annotator=annotator,
        doc=int(data.get("doc") or 0),
        website=str(data.get("id") or ""),
        primary=code if is_leaf(code) else "",
        confidence=str(data.get("confidence") or "").strip().casefold(),
        secondary=tuple(c for c in (normalize_code(str(s))
                                    for s in (data.get("secondary") or []))
                        if is_leaf(c)),
        raw_primary=raw,
        # A written-but-unrecognised code is the WZ 2008 fallback this check
        # exists for. A deliberate refusal (null) is not off-catalog.
        off_catalog=bool(raw) and raw.lower() != "null" and not is_leaf(code),
    )


def load_golden(path: Path) -> dict[str, GoldenLabel]:
    """Read a golden file built by :mod:`golden` (``tools/golden.py``).

    Every code is checked again on the way in. The builder validated them, but
    this reads whatever is on disk, and a reference that drifted from the
    catalog — or was edited by hand — must stop the score, not bend it.

    Args:
        path: The golden JSONL.

    Returns:
        ``website -> GoldenLabel``, excluded documents included.

    Raises:
        FileNotFoundError: The file does not exist.
        ValueError: A row is not a golden row (an annotator file passed by
            mistake), a code is not a canonical WZ 2025 Unterklasse, the rule
            is not one of :data:`GOLDEN_RULES`, a scored row's primary is
            missing from its own majority set or that set is not inside the
            union, a scored row carries an exclusion reason, an excluded row
            still carries codes, or an id repeats.
    """
    if not path.exists():
        raise FileNotFoundError(f"{path} missing — build it with "
                                "'python research/wz2025/tools/golden.py'")
    labels: dict[str, GoldenLabel] = {}
    problems: list[str] = []
    for number, line in enumerate(path.read_text(encoding="utf-8").splitlines(),
                                  1):
        if not line.strip():
            continue
        data = json.loads(line)
        where = f"{path.name} line {number}"
        if not isinstance(data, dict) or GOLDEN_FIELD not in data:
            problems.append(f"{where}: not a golden row (no {GOLDEN_FIELD!r}) "
                            "— an annotator file is not a golden")
            continue
        label = GoldenLabel(
            doc=int(data.get("doc") or 0),
            website=str(data.get("id") or ""),
            primary=str(data.get("primary") or ""),
            majority=tuple(data.get("majority") or ()),
            union=tuple(data.get("union") or ()),
            decided_by=str(data[GOLDEN_FIELD] or ""),
            excluded=bool(data.get("excluded")),
            reason=str(data.get("reason") or ""),
            votes={str(k): str(v or "")
                   for k, v in (data.get("votes") or {}).items()},
        )
        problems.extend(f"{where}: {problem}" for problem in _golden_problems(label))
        if label.website in labels:
            problems.append(f"{where}: id {label.website!r} appears twice")
        labels[label.website] = label
    if problems:
        raise ValueError(f"{path} is not a usable golden:\n  "
                         + "\n  ".join(problems[:30]))
    return labels


def _golden_problems(label: GoldenLabel) -> list[str]:
    """Everything wrong with one golden row.

    Args:
        label: The parsed row.

    Returns:
        Human-readable problems; empty when the row is sound.
    """
    problems = [f"{code!r} is not a canonical WZ 2025 Unterklasse"
                for code in sorted({label.primary, *label.majority, *label.union})
                if code and (normalize_code(code) != code or not is_leaf(code))]
    if label.decided_by not in GOLDEN_RULES and not (
            label.excluded and not label.decided_by):
        problems.append(f"unknown {GOLDEN_FIELD} {label.decided_by!r}")
    if label.excluded:
        if label.primary or label.majority or label.union or not label.reason:
            problems.append("an excluded row must carry a reason and no codes")
    elif label.reason or not label.primary:
        problems.append("a scored row needs a primary and no exclusion reason")
    elif not (label.primary in label.majority
              and set(label.majority) <= set(label.union)):
        problems.append(f"primary {label.primary} must sit inside the majority "
                        "set, and the majority set inside the union")
    return problems


def load_cases(report_path: Path = REPORT_PATH,
               directory: Path = LABELS_DIR,
               golden_path: Path | None = None) -> tuple[list[Case], dict]:
    """Join the pipeline run to the reference labels.

    Args:
        report_path: The pipeline's JSONL.
        directory: Where the annotation files live.
        golden_path: An adjudicated golden file. When given it is the whole
            reference: each case carries its :class:`GoldenLabel`, and no
            annotation file is read, so nothing else in a pack directory can
            vote beside the settled outcome.

    Returns:
        Pair of (cases, run metadata).

    Raises:
        FileNotFoundError: The pipeline has not been run yet.
    """
    if not report_path.exists():
        raise FileNotFoundError(
            f"{report_path} missing — the judge-arm runs live in "
            f"research/wz2025/runs/"
        )
    lines = report_path.read_text(encoding="utf-8").strip().split("\n")
    meta = json.loads(lines[0])["_meta"]

    sessions = load_annotations(directory) if golden_path is None else {}
    golden = load_golden(golden_path) if golden_path is not None else {}
    by_website: dict[str, list[Annotation]] = collections.defaultdict(list)
    for rows in sessions.values():
        for annotation in rows:
            by_website[annotation.website].append(annotation)

    cases = []
    for index, line in enumerate(lines[1:], 1):
        row = json.loads(line)
        verdict = row.get("verdict") or {}
        cases.append(Case(
            doc=index,
            website=row["id"],
            truncated=bool(row["truncated"]),
            candidates=tuple(c["code"] for c in row["candidates"]),
            predicted=verdict.get("primary", ""),
            confidence=float(verdict.get("confidence") or 0.0),
            rank=verdict.get("retriever_rank"),
            predicted_secondary=tuple(
                code for code in (normalize_code(str(entry))
                                  for entry in (verdict.get("secondary") or []))
                if is_leaf(code)
            ),
            annotations=by_website.get(row["id"], []),
            error=str(row.get("error") or ""),
            golden=golden.get(row["id"]),
        ))
    matched = sum(1 for case in cases if case.annotations or case.golden)
    meta["annotators"] = sorted(sessions)
    meta["joined"] = matched
    meta["join_rate"] = matched / len(cases) if cases else 0.0
    # A pilot run and a label pack built from different samples share no
    # websites, so every metric below would be computed over an empty set and
    # reported as a clean 0.0 rather than as a mistake. Say it out loud.
    if cases and matched < len(cases):
        logger.warning("only %d of %d documents carry labels — check that the "
                       "run and the pack used the same size, seed and corpus",
                       matched, len(cases))
    meta["off_catalog"] = {name: sum(1 for a in rows if a.off_catalog)
                           for name, rows in sessions.items()}
    meta["refusals"] = {name: sum(1 for a in rows if not a.primary
                                  and not a.off_catalog)
                        for name, rows in sessions.items()}
    if golden_path is not None:
        joined = [case.golden for case in cases if case.golden]
        # The other direction of the join: a golden document the run never
        # classified would otherwise just be absent from every count.
        in_run = {case.website for case in cases}
        missing = sorted(website for website in golden if website not in in_run)
        if missing:
            logger.warning("%d of %d golden documents are not in the run "
                           "(first: %s) — the run and the golden describe "
                           "different samples", len(missing), len(golden),
                           ", ".join(missing[:3]))
        meta["golden"] = golden_path.as_posix()
        meta["golden_rows"] = len(golden)
        meta["golden_not_in_run"] = len(missing)
        meta["decided_by"] = dict(sorted(collections.Counter(
            label.decided_by for label in joined if not label.excluded).items()))
        meta["excluded"] = dict(sorted(collections.Counter(
            label.reason for label in joined if label.excluded).items()))
    return cases, meta


def pairwise_agreement(cases: list[Case]) -> tuple[float, list[tuple]]:
    """Share of documents on which two annotators chose the same code.

    Averaged over every pair, counting only documents where both named a code.
    This is the measurement ceiling: a classifier cannot be shown to be more
    accurate than the reference is self-consistent.

    Args:
        cases: The joined cases.

    Returns:
        Pair of (mean agreement, per-pair ``(a, b, agreement, n)``).
    """
    names = sorted({a.annotator for case in cases for a in case.annotations})
    pairs = []
    for first, second in itertools.combinations(names, 2):
        both = [
            (x.primary, y.primary)
            for case in cases
            for x in case.annotations if x.annotator == first
            for y in case.annotations if y.annotator == second
            if x.primary and y.primary
        ]
        if both:
            agree = sum(1 for a, b in both if a == b) / len(both)
            pairs.append((first, second, agree, len(both)))
    mean = statistics.mean(p[2] for p in pairs) if pairs else 0.0
    return mean, pairs


def _rate(cases: list[Case], predicate) -> float:
    """Share of cases satisfying a predicate.

    Args:
        cases: Cases to measure over.
        predicate: Callable taking a case, returning bool.

    Returns:
        The share, 0.0 for an empty list.
    """
    return sum(1 for c in cases if predicate(c)) / len(cases) if cases else 0.0


def retrieval_recall(cases: list[Case], top_k: int | None = None,
                     primary_only: bool = False) -> float:
    """Share of documents whose candidate list held an accepted code.

    The number that validates the retriever. It asks nothing about ranking:
    the pipeline's design is that the judge decides within the list, so the
    list containing a defensible code is the retriever's whole job.

    Args:
        cases: Cases with at least one reference code.
        top_k: Cut the candidate list at this depth; None uses all of it.
        primary_only: Count a hit only when the list holds the reference
            primary itself, scored over documents that have one. The default
            accepts any code any reader named — secondaries, and on a disputed
            document the losing primary too — which answers "was there
            anything defensible to pick". The strict reading answers "could
            the judge have got the primary right", and it is the one the
            retrieval/judge split of the errors rests on.

    Returns:
        Recall in ``[0, 1]``.
    """
    if primary_only:
        scored = [c for c in cases if c.consensus()]
        return _rate(scored, lambda c: c.consensus() in (
            c.candidates[:top_k] if top_k else c.candidates))
    scored = [c for c in cases if c.agreed_codes()]
    return _rate(scored, lambda c: bool(
        set(c.candidates[:top_k] if top_k else c.candidates) & c.agreed_codes()))


def judge_accuracy(cases: list[Case]) -> float:
    """Share of consensus documents where the judge picked the same code.

    Args:
        cases: Cases to measure over.

    Returns:
        Accuracy in ``[0, 1]``, computed only where a consensus exists.
    """
    scored = [c for c in cases if c.consensus()]
    return _rate(scored, lambda c: c.predicted == c.consensus())


@lru_cache(maxsize=None)
def _ancestors(code: str) -> tuple[str, ...]:
    """Abschnitt-to-Unterklasse chain of a code, cached for the bootstrap.

    Args:
        code: WZ 2025 code, ``""`` for none.

    Returns:
        The five codes root first; empty for ``""`` or an unknown code.
    """
    return code_path(code) if code else ()


def same_at_level(predicted: str, reference: str, level: int) -> bool:
    """Whether two codes agree down to a WZ level.

    Args:
        predicted: The pipeline's code, ``""`` for KEINER.
        reference: The reference code.
        level: 1 (Abschnitt) to 5 (Unterklasse).

    Returns:
        True when both codes have that level and it is the same node. A
        refusal agrees with nothing, at any level.
    """
    first, second = _ancestors(predicted), _ancestors(reference)
    return (len(first) >= level and len(second) >= level
            and first[level - 1] == second[level - 1])


def level_accuracy(cases: list[Case], level: int = 5) -> float:
    """Share of reference documents whose primary is right down to a level.

    Level 5 is the Unterklasse and equals :func:`judge_accuracy`. The coarser
    levels say where the errors are: a judge wrong at L5 but right at L2 chose
    the right Abteilung and the wrong subdivision, which is a different
    problem from a judge that left the branch.

    Args:
        cases: The joined cases.
        level: 1 (Abschnitt) to 5 (Unterklasse).

    Returns:
        Accuracy in ``[0, 1]`` over documents with a reference primary.
    """
    scored = [c for c in cases if c.consensus()]
    return _rate(scored, lambda c: same_at_level(c.predicted, c.consensus(),
                                                 level))


def error_split(cases: list[Case]) -> dict[str, int]:
    """Where each wrong primary went wrong: the retriever or the judge.

    "In the list" means the reference primary itself was a candidate. A list
    holding only a reference secondary did not let the judge get the primary
    right, so it does not move an error from the retriever to the judge.

    Args:
        cases: The joined cases.

    Returns:
        Mapping with ``wrong`` and its four parts: ``no_verdict`` (the
        pipeline recorded an error, so the judge never decided), ``retrieval``
        (the reference primary was not among the candidates — the judge could
        not have been right), ``judge`` (it was, and the judge chose another
        code) and ``refused`` (it was, and the judge answered KEINER).
    """
    counts = dict.fromkeys(("wrong", "no_verdict", "retrieval", "judge",
                            "refused"), 0)
    for case in cases:
        target = case.consensus()
        if not target or case.predicted == target:
            continue
        counts["wrong"] += 1
        if case.error:
            counts["no_verdict"] += 1
        elif target not in case.candidates:
            counts["retrieval"] += 1
        elif case.predicted:
            counts["judge"] += 1
        else:
            counts["refused"] += 1
    return counts


def errors_by_section(cases: list[Case]) -> dict[str, tuple[int, int]]:
    """Wrong primaries grouped by the Abschnitt of the reference code.

    Args:
        cases: The joined cases.

    Returns:
        ``Abschnitt -> (errors, of which the prediction stayed inside the
        reference's Abteilung)``, most errors first. The second number tells a
        confusion between neighbours (94.12.0 against 94.11.0) from a judge
        that left the family.
    """
    errors: collections.Counter = collections.Counter()
    near: collections.Counter = collections.Counter()
    for case in cases:
        target = case.consensus()
        if not target or case.predicted == target:
            continue
        section = _ancestors(target)[0]
        errors[section] += 1
        near[section] += same_at_level(case.predicted, target, 2)
    return {section: (count, near[section])
            for section, count in errors.most_common()}


def reader_accuracy(cases: list[Case]) -> list[tuple[str, float, int]]:
    """Each reader's own primary accuracy against the golden it voted on.

    The readers' own level beside the classifier's, with a caveat that must
    travel with it: the golden is built from these very votes. On an agreed
    document both readers are right by construction, and on a 2-of-3 document
    the third reader is always on the winning side, because the first two
    disagreed. Only the operator's documents test a reader from outside. Read
    the result as an upper bound, not as a ceiling measured independently.

    Args:
        cases: Cases joined to a golden.

    Returns:
        ``(reader, accuracy, n)`` per reader that voted on a scored document,
        sorted by name. A refusal counts as wrong.
    """
    voted = [c for c in cases if c.golden is not None and c.consensus()]
    names = sorted({name for c in voted for name in c.golden.votes})
    rows = []
    for name in names:
        mine = [c for c in voted if name in c.golden.votes]
        rows.append((name, _rate(mine, lambda c, n=name:
                                 c.golden.votes[n] == c.consensus()), len(mine)))
    return rows


def set_scores(predicted: set[str],
               reference: set[str]) -> tuple[float, float, float]:
    """Precision, recall and F1 of one predicted code set.

    Args:
        predicted: Codes the pipeline assigned.
        reference: Codes the reference assigns.

    Returns:
        Triple of (precision, recall, F1). An empty prediction against a
        non-empty reference scores zero rather than raising: a refusal is a
        wrong answer here, not a missing one.
    """
    if not reference:
        return (0.0, 0.0, 0.0)
    hits = len(predicted & reference)
    precision = hits / len(predicted) if predicted else 0.0
    recall = hits / len(reference)
    if not (precision + recall):
        return (precision, recall, 0.0)
    return (precision, recall, 2 * precision * recall / (precision + recall))


def set_metrics(cases: list[Case], strict: bool = True,
                use_secondary: bool = True) -> dict[str, float]:
    """Macro-averaged set precision, recall and F1 over documents.

    Macro rather than micro because the document is the unit of delivery: a
    company with four codes must not outweigh four companies with one.

    Args:
        cases: The joined cases.
        strict: Score against the majority set; False uses the union, which
            answers the different question "did the pipeline find a code
            *somebody* accepted".
        use_secondary: Include the judge's secondary codes in the prediction.
            False scores the primary alone — the what-if that asks whether
            emitting secondaries earns its place at all.

    Returns:
        Mapping with ``precision``, ``recall``, ``f1`` and ``n``.
    """
    scored = [(c.predicted_set() if use_secondary
               else ({c.predicted} if c.predicted else set()),
               c.reference_set() if strict else c.union_set())
              for c in cases]
    scored = [pair for pair in scored if pair[1]]
    if not scored:
        return {"precision": 0.0, "recall": 0.0, "f1": 0.0, "n": 0}
    triples = [set_scores(pred, ref) for pred, ref in scored]
    return {
        "precision": statistics.mean(t[0] for t in triples),
        "recall": statistics.mean(t[1] for t in triples),
        "f1": statistics.mean(t[2] for t in triples),
        "n": len(triples),
    }


def set_f1(cases: list[Case], strict: bool = True,
           use_secondary: bool = True) -> float:
    """Macro set F1 alone, for bootstrapping.

    Args:
        cases: The joined cases.
        strict: Passed to :func:`set_metrics`.
        use_secondary: Passed to :func:`set_metrics`.

    Returns:
        Macro F1 in ``[0, 1]``.
    """
    return set_metrics(cases, strict, use_secondary)["f1"]


def set_agreement(cases: list[Case]) -> tuple[float, list[tuple]]:
    """Mean pairwise set F1 between the annotators themselves.

    The ceiling on :func:`set_metrics`, exactly as
    :func:`pairwise_agreement` is the ceiling on top-1 accuracy. Secondary
    activities are the part of this task readers disagree about most, so the
    set ceiling sits below the primary-code ceiling and has to be quoted
    beside any set score.

    Args:
        cases: The joined cases.

    Returns:
        Pair of (mean F1, per-pair ``(a, b, f1, n)``).
    """
    names = sorted({a.annotator for case in cases for a in case.annotations})
    pairs = []
    for first, second in itertools.combinations(names, 2):
        scores = []
        for case in cases:
            sets = case.annotator_sets()
            if first in sets and second in sets:
                # Symmetric: F1 does not depend on which side is "predicted".
                scores.append(set_scores(sets[first], sets[second])[2])
        if scores:
            pairs.append((first, second, statistics.mean(scores), len(scores)))
    mean = statistics.mean(p[2] for p in pairs) if pairs else 0.0
    return mean, pairs


def multi_code_shares(cases: list[Case]) -> dict[str, float]:
    """How often a second line of business appears, predicted and referenced.

    Args:
        cases: The joined cases.

    Returns:
        Mapping of share names to values in ``[0, 1]``, plus their counts.
        Every share runs over documents that have a reference at all, so the
        predicted and reference shares are comparable. Against a golden,
        ``any_annotator_secondary`` is 0: no reader's answer is attached.
    """
    answered = [c for c in cases if c.union_set()]
    any_secondary = [c for c in answered
                     if any(a.secondary for a in c.annotations)]
    return {
        "predicted_multi": _rate(answered, lambda c: len(c.predicted_set()) > 1),
        "reference_multi": _rate(answered, lambda c: len(c.reference_set()) > 1),
        "union_multi": _rate(answered, lambda c: len(c.union_set()) > 1),
        "any_annotator_secondary": _rate(answered, lambda c: bool(
            any(a.secondary for a in c.annotations))),
        "n": len(answered),
        "n_any_secondary": len(any_secondary),
    }


def secondary_delta(cases: list[Case], strict: bool = True) -> float:
    """Change in macro set F1 caused by emitting secondary codes.

    Reported as a *paired* difference — the same documents scored both ways —
    because the two variants' own confidence intervals overlap heavily and
    comparing them would hide an effect the pairing makes visible.

    Args:
        cases: The joined cases.
        strict: Passed to :func:`set_metrics`.

    Returns:
        F1 with secondaries minus F1 without; negative means they cost.
    """
    return set_f1(cases, strict, True) - set_f1(cases, strict, False)


def secondary_breakdown(cases: list[Case]) -> dict[str, int]:
    """What became of each reference secondary code, and of each predicted one.

    Split by *how* a reference secondary was covered, because one number hides
    two different events. When the pipeline's **primary** equals a reference
    secondary, the two disagreed about which activity leads — that is a primary
    error, not the secondary mechanism working. Only coverage by a predicted
    secondary is evidence for the multi-label output.

    Measured against the union reference: the majority rule almost never
    promotes a secondary code with four annotators, so a strict count would
    report on an empty set. Documents without a majority primary are skipped,
    since with no agreed primary to subtract there is nothing to call
    secondary.

    Args:
        cases: The joined cases.

    Returns:
        Mapping with ``reference_total``, ``by_primary``, ``by_secondary``,
        ``missed``, ``emitted`` and ``emitted_accepted``.
    """
    counts = dict.fromkeys(
        ("reference_total", "by_primary", "by_secondary", "missed",
         "emitted", "emitted_accepted"), 0)
    for case in cases:
        consensus = case.consensus()
        if not consensus:
            continue
        for code in case.union_set() - {consensus}:
            counts["reference_total"] += 1
            if code == case.predicted:
                counts["by_primary"] += 1
            elif code in case.predicted_secondary:
                counts["by_secondary"] += 1
            else:
                counts["missed"] += 1
        for code in case.predicted_secondary:
            counts["emitted"] += 1
            counts["emitted_accepted"] += code in case.union_set()
    return counts


def with_min_annotators(cases: list[Case], minimum: int) -> list[Case]:
    """Drop documents too few sessions read to have a consensus.

    Below two readers there is no consensus to speak of: the strict-majority
    rule returns a lone reader's answer unchallenged, so the classifier would
    be scored against one unreviewed opinion while the report still called it
    a majority. A partially labelled pack makes that easy to do by accident.

    The count is taken twice, because the trap has two doors. :meth:`Case.
    consensus` counts only the sessions that *answered*, so a document two
    sessions read where one refused is a lone reader's code as well — DOC 021
    of the 400-document pack reached report 6 that way. A document needs
    ``minimum`` readers, and its code needs ``minimum`` answers; one that
    nobody answered stays, since it has no code to inflate and its refusals
    are worth counting.

    Documents nobody has read are kept, so the join rate still describes the
    whole run rather than silently shrinking to the scored subset. A golden
    case carries no annotations and is kept: it is a settled reference, not
    one reader.

    Args:
        cases: The joined cases.
        minimum: Sessions a document needs to be scored.

    Returns:
        The cases worth scoring, plus the unlabelled ones.
    """
    def enough(case: Case) -> bool:
        answers = len(case.reference_codes())
        return (len(case.annotations) >= minimum
                and (answers == 0 or answers >= minimum))

    return [c for c in cases if not c.annotations or enough(c)]


def format_report(cases: list[Case], meta: dict) -> str:
    """Render the full comparison.

    Args:
        cases: The joined cases.
        meta: Run metadata plus annotation counters.

    Returns:
        The printable report.
    """
    from eval.ci import bootstrap

    lines = [f"documents          {len(cases)}",
             f"corpus             {meta.get('corpus', 'unrecorded')}",
             f"annotators         {', '.join(meta['annotators'])}",
             f"documents labelled {meta.get('joined', 0)}"
             f" ({meta.get('join_rate', 0.0):.1%})",
             ""]

    lines.append("--- quality of the reference itself ---")
    for name in meta["annotators"]:
        lines.append(f"  {name:<20} off-catalog codes "
                     f"{meta['off_catalog'].get(name, 0):>3}   "
                     f"refusals {meta['refusals'].get(name, 0):>3}")

    mean_agree, pairs = pairwise_agreement(cases)
    lines.append("")
    lines.append(f"  mean pairwise agreement  {mean_agree:.1%}"
                 "   <- ceiling on any accuracy below")
    for first, second, agree, count in pairs:
        lines.append(f"    {first:<18} vs {second:<18} {agree:>6.1%}  (n={count})")

    consensus = [c for c in cases if c.consensus()]
    # Denominators run over labelled documents, not over every row in the run.
    # A partially labelled pilot has hundreds of rows nobody has read yet, and
    # counting those as "no majority" or as refusals describes the labelling
    # backlog as a property of the annotators.
    labelled = [c for c in cases if c.annotations]
    lines.append("")
    lines.append(f"  documents with a majority code  {len(consensus)}"
                 f"/{len(labelled)}"
                 f" ({len(consensus) / max(len(labelled), 1):.1%})")

    lines.append("")
    lines.append("--- retriever (step 3) ---")
    scored = [c for c in cases if c.agreed_codes()]
    for depth in (1, 3, 5, 10):
        interval = bootstrap(scored, lambda s, d=depth: retrieval_recall(list(s), d))
        lines.append(f"  recall@{depth:<3} {interval.render()}")

    lines.append("")
    lines.append("--- judge (step 4) ---")
    if consensus:
        interval = bootstrap(consensus, lambda s: judge_accuracy(list(s)))
        lines.append(f"  top-1 accuracy vs consensus  {interval.render()}")
    # Both counted over labelled documents, so the two lines answer the same
    # question about the same rows. The run-wide refusal share is in the
    # pipeline's own diagnostics.
    lines.append(f"  judge refused, of labelled   "
                 f"{sum(1 for c in labelled if not c.predicted)}/{len(labelled)}")
    lines.append(f"  annotators refused (majority) "
                 f"{sum(1 for c in labelled if not c.reference_codes())}")

    lines.append("")
    lines.append("--- the whole code set (multi-label) ---")
    ceiling, set_pairs = set_agreement(cases)
    lines.append(f"  mean pairwise set F1     {ceiling:.1%}"
                 "   <- ceiling on the set scores below")
    for first, second, score, count in set_pairs:
        lines.append(f"    {first:<18} vs {second:<18} {score:>6.1%}  (n={count})")

    lines.extend(_set_lines(cases))

    shares = multi_code_shares(cases)
    lines.append("")
    lines.append(f"  documents where any annotator named a secondary  "
                 f"{shares['n_any_secondary']}/{shares['n']} "
                 f"({shares['any_annotator_secondary']:.1%})")
    lines.extend(_multi_code_lines(shares))
    lines.extend(_breakdown_lines(secondary_breakdown(cases), "any annotator"))
    lines.extend(_diagnostic_lines(consensus))
    return "\n".join(lines)


def _set_lines(cases: list[Case]) -> list[str]:
    """The set-score block: both references, with and without secondaries.

    Args:
        cases: The joined cases.

    Returns:
        Report lines, each reference with its paired secondary delta.
    """
    from eval.ci import bootstrap

    lines: list[str] = []
    for label, strict in (("majority reference", True), ("union reference", False)):
        scored = [c for c in cases
                  if (c.reference_set() if strict else c.union_set())]
        lines.append("")
        lines.append(f"  {label}  (n={len(scored)})")
        for shown, use_secondary in (("primary only     ", False),
                                     ("primary+secondary", True)):
            stats = set_metrics(cases, strict, use_secondary)
            interval = bootstrap(
                scored,
                lambda s, k=strict, u=use_secondary: set_f1(list(s), k, u),
            )
            lines.append(f"    {shown}  P {stats['precision']:>5.1%}"
                         f"  R {stats['recall']:>5.1%}"
                         f"  F1 {interval.render()}")

        delta = bootstrap(scored, lambda s, k=strict: secondary_delta(list(s), k))
        hurt = sum(1 for c in scored if secondary_delta([c], strict) < 0)
        helped = sum(1 for c in scored if secondary_delta([c], strict) > 0)
        lines.append(f"    paired delta of the secondaries  {delta.render()}"
                     f"   helped {helped}, hurt {hurt}")
    return lines


def _multi_code_lines(shares: dict[str, float]) -> list[str]:
    """How often each side has more than one code.

    Args:
        shares: Output of :func:`multi_code_shares`.

    Returns:
        Report lines.
    """
    return [f"  reference set has >1 code (majority)  "
            f"{shares['reference_multi']:.1%}",
            f"  reference set has >1 code (union)     "
            f"{shares['union_multi']:.1%}",
            f"  pipeline assigned >1 code             "
            f"{shares['predicted_multi']:.1%}"]


def _breakdown_lines(counts: dict[str, int], accepted_by: str) -> list[str]:
    """What became of the reference secondaries, and of the emitted ones.

    Args:
        counts: Output of :func:`secondary_breakdown`.
        accepted_by: Who an emitted code counts as accepted by, as printed.

    Returns:
        Report lines.
    """
    return ["",
            f"  reference secondary codes            "
            f"{counts['reference_total']}",
            f"    caught by a predicted secondary   {counts['by_secondary']}"
            "   <- the multi-label mechanism working",
            f"    covered by the predicted PRIMARY  {counts['by_primary']}"
            "   <- disagreement about which activity leads",
            f"    missed entirely                   {counts['missed']}",
            f"  secondary codes the pipeline emitted {counts['emitted']}, "
            f"of which {counts['emitted_accepted']} accepted by {accepted_by}"]


def _diagnostic_lines(consensus: list[Case],
                      primary_only: bool = False) -> list[str]:
    """Truncation (F2) and confidence (F3) over the documents with a reference.

    Args:
        consensus: Cases with a reference primary.
        primary_only: Passed to :func:`retrieval_recall`, so the recall here
            means what the recall above it in the same report means.

    Returns:
        Report lines.
    """
    lines = ["", "--- truncation (F2) ---"]
    for name, group in (("fits in window", [c for c in consensus if not c.truncated]),
                        ("truncated", [c for c in consensus if c.truncated])):
        if group:
            recall = retrieval_recall(group, 10, primary_only=primary_only)
            lines.append(f"  {name:<16} n={len(group):<3} "
                         f"accuracy {judge_accuracy(group):.1%}   "
                         f"recall@10 {recall:.1%}")

    lines.append("")
    lines.append("--- confidence (F3) ---")
    right = [c.confidence for c in consensus if c.predicted == c.consensus()]
    wrong = [c.confidence for c in consensus if c.predicted != c.consensus()]
    if right and wrong:
        lines.append(f"  mean confidence when right  {statistics.mean(right):.3f}"
                     f"  (n={len(right)})")
        lines.append(f"  mean confidence when wrong  {statistics.mean(wrong):.3f}"
                     f"  (n={len(wrong)})")
        lines.append(f"  separation                  "
                     f"{statistics.mean(right) - statistics.mean(wrong):+.3f}")
    return lines


def format_golden_report(cases: list[Case], meta: dict) -> str:
    """Render the comparison against an adjudicated golden.

    The consensus report opens with the annotators' agreement, because there
    the reference is a vote and its disagreement bounds every score. Here the
    disagreement has been adjudicated away, so that block has nothing left to
    measure; its place is taken by each reader's own accuracy against the
    golden — the readers' own level, with the caveat :func:`reader_accuracy`
    states.

    Args:
        cases: Cases joined by :func:`load_cases` with a ``golden_path``.
        meta: Run metadata, including the golden's counters.

    Returns:
        The printable report.
    """
    from eval.ci import bootstrap

    scored = [c for c in cases if c.golden is not None and c.consensus()]
    decided = meta.get("decided_by", {})
    excluded = meta.get("excluded", {})
    lines = [f"documents          {len(cases)}",
             f"corpus             {meta.get('corpus', 'unrecorded')}",
             f"judge              {meta.get('judge_model', 'unrecorded')}",
             f"golden             {meta.get('golden', 'unrecorded')}",
             f"golden rows        {meta.get('golden_rows', 0)}"
             f"  ({meta.get('golden_not_in_run', 0)} not in the run)",
             f"documents labelled {meta.get('joined', 0)}"
             f" ({meta.get('join_rate', 0.0):.1%})",
             f"scored             {len(scored)}  {_tally(decided)}",
             f"excluded           {sum(excluded.values())}  {_tally(excluded)}",
             ""]

    lines.append("--- the primary code, level by level ---")
    for level in LEVELS:
        hits = sum(1 for c in scored
                   if same_at_level(c.predicted, c.consensus(), level))
        interval = bootstrap(scored,
                             lambda s, k=level: level_accuracy(list(s), k))
        lines.append(f"  L{level} {LEVEL_NAMES[level]:<12} {interval.render()}"
                     f"  ({hits}/{len(scored)})")

    lines.append("")
    lines.append("--- retriever: the reference primary among the candidates ---")
    for depth in (1, 3, 5, 10):
        interval = bootstrap(scored, lambda s, d=depth: retrieval_recall(
            list(s), d, primary_only=True))
        lines.append(f"  recall@{depth:<3} {interval.render()}")
    loose = [c for c in cases if c.agreed_codes()]
    interval = bootstrap(loose, lambda s: retrieval_recall(list(s), 10))
    lines.append(f"  recall@10 of any union code  {interval.render()}"
                 "   <- report 6's definition")

    split = error_split(cases)
    lines.append("")
    lines.append("--- where the wrong primaries went wrong ---")
    lines.append(f"  wrong                              {split['wrong']}"
                 f"/{len(scored)}")
    lines.append(f"    not among the candidates         {split['retrieval']}"
                 "   <- the judge could not have been right")
    lines.append(f"    among them, judge chose another  {split['judge']}")
    lines.append(f"    among them, judge said KEINER    {split['refused']}")
    lines.append(f"    no verdict (pipeline error)      {split['no_verdict']}")
    sections = errors_by_section(cases)
    in_section, near = sections.get(SECTION_OF_INTEREST, (0, 0))
    lines.append(f"  reference in Abschnitt {SECTION_OF_INTEREST}"
                 f"             {in_section}/{split['wrong']}"
                 f" ({in_section / max(split['wrong'], 1):.1%}),"
                 f" {near} of them inside the same Abteilung")
    lines.append("  by Abschnitt  " + ", ".join(
        f"{section} {count}" for section, (count, _) in list(sections.items())[:8]))

    lines.append("")
    lines.append("--- the whole code set (multi-label) ---")
    lines.extend(_set_lines(cases))
    lines.append("")
    lines.extend(_multi_code_lines(multi_code_shares(cases)))
    lines.extend(_breakdown_lines(secondary_breakdown(cases), "the union"))

    agreed = [c for c in scored if c.golden.decided_by == "agreed"]
    disputed = [c for c in scored if c.golden.decided_by != "agreed"]
    operator = [c for c in scored if c.golden.decided_by == "operator"]
    lines.append("")
    lines.append("--- agreed against disputed documents ---")
    for name, group in (
            ("agreed", agreed), ("disputed", disputed),
            ("  majority3", [c for c in disputed
                             if c.golden.decided_by == "majority3"]),
            ("  operator", operator)):
        if not group:
            continue
        interval = bootstrap(group, lambda s: judge_accuracy(list(s)))
        lines.append(f"  {name:<12} n={len(group):<4} L5 {interval.render()}"
                     f"   L2 {level_accuracy(group, 2):.1%}"
                     f"   recall@10 "
                     f"{retrieval_recall(group, 10, primary_only=True):.1%}")

    lines.append("")
    lines.append("--- the readers against the golden (the readers' own level) ---")
    for title, group in (("all scored", scored), ("disputed only", disputed),
                         ("operator-decided only", operator)):
        lines.append(f"  {title}")
        for name, _, count in reader_accuracy(group):
            mine = [c for c in group if name in c.golden.votes]
            interval = bootstrap(mine, lambda s, r=name: _rate(
                list(s), lambda c: c.golden.votes[r] == c.consensus()))
            lines.append(f"    {name:<18} n={count:<4} {interval.render()}")
    lines.append("  upper bounds, not a ceiling: the golden is built from these "
                 "votes, so on agreed")
    lines.append("  documents both readers are right by construction and on "
                 "2-of-3 documents the")
    lines.append("  third reader always is. Only the operator's documents test "
                 "a reader from outside.")

    lines.extend(_diagnostic_lines(scored, primary_only=True))
    return "\n".join(lines)


def _tally(counts: dict[str, int]) -> str:
    """Format counters as ``(agreed 342, operator 5)``.

    Args:
        counts: Name to count.

    Returns:
        The parenthesised list, ``""`` when empty.
    """
    if not counts:
        return ""
    return "(" + ", ".join(f"{name or 'none'} {count}"
                           for name, count in counts.items()) + ")"


def format_disagreements(cases: list[Case], limit: int = 12) -> str:
    """List documents where the judge and the consensus differ.

    Args:
        cases: The joined cases.
        limit: Maximum entries to print.

    Returns:
        The printable list.
    """
    lines = ["--- where the judge and the reference disagree ---"]
    shown = 0
    for case in cases:
        target = case.consensus()
        if not target or case.predicted == target:
            continue
        shown += 1
        if shown > limit:
            lines.append("  ... and more")
            break
        in_list = target in case.candidates
        decided = f"  [{case.golden.decided_by}]" if case.golden else ""
        lines.append(f"  DOC {case.doc:03d} {case.website[:44]}")
        lines.append(f"     reference {target} {_title(target)[:44]}{decided}")
        # A transport failure is not the judge saying KEINER.
        answer = case.predicted or ("no verdict" if case.error else "KEINER")
        lines.append(f"     judge     {answer} {_title(case.predicted)[:44]}")
        lines.append(f"     reference code was in candidates: {in_list}"
                     f"   conf {case.confidence}")
    return "\n".join(lines)


def _title(code: str) -> str:
    """Official title of a code, empty when unknown.

    Args:
        code: WZ 2025 code.

    Returns:
        The German title, or ``""``.
    """
    node = get_node(code) if code else None
    return node.title if node else ""


def main() -> None:
    """Command-line entry point."""
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--report", type=Path, default=REPORT_PATH)
    parser.add_argument("--labels", type=Path, default=LABELS_DIR)
    parser.add_argument("--show-disagreements", type=int, default=12)
    parser.add_argument(
        "--min-annotators", type=int, default=2,
        help="Score only documents this many sessions read, and a code only "
             "when this many answered. Below 2 there is no consensus to speak "
             "of: the strict-majority rule returns a lone reader's answer "
             "unchallenged, and the classifier would be measured against one "
             "unreviewed opinion")
    parser.add_argument(
        "--golden", type=Path, default=GOLDEN_PATH,
        help="Score against this adjudicated golden file (built by "
             "'python research/wz2025/tools/golden.py'). --labels and "
             "--min-annotators do not apply: the golden is the settled "
             "reference, not a reader")
    parser.add_argument(
        "--votes", action="store_true",
        help="Score against a vote among the files in --labels instead of the "
             "golden. On the 400-document pack this counts the third reader "
             "and the operator as voters (see METHODOLOGY.md)")
    args = parser.parse_args()

    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(message)s")
    if not args.votes:
        cases, meta = load_cases(args.report, golden_path=args.golden)
        print()
        print(format_golden_report(cases, meta))
        print()
        print(format_disagreements(cases, args.show_disagreements))
        return

    cases, meta = load_cases(args.report, args.labels)
    if args.min_annotators > 1:
        kept = with_min_annotators(cases, args.min_annotators)
        if len(kept) < len(cases):
            logger.warning(
                "excluding %d documents fewer than %d sessions read, or "
                "answered", len(cases) - len(kept), args.min_annotators)
        cases = kept
        matched = sum(1 for c in cases if c.annotations)
        meta["joined"] = matched
        meta["join_rate"] = matched / len(cases) if cases else 0.0
    print()
    print(format_report(cases, meta))
    print()
    print(format_disagreements(cases, args.show_disagreements))


if __name__ == "__main__":
    main()

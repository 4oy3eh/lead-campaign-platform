#!/usr/bin/env python3
"""Build the adjudicated reference for a label pack: one checked golden file.

The pack holds the labelling protocol's whole record — two independent readers
on every document, a blind third reader on the disputes, the operator on what
the vote could not settle — spread over five files. Scoring straight from that
directory treats every file as one more voter, which is wrong twice over: the
operator's decisions are counted as one vote among four, and the operator's
exclusion of a document the crawler emptied is outvoted by the one reader who
guessed a code anyway. This module turns the record into its outcome, once and
deterministically, and writes it to ``golden.jsonl``.
:func:`compare.load_cases` scores against that file
and nothing else.

**The file is generated, never hand-edited.** A test rebuilds it from the pack
and compares byte for byte, so a decision that has to change is changed in the
labels it was made from, where the reason for it is recorded.

**Primary code**, per document in manifest order:

1. ``agreed`` — both readers gave the same answer. Both refused: excluded as
   ``no_code``, since there is nothing to score a code against.
2. ``operator`` — the readers disagreed (a refusal against a code counts) and
   the operator decided the document. That decision is final: it was taken
   against the live site. An empty operator primary excludes the document as
   ``extraction_failure``, which is what an empty decision means in this
   protocol (``ADJUDICATION.md``: the crawled document carries no signal, so
   scoring it would charge the classifier for not inventing one).
3. ``majority3`` — the readers disagreed, the operator did not decide, and
   strictly more than half of the three readers gave one answer. Two refusals
   out of three exclude as ``no_code``. No majority: excluded as
   ``unresolved``, loudly — every such document is a hard one, and scoring
   without it flatters the classifier.

Only a dispute goes past the two readers, so a third-reader or operator row on
a document the two readers agreed on fails the build: the operator's would
otherwise overrule an agreement unannounced, and the third reader's would be
ignored unannounced.

**Reference sets**, in the strict-majority semantics of
:meth:`compare.Case.reference_set` — the code is in
the set when strictly more than half the answering readers named it, as primary
or secondary, and a refusing reader does not raise the bar:

* ``agreed`` — majority: codes both readers named. Union: codes either named.
* ``majority3`` — majority: codes at least two of the three readers named,
  which always includes the winning primary. Union: every code any of the three
  named, the losing primary included.
* ``operator`` — majority and union are both the operator's primary plus its
  secondaries. The readers' answers were overruled against the live site, so a
  code the operator did not keep is not one anybody standing still accepts.

``merged_secondary`` in ``resolution_fable.jsonl`` is **not** used. It is the
union of the *winning side's* secondaries — on a 2-of-3 document two readers'
codes, on a tie-break Fable's alone — so it would put a single reader's
opinion into the strict set. The resolution file serves only as a cross-check:
its recorded votes must equal the label files, and its ``resolved_primary``
must equal the recomputed majority wherever one exists. Its tie-break picks
(``fable_unique``) are not majorities and are never taken as the reference.

**Every code is validated against the live catalog**, and an off-catalog code
fails the build instead of being dropped: a reference that silently loses a
code is a different reference.

**The golden is the single, text-free label file of the research**: besides
the reference it carries each document's ``language`` (from the manifest), its
lab ``split`` (dev/test, the md5 rule of ``harness/lab.py``) and its
``secondary`` codes (the strict set without the primary). ``harness/lab.py``
and :mod:`compare` both read it.

Usage:
    python research/wz2025/tools/golden.py            # (re)build golden.jsonl
    python research/wz2025/tools/golden.py --check    # fail if it is stale
"""
from __future__ import annotations

import argparse
import collections
import json
import logging
import sys
from dataclasses import dataclass
from pathlib import Path

# The app root (shared/) and the lab harness (the split rule).
sys.path.insert(0, str(Path(__file__).resolve().parents[3]))
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "harness"))

from compare import majority_codes
from lab import split_of
from shared.wz_taxonomy import is_leaf, normalize_code

logger = logging.getLogger(__name__)

#: The 400-document label pack: manifest, the readers' labels, the golden.
PACK_DIR = Path(__file__).resolve().parents[1] / "golden"
GOLDEN_NAME = "golden.jsonl"

#: The two independent readers who labelled every document.
READERS = ("labels_opus.jsonl", "labels_sonnet.jsonl")
#: The blind third reader who labelled only the disputes.
TIEBREAKER = "labels_fable.jsonl"
#: The operator's decisions against the live sites.
OPERATOR = "labels_operator.jsonl"
#: The three-way comparison, checked against the labels but never used.
RESOLUTION = "resolution_fable.jsonl"

#: How many problems a failed build lists before it stops counting.
_SHOWN_PROBLEMS = 30


@dataclass(frozen=True)
class _Label:
    """One reader's validated answer for one document.

    Attributes:
        primary: Canonical WZ 2025 code, ``""`` for a refusal.
        codes: Primary plus secondaries; empty for a refusal, whose
            secondaries are ignored exactly as ``Case.annotator_sets`` ignores
            them.
    """

    primary: str
    codes: frozenset[str]


def build_golden(pack_dir: Path = PACK_DIR,
                 readers: tuple[str, str] = READERS,
                 tiebreaker: str = TIEBREAKER,
                 operator: str = OPERATOR,
                 resolution: str = RESOLUTION) -> list[dict]:
    """Derive the golden rows from a pack's label files.

    Args:
        pack_dir: The pack directory, holding ``manifest.jsonl``.
        readers: The two reader files every document must have a row in.
        tiebreaker: The third reader's file; may be absent.
        operator: The operator's decisions; may be absent.
        resolution: The three-way record to cross-check; may be absent.

    Returns:
        One row per manifest document, in document order. See the module
        docstring for the rules.

    Raises:
        FileNotFoundError: The manifest or a reader file is missing.
        ValueError: Any code is not a WZ 2025 Unterklasse, the manifest or a
            label file names a document twice, a row names a document the
            manifest does not hold or under another id, a reader skipped a
            document, a third-reader or operator row sits on a document the
            two readers did not dispute, or the resolution record disagrees
            with the labels. Every problem is listed, not just the first.
    """
    problems: list[str] = []
    manifest = _manifest(pack_dir / "manifest.jsonl")
    for name in readers:
        if not (pack_dir / name).exists():
            raise FileNotFoundError(f"{pack_dir / name} missing — the golden "
                                    "needs both readers on every document")
    first, second = (_labels(pack_dir / name, manifest, problems)
                     for name in readers)
    third = _labels(pack_dir / tiebreaker, manifest, problems)
    decided = _labels(pack_dir / operator, manifest, problems)
    for name, labels in zip(readers, (first, second)):
        missing = sorted(set(manifest) - set(labels))
        if missing:
            problems.append(f"{name} has no row for docs {missing[:20]}")
    _raise_if(problems)

    # Only a dispute goes past the two readers. A third-reader or operator row
    # anywhere else is outside the protocol and is refused, not interpreted.
    disputed = {doc for doc in manifest if first[doc].primary != second[doc].primary}
    for name, labels in ((tiebreaker, third), (operator, decided)):
        outside = sorted(set(labels) - disputed)
        if outside:
            problems.append(f"{name} has rows for docs {outside[:20]} that the "
                            "two readers did not dispute — only a dispute "
                            "goes past them")
    _raise_if(problems)

    names = (_stem(readers[0]), _stem(readers[1]), _stem(tiebreaker))
    rows = [_decide(doc, manifest[doc], first[doc], second[doc],
                    third.get(doc), decided.get(doc), names)
            for doc in sorted(manifest)]

    if (pack_dir / resolution).exists():
        _cross_check(pack_dir / resolution, manifest, rows, names, problems)
    _raise_if(problems)

    languages = _languages(pack_dir / "manifest.jsonl")
    rows = [_label_row(row, languages[row["doc"]]) for row in rows]

    unresolved = [row["doc"] for row in rows if row["reason"] == "unresolved"]
    if unresolved:
        logger.warning(
            "%d disputed documents have neither a majority nor an operator "
            "decision and are excluded as unresolved: %s — each is a hard "
            "case, so a score without them flatters the classifier",
            len(unresolved), unresolved[:20])
    return rows


def render_golden(rows: list[dict]) -> str:
    """Serialise golden rows exactly as they are written to disk.

    Args:
        rows: Output of :func:`build_golden`.

    Returns:
        JSONL text, one row per line, LF line endings, trailing newline.
    """
    return "".join(json.dumps(row, ensure_ascii=False) + "\n" for row in rows)


def write_golden(rows: list[dict], path: Path) -> None:
    """Write the golden file with LF line endings on every platform.

    Args:
        rows: Output of :func:`build_golden`.
        path: Destination file.
    """
    with path.open("w", encoding="utf-8", newline="\n") as handle:
        handle.write(render_golden(rows))


def is_current(rows: list[dict], path: Path) -> bool:
    """Whether the file on disk is exactly what these rows render to.

    Compared as bytes, so a CRLF checkout or a hand edit that changes nothing
    but whitespace still counts as stale.

    Args:
        rows: Output of :func:`build_golden`.
        path: The golden file; a missing file is never current.

    Returns:
        True when the file matches a fresh build byte for byte.
    """
    return path.exists() and path.read_bytes() == render_golden(rows).encode(
        "utf-8")


def summarize(rows: list[dict]) -> dict[str, object]:
    """Count how the golden's documents were decided and why some are out.

    Args:
        rows: Output of :func:`build_golden`.

    Returns:
        Mapping with ``documents``, ``scored``, ``decided_by`` (scored
        documents per rule) and ``excluded`` (documents per reason).
    """
    scored = collections.Counter(row["decided_by"] for row in rows
                                 if not row["excluded"])
    excluded = collections.Counter(row["reason"] for row in rows
                                   if row["excluded"])
    return {
        "documents": len(rows),
        "scored": sum(scored.values()),
        "decided_by": dict(sorted(scored.items())),
        "excluded": dict(sorted(excluded.items())),
    }


def _decide(doc: int, website: str, first: _Label, second: _Label,
            third: _Label | None, decided: _Label | None,
            names: tuple[str, str, str]) -> dict:
    """Apply the golden rules to one document.

    Args:
        doc: Document number.
        website: Document id.
        first: The first reader's answer.
        second: The second reader's answer.
        third: The third reader's answer, None when it did not read this one.
        decided: The operator's decision, None when there is none.
        names: Vote keys for the three readers, in that order.

    Returns:
        The golden row. :func:`build_golden` has already refused third-reader
        and operator rows on documents the two readers agreed on.
    """
    votes = {names[0]: first.primary, names[1]: second.primary}
    if first.primary == second.primary:
        if not first.primary:
            return _row(doc, website, "", (), (), "agreed", "no_code", votes)
        answers = [first.codes, second.codes]
        return _row(doc, website, first.primary, majority_codes(answers),
                    set().union(*answers), "agreed", "", votes)

    if third is not None:
        votes[names[2]] = third.primary
    if decided is not None:
        if not decided.primary:
            return _row(doc, website, "", (), (), "operator",
                        "extraction_failure", votes)
        return _row(doc, website, decided.primary, decided.codes,
                    decided.codes, "operator", "", votes)

    if third is None:
        return _row(doc, website, "", (), (), "", "unresolved", votes)
    winner = _majority_answer([first.primary, second.primary, third.primary])
    if winner is None:
        return _row(doc, website, "", (), (), "", "unresolved", votes)
    if not winner:
        return _row(doc, website, "", (), (), "majority3", "no_code", votes)
    answers = [label.codes for label in (first, second, third) if label.primary]
    return _row(doc, website, winner, majority_codes(answers),
                set().union(*answers), "majority3", "", votes)


def _row(doc: int, website: str, primary: str, majority, union,
         decided_by: str, reason: str, votes: dict[str, str]) -> dict:
    """Assemble one golden row, checking its own invariant.

    Args:
        doc: Document number.
        website: Document id.
        primary: Reference primary, ``""`` when excluded.
        majority: Strict reference set.
        union: Permissive reference set.
        decided_by: Rule that decided it.
        reason: Why it is excluded, ``""`` when it is scored.
        votes: Each reader's primary.

    Returns:
        The row, with both sets sorted so the file is deterministic.

    Raises:
        ValueError: The primary is missing from its own majority set or the
            majority set is not inside the union — a bug in the rules, which
            must not reach the file.
    """
    if primary and not (primary in majority and set(majority) <= set(union)):
        raise ValueError(f"doc {doc}: primary {primary} must sit inside its "
                         f"majority set {sorted(majority)}, and that inside "
                         f"the union {sorted(union)}")
    return {
        "doc": doc,
        "id": website,
        "primary": primary,
        "majority": sorted(majority),
        "union": sorted(union),
        "decided_by": decided_by,
        "excluded": bool(reason),
        "reason": reason,
        "votes": votes,
    }


def _label_row(row: dict, language: str) -> dict:
    """Add the lab fields to a golden row, in a fixed field order.

    Args:
        row: A row from :func:`_row`.
        language: The document's language from the manifest.

    Returns:
        The row with ``language``, ``split`` and ``secondary`` (the strict
        set without the primary) after ``id``.
    """
    secondary = sorted(set(row["majority"]) - {row["primary"]})
    head = {"doc": row["doc"], "id": row["id"], "language": language,
            "split": split_of(row["id"]), "primary": row["primary"],
            "secondary": secondary}
    return {**head, **{k: v for k, v in row.items() if k not in head}}


def _languages(path: Path) -> dict[int, str]:
    """Each document's language as the manifest records it.

    Args:
        path: ``manifest.jsonl``.

    Returns:
        ``doc -> language``; ``"de"`` where the manifest names none (the
        pack is German sites unless stated otherwise).
    """
    rows = [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()
            if line.strip()]
    return {int(row["doc"]): str(row.get("language") or "de") for row in rows}


def _majority_answer(answers: list[str]) -> str | None:
    """The answer strictly more than half the readers gave.

    Unlike :meth:`compare.Case.consensus`, a refusal
    is a vote here: two readers seeing no code outvote one who guessed, which
    is exactly the case the operator later confirmed on DOC 021.

    Args:
        answers: One primary per reader, ``""`` for a refusal.

    Returns:
        The majority answer (``""`` when it is a refusal), None when no answer
        has a majority.
    """
    answer, count = collections.Counter(answers).most_common(1)[0]
    return answer if count * 2 > len(answers) else None


def _cross_check(path: Path, manifest: dict[int, str], rows: list[dict],
                 names: tuple[str, str, str], problems: list[str]) -> None:
    """Check the three-way resolution record against the recomputed votes.

    Args:
        path: The resolution JSONL.
        manifest: ``doc -> id`` from the pack manifest.
        rows: The golden rows already decided.
        names: Vote keys for the three readers, in order.
        problems: Collects every disagreement found.
    """
    by_doc = {row["doc"]: row for row in rows}
    fields = [name.removeprefix("labels_") for name in names]
    for doc, record in _rows(path, manifest, problems).items():
        votes = by_doc[doc]["votes"]
        recorded = [_code(record.get(field), f"{path.name} doc {doc} {field}",
                          problems) for field in fields]
        for name, field, code in zip(names, fields, recorded):
            if votes.get(name, "") != code:
                problems.append(f"{path.name}: doc {doc} records {field}="
                                f"{code!r} but {name} says "
                                f"{votes.get(name, '')!r}")
        winner = _majority_answer(recorded)
        resolved = _code(record.get("resolved_primary"),
                         f"{path.name} doc {doc} resolved_primary", problems)
        if winner and resolved != winner:
            problems.append(f"{path.name}: doc {doc} resolves to {resolved!r} "
                            f"but the votes give {winner!r}")


def _manifest(path: Path) -> dict[int, str]:
    """Read the pack manifest, refusing one that names a document twice.

    A repeated number would silently keep only its last id, and a repeated id
    would give two golden rows one key — either way a document would vanish
    from the reference without anything failing.

    Args:
        path: ``manifest.jsonl``.

    Returns:
        ``doc -> id``.

    Raises:
        ValueError: A document number or an id appears twice.
    """
    manifest: dict[int, str] = {}
    seen: set[str] = set()
    problems: list[str] = []
    for number, line in enumerate(path.read_text(encoding="utf-8").splitlines(),
                                  1):
        if not line.strip():
            continue
        row = json.loads(line)
        doc, website = int(row["doc"]), str(row["id"])
        if doc in manifest:
            problems.append(f"{path.name} line {number}: doc {doc} appears twice")
        elif website in seen:
            problems.append(f"{path.name} line {number}: id {website!r} "
                            "appears twice")
        else:
            manifest[doc] = website
            seen.add(website)
    _raise_if(problems)
    return manifest


def _labels(path: Path, manifest: dict[int, str],
            problems: list[str]) -> dict[int, _Label]:
    """Read and validate one label file.

    Args:
        path: The label JSONL; a missing file reads as no labels.
        manifest: ``doc -> id`` from the pack manifest.
        problems: Collects every malformed row and off-catalog code.

    Returns:
        ``doc -> validated answer``.
    """
    if not path.exists():
        return {}
    labels: dict[int, _Label] = {}
    for doc, row in _rows(path, manifest, problems).items():
        where = f"{path.name} doc {doc}"
        primary = _code(row.get("primary"), f"{where} primary", problems)
        secondary = row.get("secondary") or []
        if not isinstance(secondary, list):
            problems.append(f"{where}: secondary is not a list: {secondary!r}")
            secondary = []
        codes = {_code(code, f"{where} secondary", problems,
                       allow_refusal=False) for code in secondary}
        codes.discard("")
        labels[doc] = _Label(primary,
                             frozenset({primary, *codes}) if primary
                             else frozenset())
    return labels


def _rows(path: Path, manifest: dict[int, str],
          problems: list[str]) -> dict[int, dict]:
    """Parse a pack file into rows by document number, checked against the pack.

    The id check is the one that matters: a row whose number drifted names a
    plausible document under the wrong company, and only the id catches it.

    Args:
        path: The JSONL file.
        manifest: ``doc -> id`` from the pack manifest.
        problems: Collects every malformed or misplaced row.

    Returns:
        ``doc -> row`` for the rows that passed.
    """
    rows: dict[int, dict] = {}
    for number, line in enumerate(path.read_text(encoding="utf-8").splitlines(),
                                  1):
        if not line.strip():
            continue
        try:
            row = json.loads(line)
        except json.JSONDecodeError as exc:
            problems.append(f"{path.name} line {number}: {exc}")
            continue
        if not isinstance(row, dict):
            problems.append(f"{path.name} line {number}: not an object")
            continue
        doc = int(row.get("doc") or 0)
        if doc not in manifest:
            problems.append(f"{path.name}: doc {doc} is not in the pack")
        elif row.get("id") != manifest[doc]:
            problems.append(f"{path.name}: doc {doc} has id {row.get('id')!r} "
                            f"but the pack says {manifest[doc]!r}")
        elif doc in rows:
            problems.append(f"{path.name}: doc {doc} appears twice")
        else:
            rows[doc] = row
    return rows


def _code(raw, where: str, problems: list[str],
          allow_refusal: bool = True) -> str:
    """Canonicalise one written code, recording it as a problem if it is bad.

    Args:
        raw: The value as written: a code, or ``None``/``""``/``"null"`` for
            a refusal.
        where: File, document and field, for the error message.
        problems: Collects the code when it is not a live Unterklasse.
        allow_refusal: False for a secondary entry, where "no code" is a
            malformed list, not a decision.

    Returns:
        The canonical code, ``""`` for a refusal or a rejected code.
    """
    if raw is None or str(raw).strip().lower() in ("", "null"):
        if not allow_refusal:
            problems.append(f"{where}: empty entry {raw!r}")
        return ""
    code = normalize_code(str(raw))
    if not is_leaf(code):
        problems.append(f"{where}: {raw!r} is not a WZ 2025 Unterklasse")
        return ""
    return code


def _stem(name: str) -> str:
    """The vote key for a label file — its stem, as compare.py names annotators.

    Args:
        name: File name.

    Returns:
        ``labels_opus.jsonl`` -> ``labels_opus``.
    """
    return Path(name).stem


def _raise_if(problems: list[str]) -> None:
    """Fail the build when anything was found, listing what.

    Args:
        problems: Everything wrong with the inputs.

    Raises:
        ValueError: There is at least one problem.
    """
    if problems:
        shown = "\n  ".join(problems[:_SHOWN_PROBLEMS])
        more = len(problems) - _SHOWN_PROBLEMS
        raise ValueError(f"cannot build the golden, {len(problems)} "
                         f"problem(s):\n  {shown}"
                         + (f"\n  ... and {more} more" if more > 0 else ""))


def main() -> None:
    """Command-line entry point."""
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--pack-dir", type=Path, default=PACK_DIR)
    parser.add_argument("--out", type=Path, default=None,
                        help=f"destination; default <pack-dir>/{GOLDEN_NAME}")
    parser.add_argument("--check", action="store_true",
                        help="rebuild in memory and fail if the file on disk "
                             "differs, instead of writing it")
    args = parser.parse_args()

    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(message)s")
    out = args.out or args.pack_dir / GOLDEN_NAME
    rows = build_golden(args.pack_dir)
    stats = summarize(rows)
    print(f"   documents: {stats['documents']}")
    print(f"      scored: {stats['scored']}  {stats['decided_by']}")
    print(f"    excluded: {stats['documents'] - stats['scored']}"
          f"  {stats['excluded']}")
    if args.check:
        if not is_current(rows, out):
            print(f"       stale: {out} is missing or differs from a fresh "
                  "build — rebuild it, do not edit it")
            sys.exit(1)
        print(f"     matches: {out}")
        return
    write_golden(rows, out)
    print(f"        path: {out}")


if __name__ == "__main__":
    main()

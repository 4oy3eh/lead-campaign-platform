"""Unit tests for the adjudicated golden — how it is built and how it scores.

Offline: no database, no Gemini. Label packs are written to a temporary
directory, so the rules that decide the reference — who wins a dispute, what
enters the strict set, what is excluded and why — are checked as logic, and the
committed golden is checked against a fresh build of the committed pack.

Run from the repository root:
    python -m pytest research/wz2025/tests/test_golden.py -v
"""

import json
import logging
import sys
from pathlib import Path

import golden
import pytest
from compare import (
    Annotation,
    Case,
    GoldenLabel,
    error_split,
    errors_by_section,
    format_golden_report,
    level_accuracy,
    load_annotations,
    load_cases,
    load_golden,
    multi_code_shares,
    reader_accuracy,
    retrieval_recall,
    with_min_annotators,
)

OPUS, SONNET, FABLE, OPERATOR = golden.READERS + (golden.TIEBREAKER,
                                                   golden.OPERATOR)


def _label(doc: int, primary, secondary=(), website: str = "") -> dict:
    """One label row as the pack's label files write it.

    Args:
        doc: Document number.
        primary: Primary code, ``None`` for a refusal.
        secondary: Further codes.
        website: Document id; defaults to the pack's id for *doc*.

    Returns:
        The row.
    """
    return {"doc": doc, "id": website or f"https://doc{doc}.de",
            "primary": primary, "confidence": "hoch",
            "secondary": list(secondary), "evidence": "", "note": ""}


def _pack(tmp_path: Path, files: dict[str, list[dict]], docs: int = 1) -> Path:
    """Write a label pack: a manifest plus the given label files.

    Args:
        tmp_path: Directory to build the pack in.
        files: ``file name -> rows``.
        docs: How many documents the manifest declares.

    Returns:
        The pack directory.
    """
    (tmp_path / "manifest.jsonl").write_text(
        "".join(json.dumps({"doc": n, "id": f"https://doc{n}.de"}) + "\n"
                for n in range(1, docs + 1)), encoding="utf-8")
    for name, rows in files.items():
        (tmp_path / name).write_text(
            "".join(json.dumps(row) + "\n" for row in rows), encoding="utf-8")
    return tmp_path


def _only(tmp_path: Path, files: dict[str, list[dict]]) -> dict:
    """Build a one-document pack and return its golden row.

    Args:
        tmp_path: Directory to build the pack in.
        files: ``file name -> rows`` for document 1.

    Returns:
        The single golden row.
    """
    rows = golden.build_golden(_pack(tmp_path, files))
    assert len(rows) == 1
    return rows[0]


# --------------------------------------------------------------------------
# Building the golden: who decides the primary
# --------------------------------------------------------------------------

def test_agreed_reference_set_is_what_both_readers_named(tmp_path):
    """Two readers naming one code is the reference; the strict set is what
    both named, and the union keeps a secondary only one thought of."""
    row = _only(tmp_path, {
        OPUS: [_label(1, "70.20.0", ["68.20.2"])],
        SONNET: [_label(1, "70.20.0", ["47.22.0"])],
    })
    assert row["decided_by"] == "agreed" and not row["excluded"]
    assert row["primary"] == "70.20.0"
    assert row["majority"] == ["70.20.0"]
    assert row["union"] == ["47.22.0", "68.20.2", "70.20.0"]


def test_a_secondary_both_readers_named_joins_the_strict_set(tmp_path):
    """Agreement on a second activity is as much a reference as on the first."""
    row = _only(tmp_path, {
        OPUS: [_label(1, "70.20.0", ["68.20.2"])],
        SONNET: [_label(1, "70.20.0", ["68.20.2"])],
    })
    assert row["majority"] == ["68.20.2", "70.20.0"]


def test_both_readers_refusing_excludes_the_document(tmp_path):
    """No code to score a code against: excluded, with the reason recorded."""
    row = _only(tmp_path, {OPUS: [_label(1, None)], SONNET: [_label(1, None)]})
    assert row["excluded"] and row["reason"] == "no_code"
    assert row["primary"] == "" and row["majority"] == [] and row["union"] == []


def test_a_dispute_is_settled_two_of_three(tmp_path):
    """The blind third reader breaks the tie; the losing primary stays in the
    union, because a reader did name it."""
    row = _only(tmp_path, {
        OPUS: [_label(1, "94.11.0")],
        SONNET: [_label(1, "94.12.0")],
        FABLE: [_label(1, "94.11.0")],
    })
    assert row["decided_by"] == "majority3"
    assert row["primary"] == "94.11.0"
    assert row["majority"] == ["94.11.0"]
    assert row["union"] == ["94.11.0", "94.12.0"]
    assert row["votes"] == {"labels_opus": "94.11.0", "labels_sonnet": "94.12.0",
                            "labels_fable": "94.11.0"}


def test_a_two_of_three_set_admits_only_codes_two_readers_named(tmp_path):
    """The DOC 286 shape: a code only the third reader named is its opinion.

    ``merged_secondary`` in the resolution file would have put it in the
    strict set; the golden counts it instead.
    """
    row = _only(tmp_path, {
        OPUS: [_label(1, "56.11.1", ["55.10.3", "47.22.0"])],
        SONNET: [_label(1, "55.10.3", ["47.22.0"])],
        FABLE: [_label(1, "56.11.1", ["55.10.3", "10.13.9"])],
    })
    assert row["majority"] == ["47.22.0", "55.10.3", "56.11.1"]
    assert "10.13.9" in row["union"] and "10.13.9" not in row["majority"]


def test_the_operator_overrules_the_vote(tmp_path):
    """The operator checked the live site; the readers' 2-of-3 does not count.

    Its secondaries are the reference set, and the overruled codes are not
    kept even in the union.
    """
    row = _only(tmp_path, {
        OPUS: [_label(1, "55.10.3")],
        SONNET: [_label(1, "56.11.1")],
        FABLE: [_label(1, "55.10.3")],
        OPERATOR: [_label(1, "68.20.2", ["56.21.0"])],
    })
    assert row["decided_by"] == "operator"
    assert row["primary"] == "68.20.2"
    assert row["majority"] == row["union"] == ["56.21.0", "68.20.2"]


def test_an_empty_operator_decision_excludes_as_extraction_failure(tmp_path):
    """The DOC 021 case: one reader guessed a code from the brand name.

    Read as four voters, that lone code would be the "consensus" — the
    operator's decision that the document carries no signal is final.
    """
    row = _only(tmp_path, {
        OPUS: [_label(1, "62.20.1")],
        SONNET: [_label(1, None)],
        FABLE: [_label(1, "")],
        OPERATOR: [_label(1, "")],
    })
    assert row["excluded"] and row["reason"] == "extraction_failure"
    assert row["decided_by"] == "operator" and row["primary"] == ""


def test_two_refusals_outvote_one_guess(tmp_path):
    """A refusal is a vote in the 2-of-3: two readers seeing no code win."""
    row = _only(tmp_path, {
        OPUS: [_label(1, "62.20.1")],
        SONNET: [_label(1, None)],
        FABLE: [_label(1, "")],
    })
    assert row["excluded"] and row["reason"] == "no_code"
    assert row["decided_by"] == "majority3"


def test_a_three_way_split_without_the_operator_is_unresolved(tmp_path, caplog):
    """Excluded loudly: dropping hard cases quietly flatters the classifier."""
    with caplog.at_level(logging.WARNING):
        row = _only(tmp_path, {
            OPUS: [_label(1, "85.59.9")],
            SONNET: [_label(1, "94.99.9")],
            FABLE: [_label(1, "70.20.0")],
        })
    assert row["excluded"] and row["reason"] == "unresolved"
    assert "unresolved" in caplog.text


def test_a_tie_break_pick_is_not_a_majority(tmp_path):
    """The resolution file's ``fable_unique`` pick is one reader's code.

    It is checked against the labels, never taken as the reference.
    """
    pack = _pack(tmp_path, {
        OPUS: [_label(1, "85.59.9")],
        SONNET: [_label(1, "94.99.9")],
        FABLE: [_label(1, "70.20.0")],
        golden.RESOLUTION: [{"doc": 1, "id": "https://doc1.de",
                             "opus": "85.59.9", "sonnet": "94.99.9",
                             "fable": "70.20.0", "status": "fable_unique",
                             "resolved_primary": "70.20.0",
                             "merged_secondary": []}],
    })
    row = golden.build_golden(pack)[0]
    assert row["reason"] == "unresolved" and row["primary"] == ""


def test_a_dispute_without_a_third_reader_is_unresolved(tmp_path):
    """Two readers who disagree and nobody after them settle nothing."""
    row = _only(tmp_path, {OPUS: [_label(1, "85.59.9")],
                           SONNET: [_label(1, "94.99.9")]})
    assert row["reason"] == "unresolved"


# --------------------------------------------------------------------------
# Building the golden: what fails the build
# --------------------------------------------------------------------------

@pytest.mark.parametrize("field, rows", [
    ("primary", [_label(1, "96.09.9")]),
    ("secondary", [_label(1, "70.20.0", ["62.01.0"])]),
])
def test_an_off_catalog_code_fails_the_build(tmp_path, field, rows):
    """A WZ 2008 code is not dropped quietly: the reference would change."""
    pack = _pack(tmp_path, {OPUS: rows, SONNET: [_label(1, "70.20.0")]})
    with pytest.raises(ValueError, match="not a WZ 2025 Unterklasse"):
        golden.build_golden(pack)


def test_a_row_under_the_wrong_id_fails_the_build(tmp_path):
    """A drifted document number names a plausible document; the id does not."""
    pack = _pack(tmp_path, {
        OPUS: [_label(1, "70.20.0", website="https://other.de")],
        SONNET: [_label(1, "70.20.0")],
    })
    with pytest.raises(ValueError, match="pack says"):
        golden.build_golden(pack)


def test_a_reader_who_skipped_a_document_fails_the_build(tmp_path):
    """Both readers read every document; a gap is a broken record."""
    pack = _pack(tmp_path, {
        OPUS: [_label(1, "70.20.0"), _label(2, "70.20.0")],
        SONNET: [_label(1, "70.20.0")],
    }, docs=2)
    with pytest.raises(ValueError, match="no row for docs"):
        golden.build_golden(pack)


def test_a_resolution_record_that_contradicts_the_labels_fails(tmp_path):
    """The record and the labels it summarises must tell the same story."""
    pack = _pack(tmp_path, {
        OPUS: [_label(1, "94.11.0")],
        SONNET: [_label(1, "94.12.0")],
        FABLE: [_label(1, "94.11.0")],
        golden.RESOLUTION: [{"doc": 1, "id": "https://doc1.de",
                             "opus": "94.11.0", "sonnet": "94.12.0",
                             "fable": "94.11.0", "status": "fable+opus",
                             "resolved_primary": "94.12.0",
                             "merged_secondary": []}],
    })
    with pytest.raises(ValueError, match="the votes give"):
        golden.build_golden(pack)


def test_a_resolution_record_with_another_vote_fails(tmp_path):
    """A record whose votes are not the labels' summarises another pack."""
    pack = _pack(tmp_path, {
        OPUS: [_label(1, "94.11.0")],
        SONNET: [_label(1, "94.12.0")],
        FABLE: [_label(1, "94.11.0")],
        golden.RESOLUTION: [{"doc": 1, "id": "https://doc1.de",
                             "opus": "94.11.0", "sonnet": "94.99.9",
                             "fable": "94.11.0", "status": "fable+opus",
                             "resolved_primary": "94.11.0",
                             "merged_secondary": []}],
    })
    with pytest.raises(ValueError,
                       match="records sonnet='94.99.9' but labels_sonnet says "
                             "'94.12.0'"):
        golden.build_golden(pack)


@pytest.mark.parametrize("reader", [FABLE, OPERATOR])
def test_a_row_past_the_two_readers_on_an_agreed_document_fails(tmp_path,
                                                                reader):
    """Only a dispute goes to the third reader and the operator. An operator
    row elsewhere would overrule an agreement unannounced; a third-reader row
    would be ignored unannounced. Neither is interpreted."""
    pack = _pack(tmp_path, {
        OPUS: [_label(1, "70.20.0")],
        SONNET: [_label(1, "70.20.0")],
        reader: [_label(1, "68.20.2")],
    })
    with pytest.raises(ValueError, match="did not dispute"):
        golden.build_golden(pack)


def test_a_label_naming_a_document_twice_fails_the_build(tmp_path):
    """A second row for one document is a broken record, not a second vote."""
    pack = _pack(tmp_path, {
        OPUS: [_label(1, "70.20.0"), _label(1, "68.20.2")],
        SONNET: [_label(1, "70.20.0")],
    })
    with pytest.raises(ValueError, match="doc 1 appears twice"):
        golden.build_golden(pack)


@pytest.mark.parametrize("manifest, problem", [
    ([(1, "https://doc1.de"), (1, "https://doc2.de")], "doc 1 appears twice"),
    ([(1, "https://doc1.de"), (2, "https://doc1.de")],
     "id 'https://doc1.de' appears twice"),
])
def test_a_manifest_naming_a_document_twice_fails_the_build(tmp_path, manifest,
                                                            problem):
    """A repeated number would keep only its last id; a repeated id would give
    two golden rows one key. Either way a document would vanish."""
    pack = _pack(tmp_path, {OPUS: [_label(1, "70.20.0")],
                            SONNET: [_label(1, "70.20.0")]})
    (pack / "manifest.jsonl").write_text(
        "".join(json.dumps({"doc": doc, "id": website}) + "\n"
                for doc, website in manifest), encoding="utf-8")
    with pytest.raises(ValueError, match=problem):
        golden.build_golden(pack)


def test_a_row_for_a_document_outside_the_pack_fails_the_build(tmp_path):
    """A label for a document the pack never held labels something else."""
    pack = _pack(tmp_path, {
        OPUS: [_label(1, "70.20.0"), _label(2, "70.20.0")],
        SONNET: [_label(1, "70.20.0")],
    })
    with pytest.raises(ValueError, match="doc 2 is not in the pack"):
        golden.build_golden(pack)


def test_check_finds_every_kind_of_stale_file(tmp_path):
    """A hand edit, a CRLF checkout and a missing file are all stale."""
    pack = _pack(tmp_path, {OPUS: [_label(1, "70.20.0")],
                            SONNET: [_label(1, "70.20.0")]})
    rows = golden.build_golden(pack)
    path = pack / golden.GOLDEN_NAME
    assert not golden.is_current(rows, path)                       # missing
    golden.write_golden(rows, path)
    assert golden.is_current(rows, path)
    text = path.read_text(encoding="utf-8")
    path.write_bytes(text.replace("\n", "\r\n").encode("utf-8"))
    assert not golden.is_current(rows, path)                       # CRLF
    path.write_text(text.replace('"agreed"', '"operator"'), encoding="utf-8",
                    newline="\n")
    assert not golden.is_current(rows, path)                       # edited


def test_the_check_flag_exits_non_zero_on_a_stale_file(tmp_path, monkeypatch,
                                                       capsys):
    """``--check`` is what keeps the golden honest in a pipeline: it must fail
    the process, not just print."""
    pack = _pack(tmp_path, {OPUS: [_label(1, "70.20.0")],
                            SONNET: [_label(1, "70.20.0")]})
    path = pack / golden.GOLDEN_NAME
    path.write_text("{}\n", encoding="utf-8", newline="\n")
    monkeypatch.setattr(sys, "argv", ["golden", "--pack-dir", str(pack),
                                      "--check"])
    with pytest.raises(SystemExit) as exit_info:
        golden.main()
    assert exit_info.value.code == 1
    assert "stale" in capsys.readouterr().out

    golden.write_golden(golden.build_golden(pack), path)
    golden.main()
    assert "matches" in capsys.readouterr().out


def test_the_golden_is_written_deterministically_with_lf(tmp_path):
    """Rebuilding the same pack gives the same bytes, on every platform."""
    pack = _pack(tmp_path, {
        OPUS: [_label(1, "70.20.0", ["68.20.2", "47.22.0"])],
        SONNET: [_label(1, "70.20.0", ["47.22.0", "68.20.2"])],
    })
    out = tmp_path / golden.GOLDEN_NAME
    golden.write_golden(golden.build_golden(pack), out)
    first = out.read_bytes()
    golden.write_golden(golden.build_golden(pack), out)
    assert out.read_bytes() == first
    assert b"\r" not in first and first.endswith(b"\n")


def test_the_committed_golden_is_a_fresh_build_of_the_committed_pack():
    """The golden is generated, never edited: any drift between it and the
    labels it was built from fails here. Also pins the counts report 7
    rests on."""
    path = golden.PACK_DIR / golden.GOLDEN_NAME
    assert path.exists(), f"{path} is missing: run tools/golden.py"
    rows = golden.build_golden(golden.PACK_DIR)
    assert golden.render_golden(rows).encode("utf-8") == path.read_bytes()
    assert golden.summarize(rows) == {
        "documents": 400, "scored": 397,
        "decided_by": {"agreed": 342, "majority3": 50, "operator": 5},
        "excluded": {"extraction_failure": 1, "no_code": 2},
    }


# --------------------------------------------------------------------------
# Scoring against the golden
# --------------------------------------------------------------------------

def _gold(primary: str = "94.11.0", majority=None, union=None,
          decided_by: str = "agreed", reason: str = "", votes=None,
          website: str = "x.de") -> GoldenLabel:
    """Build a golden label.

    Args:
        primary: Reference primary, ``""`` when excluded.
        majority: Strict set; defaults to the primary alone.
        union: Permissive set; defaults to the majority set.
        decided_by: Rule that decided it.
        reason: Exclusion reason; non-empty excludes the document.
        votes: Each reader's primary.
        website: Document id.

    Returns:
        The label.
    """
    majority = tuple(majority if majority is not None
                     else ([primary] if primary else []))
    return GoldenLabel(doc=1, website=website, primary=primary,
                       majority=majority,
                       union=tuple(union if union is not None else majority),
                       decided_by=decided_by, excluded=bool(reason),
                       reason=reason, votes=dict(votes or {}))


def _case(predicted: str = "94.11.0", candidates=("94.11.0", "94.12.0"),
          gold: GoldenLabel | None = None, secondary=(), error: str = "",
          annotations=()) -> Case:
    """Build a case joined to a golden label.

    Args:
        predicted: The judge's code, ``""`` for KEINER.
        candidates: Retrieved codes, best first.
        gold: The reference.
        secondary: Further codes the judge assigned.
        error: The pipeline's error for the document.
        annotations: Reader answers, which the golden must override.

    Returns:
        The case.
    """
    return Case(doc=1, website="x.de", truncated=False,
                candidates=tuple(candidates), predicted=predicted,
                confidence=0.9, rank=1, predicted_secondary=tuple(secondary),
                annotations=list(annotations), error=error, golden=gold)


def _ann(annotator: str, primary: str) -> Annotation:
    """Build a reader's answer.

    Args:
        annotator: Session name.
        primary: Primary code, ``""`` for a refusal.

    Returns:
        The annotation.
    """
    return Annotation(annotator=annotator, doc=1, website="x.de",
                      primary=primary, confidence="hoch", secondary=(),
                      raw_primary=primary, off_catalog=False)


def test_the_golden_replaces_the_vote():
    """A settled dispute must not be recounted from the readers' answers."""
    case = _case(gold=_gold("94.11.0", union=("94.11.0", "94.12.0")),
                 annotations=[_ann("a", "94.12.0"), _ann("b", "94.12.0")])
    assert case.consensus() == "94.11.0"
    assert case.reference_set() == {"94.11.0"}
    assert case.union_set() == case.agreed_codes() == {"94.11.0", "94.12.0"}


def test_an_excluded_golden_document_has_no_reference():
    """Excluded means unscored, whatever a reader guessed."""
    case = _case(gold=_gold("", reason="extraction_failure"),
                 annotations=[_ann("a", "62.20.1")])
    assert case.consensus() == ""
    assert case.reference_set() == case.union_set() == set()
    assert multi_code_shares([case])["n"] == 0


def test_a_golden_case_survives_the_one_reader_guard():
    """The golden is a settled reference, not one reader to be filtered."""
    case = _case(gold=_gold())
    assert with_min_annotators([case], 2) == [case]


def test_a_golden_file_is_never_read_as_an_annotator(tmp_path):
    """Recognised by its content, whatever it is called: under the label
    glob a golden would vote on itself."""
    (tmp_path / "labels_a.jsonl").write_text(
        json.dumps(_label(1, "70.20.0")) + "\n", encoding="utf-8")
    (tmp_path / "reference_v2.jsonl").write_text(
        json.dumps({"doc": 1, "id": "https://doc1.de", "primary": "70.20.0",
                    "majority": ["70.20.0"], "union": ["70.20.0"],
                    "decided_by": "agreed", "excluded": False, "reason": "",
                    "votes": {}}) + "\n", encoding="utf-8")
    assert sorted(load_annotations(tmp_path)) == ["labels_a"]


def test_an_annotator_file_is_not_a_golden(tmp_path):
    """Passing a reader's labels as --golden must fail, not score."""
    path = tmp_path / "labels_a.jsonl"
    path.write_text(json.dumps(_label(1, "70.20.0")) + "\n", encoding="utf-8")
    with pytest.raises(ValueError, match="not a golden row"):
        load_golden(path)


@pytest.mark.parametrize("row, problem", [
    ({"primary": "70200", "majority": ["70200"], "union": ["70200"]},
     "'70200' is not a canonical WZ 2025 Unterklasse"),
    ({"primary": "96.09.9", "majority": ["96.09.9"], "union": ["96.09.9"]},
     "'96.09.9' is not a canonical WZ 2025 Unterklasse"),
    ({"primary": "70.20.0", "majority": ["68.20.2"], "union": ["68.20.2"]},
     "must sit inside the majority set"),
    ({"primary": "", "majority": [], "union": [], "excluded": True},
     "an excluded row must carry a reason and no codes"),
    ({"primary": "70.20.0", "majority": ["70.20.0"], "union": ["70.20.0"],
      "reason": "no_code"},
     "a scored row needs a primary and no exclusion reason"),
    ({"primary": "70.20.0", "majority": ["70.20.0"], "union": ["70.20.0"],
      "decided_by": "agred"},
     "unknown decided_by 'agred'"),
])
def test_a_golden_row_that_was_edited_by_hand_is_refused(tmp_path, row, problem):
    """A non-canonical or off-catalog code, a primary outside its own set, an
    exclusion without a reason, a reason on a scored row or an unknown rule —
    the last would quietly move a document into the disputed subset — means
    the file is no longer the build, and the error says which."""
    data = {"doc": 1, "id": "https://doc1.de", "decided_by": "agreed",
            "excluded": False, "reason": "", "votes": {}, **row}
    path = tmp_path / "golden.jsonl"
    path.write_text(json.dumps(data) + "\n", encoding="utf-8")
    with pytest.raises(ValueError, match=problem):
        load_golden(path)


def test_a_golden_naming_a_document_twice_is_refused(tmp_path):
    """Two rows under one id would score whichever was read last."""
    data = {"doc": 1, "id": "https://doc1.de", "primary": "70.20.0",
            "majority": ["70.20.0"], "union": ["70.20.0"],
            "decided_by": "agreed", "excluded": False, "reason": "", "votes": {}}
    path = tmp_path / "golden.jsonl"
    path.write_text((json.dumps(data) + "\n") * 2, encoding="utf-8")
    with pytest.raises(ValueError, match="appears twice"):
        load_golden(path)


def test_a_file_mixing_golden_and_annotation_rows_is_reported(tmp_path, caplog):
    """One stray ``decided_by`` must not make a reader's vote vanish quietly."""
    stray = {**_label(2, "68.20.2"), "decided_by": "agreed"}
    (tmp_path / "labels_a.jsonl").write_text(
        json.dumps(_label(1, "70.20.0")) + "\n" + json.dumps(stray) + "\n",
        encoding="utf-8")
    with caplog.at_level(logging.WARNING):
        sessions = load_annotations(tmp_path)
    assert [a.primary for a in sessions["labels_a"]] == ["70.20.0"]
    assert "mixes 1 annotation rows with 1 rows carrying 'decided_by'" in caplog.text


def test_load_cases_joins_the_golden_and_declares_the_join(tmp_path, caplog):
    """The join rate is stated against a golden too; a document the golden
    does not know is a mistake to report, not a silent zero."""
    run = tmp_path / "run.jsonl"
    rows = [{"_meta": {"corpus": "eligible", "judge_model": "m"}}]
    for website in ("https://doc1.de", "https://doc2.de", "https://doc3.de"):
        rows.append({"id": website, "truncated": False,
                     "candidates": [{"code": "70.20.0"}],
                     "verdict": {"primary": "70.20.0", "confidence": 0.9,
                                 "retriever_rank": 1, "secondary": []}})
    run.write_text("".join(json.dumps(r) + "\n" for r in rows), encoding="utf-8")
    pack = _pack(tmp_path, {
        OPUS: [_label(1, "70.20.0"), _label(2, None)],
        SONNET: [_label(1, "70.20.0"), _label(2, None)],
    }, docs=2)
    path = tmp_path / golden.GOLDEN_NAME
    golden.write_golden(golden.build_golden(pack), path)

    with caplog.at_level(logging.WARNING):
        cases, meta = load_cases(run, golden_path=path)
    assert meta["joined"] == 2 and meta["join_rate"] == pytest.approx(2 / 3)
    assert "only 2 of 3" in caplog.text
    assert meta["decided_by"] == {"agreed": 1}
    assert meta["excluded"] == {"no_code": 1}
    assert meta["annotators"] == []
    assert meta["golden_rows"] == 2 and meta["golden_not_in_run"] == 0
    assert [c.consensus() for c in cases] == ["70.20.0", "", ""]


def test_golden_documents_the_run_never_classified_are_reported(tmp_path,
                                                                caplog):
    """The other direction of the join: a golden document missing from the run
    would otherwise just be absent from every count."""
    run = tmp_path / "run.jsonl"
    run.write_text(
        json.dumps({"_meta": {"corpus": "eligible"}}) + "\n"
        + json.dumps({"id": "https://doc1.de", "truncated": False,
                      "candidates": [{"code": "70.20.0"}],
                      "verdict": {"primary": "70.20.0", "confidence": 0.9,
                                  "retriever_rank": 1, "secondary": []}}) + "\n",
        encoding="utf-8")
    pack = _pack(tmp_path, {
        OPUS: [_label(1, "70.20.0"), _label(2, "68.20.2")],
        SONNET: [_label(1, "70.20.0"), _label(2, "68.20.2")],
    }, docs=2)
    path = tmp_path / golden.GOLDEN_NAME
    golden.write_golden(golden.build_golden(pack), path)

    with caplog.at_level(logging.WARNING):
        _, meta = load_cases(run, golden_path=path)
    assert meta["join_rate"] == 1.0
    assert meta["golden_rows"] == 2 and meta["golden_not_in_run"] == 1
    assert "1 of 2 golden documents are not in the run" in caplog.text
    assert "https://doc2.de" in caplog.text


def test_accuracy_is_measured_at_every_level():
    """94.12.0 for 94.11.0 is right down to the Gruppe, wrong below it; a
    refusal is wrong at every level."""
    near = _case(predicted="94.12.0", gold=_gold("94.11.0"))
    refused = _case(predicted="", gold=_gold("94.11.0"))
    assert [level_accuracy([near], k) for k in (1, 2, 3, 4, 5)] == [
        1.0, 1.0, 1.0, 0.0, 0.0]
    assert [level_accuracy([refused], k) for k in (1, 2, 3, 4, 5)] == [0.0] * 5


def test_strict_recall_needs_the_primary_itself():
    """A list holding only a secondary was something to pick, not the answer:
    the judge could not have got the primary right from it."""
    case = _case(candidates=("68.20.2", "47.22.0"),
                 gold=_gold("70.20.0", union=("70.20.0", "68.20.2")))
    assert retrieval_recall([case], 10) == 1.0
    assert retrieval_recall([case], 10, primary_only=True) == 0.0


def test_error_split_tells_the_retriever_from_the_judge():
    """Each wrong answer goes to exactly one cause, and an error is neither
    a judge decision nor a KEINER."""
    gold = _gold("94.11.0")
    cases = [
        _case(predicted="94.11.0", gold=gold),                         # right
        _case(predicted="70.20.0", candidates=("70.20.0",), gold=gold),
        _case(predicted="94.12.0", gold=gold),                         # judge
        _case(predicted="", gold=gold),                                # KEINER
        _case(predicted="", gold=gold, error="ConnectError"),          # none
    ]
    assert error_split(cases) == {"wrong": 4, "no_verdict": 1, "retrieval": 1,
                                  "judge": 1, "refused": 1}


def test_errors_by_section_separates_neighbours_from_a_branch_change():
    """94.12.0 for 94.11.0 is a neighbour; 46.81.0 left the family."""
    gold = _gold("94.11.0")
    counts = errors_by_section([_case(predicted="94.12.0", gold=gold),
                                _case(predicted="46.81.0", gold=gold),
                                _case(predicted="94.11.0", gold=gold)])
    assert counts == {"T": (2, 1)}


def test_reader_accuracy_scores_each_reader_on_its_own_votes():
    """A refusal counts as wrong, and the third reader is measured only where
    it read."""
    agreed = _gold("94.11.0", votes={"opus": "94.11.0", "sonnet": "94.11.0"})
    disputed = _gold("94.11.0", decided_by="majority3",
                     votes={"opus": "94.11.0", "sonnet": "",
                            "fable": "94.11.0"})
    rows = reader_accuracy([_case(gold=agreed), _case(gold=disputed)])
    assert rows == [("fable", 1.0, 1), ("opus", 1.0, 2), ("sonnet", 0.5, 2)]


def test_the_golden_report_renders_and_states_its_caveat():
    """The report must print, name what was excluded, and say that the
    readers' accuracy is not an independent ceiling."""
    cases = [
        _case(gold=_gold("94.11.0", votes={"opus": "94.11.0",
                                           "sonnet": "94.11.0"})),
        _case(predicted="94.12.0",
              gold=_gold("94.11.0", decided_by="operator",
                         votes={"opus": "94.12.0", "sonnet": "94.12.0"})),
        _case(gold=_gold("", reason="no_code")),
    ]
    meta = {"corpus": "eligible", "judge_model": "m", "golden": "g.jsonl",
            "golden_rows": 4, "golden_not_in_run": 1,
            "joined": 3, "join_rate": 1.0,
            "decided_by": {"agreed": 1, "operator": 1},
            "excluded": {"no_code": 1}}
    text = format_golden_report(cases, meta)
    assert "golden rows        4  (1 not in the run)" in text
    assert "scored             2  (agreed 1, operator 1)" in text
    assert "excluded           1  (no_code 1)" in text
    assert "L5 Unterklasse" in text and "(1/2)" in text
    assert "upper bounds, not a ceiling" in text

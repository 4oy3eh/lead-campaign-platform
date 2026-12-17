#!/usr/bin/env python3
"""Tests for the lexical retriever, rank fusion and the candidate config."""

import json
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import pytest  # noqa: E402

from enrichment.wz_classifier.index import Candidate  # noqa: E402
from enrichment.wz_classifier.judge import format_candidates  # noqa: E402
from enrichment.wz_classifier.lexical import (  # noqa: E402
    LEXICAL_VERSION,
    LexicalIndex,
    tokenize,
)
from enrichment.wz_classifier.retrieval import (  # noqa: E402
    HYBRID_VECTOR_DEPTH,
    CandidateConfig,
    fuse,
)
from shared.wz_taxonomy import leaves  # noqa: E402

CATALOG = {
    "86.23.0": "Zahnarztpraxen. Zahnärztliche Behandlung, Kieferorthopädie",
    "45.20.1": "Instandhaltung und Reparatur von Kraftwagen, Kfz-Werkstatt",
    "56.11.1": "Restaurants mit Bedienung, Gaststätten, Speisewirtschaften",
    "94.12.0": "Berufsorganisationen, Kammern der freien Berufe",
}


def test_tokenize_pads_words_and_drops_function_words():
    grams = tokenize("Die Zahnarztpraxis und der Arzt")
    assert "_zahn" in grams and "axis_" in grams
    assert not any("die" in gram or "und" in gram for gram in grams)
    assert tokenize("Arzt") == ["_arzt", "arzt_"]


def test_a_compound_finds_its_code_through_shared_grams():
    """'Zahnarztpraxis' shares no word with 'Zahnarztpraxen', but its grams."""
    index = LexicalIndex(CATALOG)
    assert index.rank("Willkommen in unserer Zahnarztpraxis in Köln", 2)[0] == "86.23.0"
    assert index.rank("Ihre freie Kfz-Werkstatt für alle Marken", 1) == ["45.20.1"]


def test_a_text_sharing_nothing_with_the_catalog_ranks_nothing():
    assert LexicalIndex(CATALOG).rank("xyz qqq", 5) == []


def test_fusion_lifts_a_code_both_rankings_agree_on():
    vector = [("A", 0.9), ("B", 0.8), ("C", 0.7)]
    # B: 1/62 + 1/61 beats A's lone 1/61; C: 1/63 + 1/62 beats it too.
    fused = fuse(vector, ["B", "C"], CandidateConfig(mode="hybrid",
                                                      lexical_weight=1.0), 3)
    assert [code for code, _ in fused] == ["B", "C", "A"]
    assert dict(fused) == {"A": 0.9, "B": 0.8, "C": 0.7}


def test_fusion_keeps_the_vector_order_at_a_small_weight_and_adds_lexical_finds():
    vector = [("A", 0.9), ("B", 0.8)]
    fused = fuse(vector, ["Z", "Y"], CandidateConfig(mode="hybrid",
                                                      lexical_weight=0.2), 3)
    assert [code for code, _ in fused] == ["A", "B", "Z"]
    assert fused[2] == ("Z", 0.0)  # only the lexical side knew it


def test_the_default_config_is_stored_as_nothing():
    config = CandidateConfig()
    assert config.is_default and config.to_json() is None
    assert CandidateConfig.from_json(None) == config
    assert CandidateConfig.from_json("") == config
    assert config.vector_depth(10) == 10


def test_a_hybrid_config_round_trips_with_its_lexical_version():
    config = CandidateConfig(mode="hybrid", lexical_weight=0.1, detailed=10)
    stored = json.loads(config.to_json())
    assert stored["lexical"] == LEXICAL_VERSION and stored["lexical_weight"] == 0.1
    assert CandidateConfig.from_json(config.to_json()) == config
    assert config.vector_depth(20) == HYBRID_VECTOR_DEPTH
    vector_only = CandidateConfig(detailed=10).to_json()
    assert "lexical" not in vector_only and "lexical_weight" not in vector_only


def test_a_run_ranked_by_another_lexical_version_is_refused():
    stored = json.dumps({"mode": "hybrid", "lexical_weight": 0.2, "rrf_k": 60,
                         "detailed": 0, "lexical": "bm25-old"})
    with pytest.raises(ValueError, match="bm25-old"):
        CandidateConfig.from_json(stored)


@pytest.mark.parametrize("config, message", [
    (CandidateConfig(mode="bm25"), "is not one of"),
    (CandidateConfig(mode="hybrid", lexical_weight=0.0), "lexical weight"),
    (CandidateConfig(detailed=11), "between 0 and top_k"),
])
def test_invalid_configs_are_refused(config, message):
    with pytest.raises(ValueError, match=message):
        config.check(10)


def test_only_the_first_candidates_are_shown_in_full():
    codes = [code for code in leaves() if code.startswith("47.")][:4]
    candidates = [Candidate(code, "", 0.5) for code in codes]
    full = format_candidates(candidates)
    short = format_candidates(candidates, detailed=2)
    assert full.count("Umfasst:") >= 3
    blocks = short.split("\n\n")
    assert len(blocks) == 4
    assert all("\n" not in block for block in blocks[2:])
    assert blocks[:2] == full.split("\n\n")[:2]

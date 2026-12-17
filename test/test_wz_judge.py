#!/usr/bin/env python3
"""Unit tests for the WZ 2025 LLM judge — schema, prompt, parsing, confidence.

Offline: no Gemini call. Model responses are fixtures, so parsing and the
confidence arithmetic are checked as logic rather than as model behaviour.

Run:
    python -m pytest test/test_wz_judge.py -v
"""

import json
import os
import sys
from pathlib import Path

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import pytest  # noqa: E402

from enrichment.wz_classifier.index import Candidate  # noqa: E402
from enrichment.wz_classifier.judge import (  # noqa: E402
    CONFIDENCE_LEVELS,
    DOCUMENT_CHAR_LIMIT,
    MAX_SECONDARY_CODES,
    NO_CODE,
    PROMPT_PATH,
    Verdict,
    _shorten,
    build_prompt,
    combined_confidence,
    format_candidates,
    normalize_document,
    parse_verdict,
    response_schema,
)
from shared.wz_taxonomy import get_node  # noqa: E402

CANDIDATES = [
    Candidate("70.20.0", "Unternehmensberatung", 0.64),
    Candidate("69.20.1", "Praxen von Wirtschaftsprüferinnen", 0.61),
    Candidate("69.10.1", "Rechtsanwaltskanzleien und Notariate", 0.60),
    Candidate("82.20.0", "Call Centers", 0.58),
]


def _response(**overrides) -> str:
    """Build a well-formed model response with overrides applied.

    Args:
        **overrides: Fields replacing the defaults.

    Returns:
        The response as a JSON string.
    """
    payload = {
        "primary_code": "70.20.0",
        "primary_confidence": "hoch",
        "primary_evidence": "Wir beraten mittelständische Unternehmen bei Strategie",
        "reasoning": "Der Text nennt die Beratungstätigkeit ausdrücklich.",
        "secondary_codes": [],
        "language_mismatch": False,
    }
    payload.update(overrides)
    return json.dumps(payload, ensure_ascii=False)


# --------------------------------------------------------------------------
# Schema — constrained decoding is what keeps foreign codes out
# --------------------------------------------------------------------------

def test_schema_restricts_codes_to_the_candidates():
    """The model can only emit a retrieved code or the sentinel."""
    schema = response_schema(CANDIDATES)
    assert schema["properties"]["primary_code"]["enum"] == [
        "70.20.0", "69.20.1", "69.10.1", "82.20.0", NO_CODE,
    ]


def test_secondary_codes_cannot_be_the_sentinel():
    """"No code" is a decision about the primary, not an extra business area."""
    items = response_schema(CANDIDATES)["properties"]["secondary_codes"]["items"]
    assert NO_CODE not in items["properties"]["code"]["enum"]


def test_schema_caps_the_number_of_secondary_codes():
    """At most two additional business areas, per the spec."""
    array = response_schema(CANDIDATES)["properties"]["secondary_codes"]
    assert array["maxItems"] == MAX_SECONDARY_CODES == 3


def test_schema_requires_every_field():
    """A partial answer is not a valid answer."""
    schema = response_schema(CANDIDATES)
    assert set(schema["required"]) == set(schema["properties"])


def test_the_short_schema_asks_who_first_and_a_quote_per_secondary():
    """The order the model writes in: wer, the primary, then quoted secondaries.

    The WZ lab measured this shape (round lr1, role Q); the SDK keeps the
    property order, so the order is part of the prompt.
    """
    schema = response_schema(CANDIDATES, "short")
    assert list(schema["properties"]) == [
        "wer", "primary_code", "primary_evidence", "primary_confidence",
        "secondary_codes", "language_mismatch"]
    assert schema["required"] == list(schema["properties"])
    items = schema["properties"]["secondary_codes"]["items"]
    assert list(items["properties"]) == ["zitat", "code", "confidence"]
    assert items["required"] == ["zitat", "code", "confidence"]
    standard = response_schema(CANDIDATES)
    assert schema["properties"]["primary_code"] == standard["properties"]["primary_code"]
    assert schema["properties"]["secondary_codes"]["maxItems"] == MAX_SECONDARY_CODES


def test_unknown_schema_shapes_are_refused():
    with pytest.raises(ValueError, match="shape"):
        response_schema(CANDIDATES, "long")


def test_a_short_answer_parses_like_a_standard_one():
    """parse_verdict ignores wer and zitat."""
    raw = json.dumps({
        "wer": "Ein Beratungsunternehmen.", "primary_code": "70.20.0",
        "primary_evidence": "Wir beraten Unternehmen",
        "primary_confidence": "hoch",
        "secondary_codes": [{"zitat": "Lohnbuchhaltung", "code": "69.20.1",
                             "confidence": "mittel"}],
        "language_mismatch": False}, ensure_ascii=False)
    verdict = parse_verdict(raw, CANDIDATES)
    assert verdict.primary_code == "70.20.0"
    assert [s.code for s in verdict.secondary_codes] == ["69.20.1"]


# --------------------------------------------------------------------------
# Prompt
# --------------------------------------------------------------------------

def test_prompt_fills_every_placeholder():
    """No template placeholder survives into the rendered prompt."""
    prompt = build_prompt("Wir beraten Unternehmen.", CANDIDATES, "de")
    for placeholder in ("{candidates}", "{document}", "{language}",
                        "{candidate_count}"):
        assert placeholder not in prompt


def test_prompt_carries_document_candidates_and_language():
    """The three inputs the judge reasons over all reach it."""
    prompt = build_prompt("Wir beraten Unternehmen.", CANDIDATES, "nl")
    assert "Wir beraten Unternehmen." in prompt
    assert "70.20.0" in prompt
    assert "**nl**" in prompt


def test_prompt_biases_toward_assigning_a_code():
    """The instruction the eval stage's "unclassifiable" errors motivated."""
    prompt = build_prompt("x", CANDIDATES, "de")
    assert "IM ZWEIFEL EINEN CODE VERGEBEN" in prompt
    assert "Kleingartenverein" in prompt


def test_candidate_block_includes_the_exclusions():
    """Ausschlüsse are the judge's advantage over the retriever.

    They are deliberately kept OUT of the embedding text and deliberately put
    INTO the prompt: an embedding cannot represent "this is not us, see 69.10",
    a language model can.
    """
    block = format_candidates(CANDIDATES)
    assert "Umfasst NICHT:" in block
    assert get_node("70.20.0").excludes[:40] in block


def test_candidate_block_skips_unknown_codes():
    """A code absent from the catalog is dropped, not rendered half-formed."""
    block = format_candidates([Candidate("99.99.9", "nonsense", 0.5)])
    assert block == ""


def test_document_is_truncated_not_dropped():
    """A very long document is cut, and the prompt still renders."""
    prompt = build_prompt("Beratung. " * 5000, CANDIDATES, "de")
    assert "# KANDIDATEN" in prompt
    assert len(prompt) < 40000


# --------------------------------------------------------------------------
# Whitespace runs: the pilot's MAX_TOKENS loops
# --------------------------------------------------------------------------

APP_DIR = Path(__file__).resolve().parents[1]
SITE_FIXTURES = APP_DIR / "test" / "fixtures" / "sites"
TEMPLATE = (APP_DIR / PROMPT_PATH).read_text(encoding="utf-8")
#: What a pilot document looked like where the model looped: it copied the
#: tab run after "Info" into primary_evidence until max_output_tokens.
LOOPING = ("TITLE: Heizung Sanitär Krämer\nHOME: Ihr Fachbetrieb für Bäder. Info \n"
           + "\t" * 400 + "\n\n\n\n\n" + " " * 300 + "Kontakt     Telefon"
           + "  " + "0221 12345   \n\t\t\nImpressum: Krämer GmbH   ")


def _old_prompt(document: str) -> str:
    """The prompt as build_prompt rendered it before documents were normalised."""
    return (TEMPLATE
            .replace("{candidate_count}", str(len(CANDIDATES)))
            .replace("{language}", "de")
            .replace("{candidates}", format_candidates(CANDIDATES))
            .replace("{document}", _shorten(document, DOCUMENT_CHAR_LIMIT)))


def _fixture_document(name: str) -> str:
    """A pilot-like document: a site fixture through the real extractor."""
    from enrichment.site_extractor.assemble import assemble_document
    from enrichment.site_extractor.content import extract_main_text
    from enrichment.site_extractor.parse import parse_structure

    html = (SITE_FIXTURES / name).read_text(encoding="utf-8")
    url = "https://www.example.de/"
    impressum = ("Müller Elektrotechnik GmbH\nMusterstraße 1\n50667 Köln\n"
                 "Telefon: 0221 123456\nGeschäftsführer: Max Müller\n"
                 "Amtsgericht Köln HRB 12345")
    doc = assemble_document("www.example.de", url, parse_structure(html),
                            extract_main_text(html, url), {"impressum": impressum})
    return doc.assembled_text


def test_whitespace_runs_never_reach_the_prompt():
    prompt = build_prompt(LOOPING, CANDIDATES, "de")
    document = normalize_document(LOOPING)
    assert document == ("TITLE: Heizung Sanitär Krämer\nHOME: Ihr Fachbetrieb für "
                        "Bäder. Info\n\n Kontakt Telefon 0221 12345\n\nImpressum: "
                        "Krämer GmbH")
    assert document in prompt
    assert "\t" not in prompt and "  " not in prompt
    assert " " not in prompt and "Info \n" not in prompt
    start = prompt.index("TITLE: Heizung")
    assert "  " not in prompt[start:start + len(document)]


def test_whitespace_is_collapsed_before_the_character_limit():
    """20,000 tabs no longer push the business text out of the 12,000 chars."""
    document = "Start" + "\t" * 20_000 + "Elektroinstallation in Köln"
    assert "Elektroinstallation" not in _old_prompt(document)
    assert "Start Elektroinstallation in Köln" in build_prompt(document, CANDIDATES)


def test_only_runs_and_line_ends_change():
    """Single tabs and NBSPs, leading spaces and line breaks stay as they are."""
    text = "a\tb c\n  d\r\n\r\n\r\n\r\ne  \r\nf"
    assert normalize_document(text) == "a\tb c\n d\r\n\r\ne\r\nf"
    assert normalize_document("Zeile 1\n\n\nZeile 2\n\n") == "Zeile 1\n\nZeile 2\n\n"
    assert normalize_document("Ende   ") == "Ende"
    assert normalize_document("") == ""


@pytest.mark.parametrize("name", [
    "normal_gmbh.html", "anchor_nav_onepager.html", "divi_js_nav.html",
    "blog_false_positive.html", "onepager_no_targets.html", "parked_domain.html",
])
def test_ordinary_documents_render_exactly_as_before(name):
    document = _fixture_document(name)
    assert normalize_document(document) == document
    assert build_prompt(document, CANDIDATES, "de") == _old_prompt(document)


@pytest.mark.parametrize("document", [
    "TITLE: Bäckerei Größe\nMETA: Frische Brötchen täglich ab 6 Uhr.\n"
    "HOME: Brot, Brötchen & Kuchen aus eigener Backstube – seit 1952.\n\n"
    "LEISTUNGEN:\n- Torten auf Bestellung\n- Partyservice ab 20 Personen\n"
    "IMPRESSUM: Größe GmbH, Hauptstr. 5, 50667 Köln",
    "TITLE: Kanzlei Dr. Weiß\nHOME: Arbeitsrecht für Arbeitgeber.\tTermine "
    "nach Vereinbarung, Preise ab 150 €.",
    "Beratung. " * 2000,
])
def test_ordinary_synthetic_documents_render_exactly_as_before(document):
    assert build_prompt(document, CANDIDATES, "de") == _old_prompt(document)


# --------------------------------------------------------------------------
# Parsing
# --------------------------------------------------------------------------

def test_parses_a_well_formed_verdict():
    """The happy path fills every field and recovers the retriever rank."""
    verdict = parse_verdict(_response(), CANDIDATES)
    assert verdict.primary_code == "70.20.0"
    assert verdict.primary_confidence == "hoch"
    assert verdict.retriever_rank == 1
    assert verdict.assigned
    assert verdict.all_codes() == ("70.20.0",)


def test_parses_json_wrapped_in_a_code_fence():
    """Models add fences even under a JSON mime type; that is not an error."""
    verdict = parse_verdict(f"```json\n{_response()}\n```", CANDIDATES)
    assert verdict.primary_code == "70.20.0"


def test_no_code_sentinel_yields_no_assignment():
    """KEINER is an answer, not a code."""
    verdict = parse_verdict(_response(primary_code=NO_CODE), CANDIDATES)
    assert verdict.primary_code == ""
    assert not verdict.assigned
    assert verdict.all_codes() == ()
    assert verdict.confidence == 0.0


def test_off_list_code_is_rejected():
    """A code outside the candidates is dropped rather than stored.

    Constrained decoding should prevent this; the check is what keeps a
    hallucinated or retired code out of the pilot table if it does not.
    """
    verdict = parse_verdict(_response(primary_code="01.11.0"), CANDIDATES)
    assert verdict.primary_code == ""


def test_unparseable_output_yields_an_empty_verdict():
    """One bad response must not abort a whole pilot run."""
    for text in ("", "not json at all", "{broken"):
        verdict = parse_verdict(text, CANDIDATES)
        assert not verdict.assigned
        assert verdict.confidence == 0.0


def test_a_response_without_text_is_a_parse_error_not_a_crash():
    """MAX_TOKENS with thinking can return ``text=None``; it was still billed.

    It used to raise TypeError on ``len(None)``. Now it is a parse error that
    keeps the finish reason, so the caller records an error result and
    counts the tokens.
    """
    verdict = parse_verdict(None, CANDIDATES, finish_reason="MAX_TOKENS")
    assert verdict.parse_error == "no response text, finish_reason MAX_TOKENS"
    assert verdict.finish_reason == "MAX_TOKENS"
    assert not verdict.assigned and not verdict.refused
    cut = parse_verdict('{"primary_code": "70.2', CANDIDATES,
                        finish_reason="MAX_TOKENS")
    assert cut.parse_error.startswith("unparseable response (")
    assert cut.parse_error.endswith("finish_reason MAX_TOKENS")


def test_a_complete_answer_keeps_its_finish_reason():
    verdict = parse_verdict(_response(), CANDIDATES, finish_reason="STOP")
    assert verdict.assigned and verdict.finish_reason == "STOP"
    assert not verdict.parse_error


def test_a_secondary_code_named_twice_is_kept_once():
    """The storage layer rejects a verdict that carries one code twice."""
    verdict = parse_verdict(_response(secondary_codes=[
        {"code": "69.20.1", "confidence": "mittel"},
        {"code": "69.20.1", "confidence": "hoch"},
    ]), CANDIDATES)
    assert [s.code for s in verdict.secondary_codes] == ["69.20.1"]
    assert verdict.secondary_codes[0].confidence == "mittel"


def test_secondary_codes_are_filtered_and_capped():
    """Off-list entries, duplicates of the primary, and overflow are dropped."""
    candidates = [*CANDIDATES, Candidate("73.11.0", "Werbeagenturen", 0.55)]
    verdict = parse_verdict(_response(secondary_codes=[
        {"code": "69.20.1", "confidence": "mittel"},
        {"code": "70.20.0", "confidence": "hoch"},     # duplicate of primary
        {"code": "01.11.0", "confidence": "hoch"},     # not a candidate
        {"code": "69.10.1", "confidence": "niedrig"},
        {"code": "82.20.0", "confidence": "niedrig"},
        {"code": "73.11.0", "confidence": "niedrig"},  # over the cap of three
    ]), candidates)
    assert [s.code for s in verdict.secondary_codes] == [
        "69.20.1", "69.10.1", "82.20.0"]
    assert verdict.all_codes() == ("70.20.0", "69.20.1", "69.10.1", "82.20.0")


def test_unknown_confidence_label_falls_back_to_lowest():
    """An invented level is treated as weak, never as strong."""
    verdict = parse_verdict(_response(primary_confidence="sehr sicher"),
                            CANDIDATES)
    assert verdict.primary_confidence == "niedrig"


@pytest.mark.parametrize("level", CONFIDENCE_LEVELS)
def test_every_declared_level_round_trips(level):
    """The levels the schema offers are the levels the parser accepts."""
    verdict = parse_verdict(_response(primary_confidence=level), CANDIDATES)
    assert verdict.primary_confidence == level


# --------------------------------------------------------------------------
# Combined confidence
# --------------------------------------------------------------------------

def _verdict(**overrides) -> Verdict:
    """Build a verdict for confidence arithmetic.

    Args:
        **overrides: Fields replacing the defaults.

    Returns:
        The verdict, with ``confidence`` left for the caller to compute.
    """
    base = dict(primary_code="70.20.0", primary_confidence="hoch",
                evidence="x" * 40, retriever_rank=1)
    base.update(overrides)
    return Verdict(**base)


def test_confidence_rises_with_the_model_level():
    """The judge's own assessment is the base of the score."""
    scores = [combined_confidence(_verdict(primary_confidence=level))
              for level in CONFIDENCE_LEVELS]
    assert scores == sorted(scores)


def test_confidence_rewards_agreement_with_the_retriever():
    """Two independent methods picking the same code is a real signal."""
    assert combined_confidence(_verdict(retriever_rank=1)) > \
        combined_confidence(_verdict(retriever_rank=2))


def test_confidence_penalises_overruling_the_retriever():
    """A judge reaching far down the candidate list is worth flagging."""
    assert combined_confidence(_verdict(retriever_rank=9)) < \
        combined_confidence(_verdict(retriever_rank=2))


def test_confidence_rewards_quoted_evidence():
    """A decision backed by the text beats one backed by a prior."""
    assert combined_confidence(_verdict(evidence="x" * 40)) > \
        combined_confidence(_verdict(evidence=""))


def test_foreign_language_caps_confidence():
    """A non-German site may not describe a German company at all."""
    assert combined_confidence(
        _verdict(language_mismatch=True)) <= 0.5


def test_confidence_never_reaches_certainty():
    """No automated verdict earns 1.0.

    Every signal agreeing means very likely, not certain — one website, 983
    leaves, and no ground truth. Reporting 1.0 would invite a downstream
    "accept only certain" rule that nothing here can satisfy.
    """
    best = combined_confidence(_verdict())
    assert best < 1.0
    assert best == pytest.approx(0.95)


def test_confidence_is_zero_without_a_code():
    """No assignment, no confidence."""
    assert combined_confidence(_verdict(primary_code="")) == 0.0


def test_confidence_stays_in_range():
    """The score is a probability-shaped number, whatever the inputs."""
    for rank in (None, 1, 2, 5, 50):
        for level in CONFIDENCE_LEVELS:
            for evidence in ("", "x" * 200):
                score = combined_confidence(_verdict(
                    retriever_rank=rank, primary_confidence=level,
                    evidence=evidence))
                assert 0.0 <= score <= 1.0

#!/usr/bin/env python3
"""Unit tests for the WZ 2025 retriever — descriptions, embeddings, index.

Offline: no Gemini call is made. The index tests run on fixture vectors so
top-K ranking is checked as arithmetic, not as a property of the API.

Run:
    python -m pytest test/test_wz_retriever.py -v
"""

import json
import os
import sys
from types import SimpleNamespace

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import numpy as np  # noqa: E402
import pytest  # noqa: E402

from enrichment.wz_classifier.descriptions import (  # noqa: E402
    _KEYWORD_SEPARATOR,
    DescriptionConfig,
    build_all,
    build_document,
)
from enrichment.wz_classifier.embeddings import (  # noqa: E402
    EmbeddingConfig,
    EmbeddingUsage,
    GeminiEmbedder,
    _l2_normalise,
    price_per_1m_tokens,
    resolve_api_key,
    with_dimensionality,
)
from enrichment.wz_classifier.probe import (  # noqa: E402
    ProbeResult,
    load_probes,
    recall_at,
)
from enrichment.wz_classifier.index import (  # noqa: E402
    INDEX_PATH,
    SNIPPETS_PER_CODE,
    WZIndex,
    load_index,
    load_snippet_texts,
    save_index,
)
from shared.app_config import AppConfig  # noqa: E402
from shared.wz_taxonomy import (  # noqa: E402
    WZ_VERSION,
    get_node,
    is_leaf,
    keywords,
    leaves,
)


# --------------------------------------------------------------------------
# Descriptions
# --------------------------------------------------------------------------

def test_document_starts_with_the_official_title():
    """The code's own name is the first line, always."""
    assert build_document("70.20.0").startswith("Unternehmensberatung\n")


def test_document_carries_context_and_keywords():
    """Breadcrumb and Stichwörter both make it into the text."""
    text = build_document("82.20.0")
    assert "Bereich:" in text
    assert "Typische Tätigkeiten und Stichwörter:" in text
    assert "Call Center" in text


def test_document_omits_exclusions():
    """Ausschlüsse never reach the embedding text.

    70.20.0's exclusions are a paragraph about lawyers and auditors; embedding
    them would pull the vector toward the codes the sentence rules out.
    """
    node = get_node("70.20.0")
    text = build_document("70.20.0")
    assert node.excludes
    assert "siehe 69.10" not in text
    assert node.excludes not in text


def test_context_drops_passthrough_repeats():
    """70.2 → 70.20 → 70.20.0 all say "Unternehmensberatung" — it appears once."""
    context = [line for line in build_document("70.20.0").split("\n")
               if line.startswith("Bereich:")][0]
    assert context.count("Unternehmensberatung") <= 1


def test_keyword_cap_is_honoured():
    """The 1144-keyword code does not flood its own document."""
    config = DescriptionConfig(max_keywords=5)
    text = build_document("46.14.9", config)
    keyword_line = [ln for ln in text.split("\n") if ln.startswith("Typische")][0]
    listed = keyword_line.split(": ", 1)[1].split(_KEYWORD_SEPARATOR)
    assert len(listed) == 5


def test_keywords_are_joined_on_a_separator_they_never_contain():
    """Commas live inside the Stichwörter themselves, so they cannot join them.

    28 804 of the 36 184 official search words contain a comma
    ("Abbauhämmer (handgeführte Druckluftwerkzeuge), Handelsvermittlung"). A
    comma-joined list silently reads as twice as many, truncated items.
    """
    assert "," not in _KEYWORD_SEPARATOR
    for code in ("46.14.9", "70.20.0", "82.20.0"):
        for word in keywords(code)[:DescriptionConfig().max_keywords]:
            assert _KEYWORD_SEPARATOR not in word


def test_char_budget_is_enforced():
    """No document exceeds the configured ceiling."""
    config = DescriptionConfig(char_budget=800)
    for code in ("70.20.0", "46.14.9", "82.20.0"):
        assert len(build_document(code, config)) <= config.char_budget


def test_budget_sacrifices_keywords_before_the_definition():
    """A tight budget eats the synonym list, not the Erläuterung."""
    tight = build_document("70.20.0", DescriptionConfig(char_budget=900))
    assert "Unternehmensberatung" in tight
    assert "Diese Unterklasse umfasst" in tight
    assert "Typische Tätigkeiten und Stichwörter:" not in tight


def test_title_survives_an_impossible_budget():
    """Below any sane ceiling the code still carries its own name."""
    text = build_document("70.20.0", DescriptionConfig(char_budget=5))
    assert text == "Unternehmensberatung"


def test_toggles_remove_their_sections():
    """`include_context` / `include_keywords` are real switches."""
    plain = build_document("82.20.0", DescriptionConfig(
        include_context=False, include_keywords=False))
    assert "Bereich:" not in plain
    assert "Typische Tätigkeiten" not in plain


def test_build_all_covers_every_leaf_with_text():
    """All 983 Unterklassen get a non-empty document."""
    documents = build_all()
    assert set(documents) == set(leaves())
    assert all(text.strip() for text in documents.values())


def test_unknown_code_yields_no_document():
    """A code outside WZ 2025 produces "" rather than a stub."""
    assert build_document("99.99.9") == ""
    assert build_document("") == ""


# --------------------------------------------------------------------------
# Embedding config / normalisation
# --------------------------------------------------------------------------

def test_space_key_covers_geometry_and_ignores_throughput():
    """Model, width and task types define the space; batch size does not."""
    base = EmbeddingConfig()
    assert base.space_key() == EmbeddingConfig(batch_size=999).space_key()
    assert base.space_key() != with_dimensionality(base, 768).space_key()
    assert base.space_key() != EmbeddingConfig(
        model="gemini-embedding-2").space_key()
    assert base.space_key() != EmbeddingConfig(
        query_task_type="SEMANTIC_SIMILARITY").space_key()


def test_l2_normalise_makes_rows_unit_length():
    """Normalising is what turns the dot product into a cosine."""
    matrix = np.array([[3.0, 4.0], [1.0, 0.0]], dtype=np.float32)
    unit = _l2_normalise(matrix)
    assert np.allclose(np.linalg.norm(unit, axis=1), 1.0)
    assert np.allclose(unit[0], [0.6, 0.8])


def test_l2_normalise_leaves_zero_rows_alone():
    """An all-zero vector stays zero instead of becoming NaN."""
    unit = _l2_normalise(np.zeros((1, 4), dtype=np.float32))
    assert not np.isnan(unit).any()
    assert np.allclose(unit, 0.0)


def test_usage_cost_uses_the_model_price():
    """Cost accounting is per model, 0 for an unpriced one."""
    usage = EmbeddingUsage(calls=1, texts=2, characters=4_000_000)
    assert usage.estimated_tokens() == 1_000_000
    assert usage.estimated_cost_usd("gemini-embedding-001") == pytest.approx(0.15)
    assert usage.estimated_cost_usd("gemini-embedding-2") == pytest.approx(0.20)
    assert usage.estimated_cost_usd("something-else") == 0.0
    assert price_per_1m_tokens("gemini-embedding-001") == pytest.approx(0.15)
    assert price_per_1m_tokens("something-else") == 0.0


@pytest.mark.parametrize(("entries", "key"), [
    ([{"provider": "openai", "api_key": "sk-x"}, {"api_key": " first "},
      {"api_key": "second"}], "first"),
    ([{"api_key": ""}, {"api_key": "first"}], "first"),
    ([{"provider": "claude", "api_key": "sk-ant-x"}], ""),
    ([], ""),
])
def test_the_api_key_is_the_one_of_the_first_gemini_entry(entries, key):
    config = SimpleNamespace(settings=AppConfig.model_validate({"llm": {"entries": entries}}))
    assert resolve_api_key(config) == key


def test_embedder_sends_through_an_injected_client():
    """A batch run shares one client; a test passes a fake. No key needed."""
    sent = []

    class _Models:
        def embed_content(self, *, model, contents, config=None):
            sent.append((model, list(contents)))

            class _Vector:
                def __init__(self, values):
                    self.values = values

            class _Response:
                embeddings = [_Vector([3.0, 4.0]) for _ in contents]

            return _Response()

    class _Client:
        models = _Models()

    embedder = GeminiEmbedder("", EmbeddingConfig(), client=_Client())
    vectors = embedder.embed_queries(["Bäckerei", "Elektriker"])
    assert sent == [("gemini-embedding-001", ["Bäckerei", "Elektriker"])]
    assert np.allclose(vectors, [[0.6, 0.8], [0.6, 0.8]])
    assert (embedder.usage.calls, embedder.usage.texts) == (1, 2)
    with pytest.raises(ValueError):
        GeminiEmbedder("")


# --------------------------------------------------------------------------
# Index — fixture vectors, deterministic ranking
# --------------------------------------------------------------------------

def _fixture_index(space_key: str = "test-model/3/A+B") -> WZIndex:
    """Build a tiny hand-made index with known geometry.

    Three codes on three axes plus one deliberately close to the first, so
    ranking has an unambiguous right answer.

    Args:
        space_key: Space identity to stamp on the index.

    Returns:
        A four-code index of unit vectors.
    """
    matrix = _l2_normalise(np.array([
        [1.0, 0.0, 0.0],   # 70.20.0
        [0.0, 1.0, 0.0],   # 82.20.0
        [0.0, 0.0, 1.0],   # 66.22.1
        [0.9, 0.1, 0.0],   # 66.19.2 — near the first
    ], dtype=np.float32))
    codes = np.array(["70.20.0", "82.20.0", "66.22.1", "66.19.2"], dtype="U8")
    return WZIndex(codes, matrix, space_key, "2026-08-23T00:00:00+00:00",
                   WZ_VERSION)


def test_search_ranks_by_cosine_similarity():
    """Nearest vector first, then the deliberately close one."""
    hits = _fixture_index().search(np.array([1.0, 0.0, 0.0]), top_k=3)
    assert [hit.code for hit in hits] == ["70.20.0", "66.19.2", "82.20.0"]
    assert hits[0].score == pytest.approx(1.0)
    assert hits[0].score > hits[1].score > hits[2].score


def test_search_is_deterministic():
    """The same query returns the same ranking every time."""
    index = _fixture_index()
    query = np.array([0.4, 0.7, 0.2])
    first = [(h.code, round(h.score, 6)) for h in index.search(query, top_k=4)]
    for _ in range(5):
        assert [(h.code, round(h.score, 6))
                for h in index.search(query, top_k=4)] == first


def test_search_caps_at_the_index_size():
    """Asking for more candidates than exist returns what exists."""
    assert len(_fixture_index().search(np.array([1.0, 0.0, 0.0]), top_k=99)) == 4


def test_search_attaches_official_titles():
    """Candidates carry the German title the judge prompt needs."""
    hits = _fixture_index().search(np.array([0.0, 1.0, 0.0]), top_k=1)
    assert hits[0].code == "82.20.0"
    assert hits[0].title == "Call Centers"


def test_search_rejects_a_query_of_the_wrong_width():
    """A 1536-dim query against a 3072-dim index is a bug, not a warning."""
    with pytest.raises(ValueError, match="dimensions"):
        _fixture_index().search(np.array([1.0, 0.0]), top_k=1)


def test_assert_compatible_rejects_a_foreign_vector_space():
    """Querying an index with another model's vectors must fail loudly.

    Cosine between two embedding spaces is well-formed and meaningless — the
    one failure mode that produces confident wrong answers silently.
    """
    index = _fixture_index(space_key=EmbeddingConfig().space_key())
    index.assert_compatible(EmbeddingConfig())
    with pytest.raises(ValueError, match="embedding space mismatch"):
        index.assert_compatible(EmbeddingConfig(model="gemini-embedding-2"))
    with pytest.raises(ValueError, match="embedding space mismatch"):
        index.assert_compatible(with_dimensionality(EmbeddingConfig(), 768))


def test_index_rejects_mismatched_codes_and_vectors():
    """Silently misaligning codes and rows would poison every result."""
    with pytest.raises(ValueError, match="codes but"):
        WZIndex(np.array(["70.20.0"], dtype="U8"),
                np.zeros((2, 3), dtype=np.float32), "k", "t", WZ_VERSION)


def test_index_rejects_a_foreign_classification():
    """An index built for another WZ edition is refused on load."""
    with pytest.raises(ValueError, match="WZ 2008"):
        WZIndex(np.array(["70.20.0"], dtype="U8"),
                np.zeros((1, 3), dtype=np.float32), "k", "t", "WZ 2008")


def test_save_load_round_trip(tmp_path):
    """Vectors and provenance survive a write/read cycle unchanged."""
    config = EmbeddingConfig()
    codes = ["70.20.0", "82.20.0"]
    matrix = _l2_normalise(np.array([[1.0, 2.0, 3.0], [3.0, 2.0, 1.0]],
                                    dtype=np.float32))
    target = tmp_path / "wz_index.npz"
    save_index(target, codes, matrix, config)

    loaded = load_index(target)
    assert list(loaded.codes) == codes
    assert np.allclose(loaded.matrix, matrix)
    assert loaded.space_key == config.space_key()
    assert loaded.wz_version == WZ_VERSION
    loaded.assert_compatible(config)


def _snippet_index() -> WZIndex:
    """Two codes; the second code's snippet sits right on the query axis.

    The official vectors favour 70.20.0 for the query ``[1, 0, 0]``; the
    snippets favour 82.20.0, so the mixed score must flip the order.
    """
    matrix = _l2_normalise(np.array([[1.0, 0.2, 0.0], [0.6, 1.0, 0.0]],
                                    dtype=np.float32))
    snippets = np.array([
        [[0.0, 1.0, 0.0], [0.0, 0.0, 1.0]],     # 70.20.0: nothing like the query
        [[1.0, 0.0, 0.0], [0.0, 1.0, 0.0]],     # 82.20.0: one snippet is the query
    ], dtype=np.float32)
    codes = np.array(["70.20.0", "82.20.0"], dtype="U8")
    return WZIndex(codes, matrix, "k", "t", WZ_VERSION, snippets=snippets)


def test_search_mixes_the_official_vector_with_the_best_snippet():
    """Score = 0.5 × official cosine + 0.5 × best snippet cosine."""
    index = _snippet_index()
    query = np.array([1.0, 0.0, 0.0], dtype=np.float32)
    hits = index.search(query, top_k=2)
    assert [hit.code for hit in hits] == ["82.20.0", "70.20.0"]
    official = index.matrix @ query
    assert hits[0].score == pytest.approx(0.5 * official[1] + 0.5 * 1.0)
    assert hits[1].score == pytest.approx(0.5 * official[0] + 0.5 * 0.0)


def test_an_index_without_snippets_keeps_the_plain_cosine():
    """Old index files still rank by the official description alone."""
    plain = _snippet_index()
    plain.snippets = None
    hits = plain.search(np.array([1.0, 0.0, 0.0]), top_k=2)
    assert [hit.code for hit in hits] == ["70.20.0", "82.20.0"]


def test_index_rejects_snippets_that_do_not_fit():
    """Snippet rows must align with the codes and share the width."""
    codes = np.array(["70.20.0"], dtype="U8")
    matrix = np.zeros((1, 3), dtype=np.float32)
    with pytest.raises(ValueError, match="snippets"):
        WZIndex(codes, matrix, "k", "t", WZ_VERSION,
                snippets=np.zeros((2, 4, 3), dtype=np.float32))
    with pytest.raises(ValueError, match="snippets"):
        WZIndex(codes, matrix, "k", "t", WZ_VERSION,
                snippets=np.zeros((1, 4, 5), dtype=np.float32))


def test_save_load_round_trip_with_snippets(tmp_path):
    """Snippet vectors and the kept build time survive a write/read cycle."""
    index = _snippet_index()
    target = tmp_path / "wz_index.npz"
    save_index(target, list(index.codes), index.matrix, EmbeddingConfig(),
               snippets=index.snippets, built_at="2026-08-22T00:00:00+00:00")
    loaded = load_index(target)
    assert np.array_equal(loaded.snippets, index.snippets)
    assert loaded.built_at == "2026-08-22T00:00:00+00:00"


def test_the_shipped_index_carries_the_shipped_snippets():
    """Every code has its snippets, in the file the index was built from."""
    index = load_index(os.path.join(os.path.dirname(__file__), "..", INDEX_PATH))
    assert index.snippets is not None
    assert index.snippets.shape == (len(index.codes), SNIPPETS_PER_CODE,
                                    index.matrix.shape[1])
    texts = load_snippet_texts([str(code) for code in index.codes])
    assert len(texts) == len(index.codes) * SNIPPETS_PER_CODE
    assert all(text.strip() for text in texts)


def test_load_index_says_how_to_build_it(tmp_path):
    """A missing index points at the build command rather than a stack trace."""
    with pytest.raises(FileNotFoundError, match="--build"):
        load_index(tmp_path / "absent.npz")


# --------------------------------------------------------------------------
# Retrieval probe fixture
#
# The live run (`python -m enrichment.wz_classifier.probe`) needs an API key
# and costs money, so it is not a test. What IS tested offline is that the
# fixture is well-formed — a probe expecting a code that no longer exists would
# quietly depress the recall number instead of failing.
# --------------------------------------------------------------------------

def test_probe_fixture_is_well_formed():
    """Every probe names an id, a group, a text and at least one code."""
    probes = load_probes()
    assert len(probes) >= 50
    ids = [probe["id"] for probe in probes]
    assert len(set(ids)) == len(ids), "probe ids must be unique"
    for probe in probes:
        assert probe["text"].strip()
        assert probe["group"] in {"pilot", "trade", "longtail"}
        assert probe["expected"]


def test_probe_fixture_expects_only_live_wz2025_leaves():
    """Expected codes are current WZ 2025 Unterklassen, not retired ones."""
    for probe in load_probes():
        for code in probe["expected"]:
            assert is_leaf(code), f"{probe['id']} expects non-leaf {code}"


def test_load_probes_rejects_a_foreign_classification(tmp_path):
    """A fixture built against another WZ edition is refused."""
    path = tmp_path / "probes.json"
    path.write_text(json.dumps({"wz_version": "WZ 2008", "probes": []}),
                    encoding="utf-8")
    with pytest.raises(ValueError, match="WZ 2008"):
        load_probes(path)


def test_recall_at_counts_ranks_inclusively():
    """recall@k counts a hit at any rank up to and including k."""
    results = [
        ProbeResult("a", "pilot", ("70.20.0",), 1, "70.20.0", "t", 0.7),
        ProbeResult("b", "pilot", ("82.20.0",), 4, "x", "t", 0.6),
        ProbeResult("c", "pilot", ("66.22.1",), None, "y", "t", 0.5),
    ]
    assert recall_at(results, 1) == pytest.approx(1 / 3)
    assert recall_at(results, 4) == pytest.approx(2 / 3)
    assert recall_at(results, 10) == pytest.approx(2 / 3)
    assert recall_at([], 1) == 0.0

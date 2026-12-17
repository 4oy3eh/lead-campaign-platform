#!/usr/bin/env python3
"""Unit tests for the stratified sampler.

Offline and synthetic: the corpus is built in memory, so the properties under
test are the ones that make a sample trustworthy — the same seed gives the same
documents, rare strata are actually reached, and the weights add back up to the
corpus they were drawn from.
"""

from __future__ import annotations

import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from enrichment.site_extractor.models import CompactSiteDoc  # noqa: E402
from eval.sampler import (  # noqa: E402
    SPLIT_HOLDOUT,
    clip,
    junk_border,
    language_bucket,
    score_bucket,
    stratify,
    stratum_key,
    stratum_sizes,
)


def make_doc(
    website: str,
    score: int = 50,
    status: str = "ok",
    language: str = "de",
    text: str = "",
) -> CompactSiteDoc:
    """Build a cache document with just the fields the sampler reads.

    Args:
        website: Cache key.
        score: Signal score.
        status: Extractor status.
        language: Detected language.
        text: Assembled text; defaults to *score* filler words.

    Returns:
        The document.
    """
    return CompactSiteDoc(
        website=website,
        assembled_text=text or " ".join(f"wort{i}" for i in range(score)),
        signal_score=score,
        status=status,
        language=language,
        fetch_method="http",
    )


# A document made of parked-domain vocabulary: the detector's evidence has to
# *characterise* it, so a corpus of filler words with status="junk" pinned on it
# would not be junk at all — the sampler replays the verdict rather than
# believing the stored column.
PARKED_TEXT = "Diese Domain steht zum Verkauf\nDomain parking\nBuy this domain"


def corpus(size: int = 400) -> list[CompactSiteDoc]:
    """Build a corpus with realistic class imbalance.

    Args:
        size: Number of documents.

    Returns:
        Documents, of which a handful are junk and a handful are dead.
    """
    docs = [make_doc(f"real{i}.de", score=100 + i) for i in range(size - 12)]
    docs += [make_doc(f"thin{i}.de", score=7 + i) for i in range(6)]
    docs += [
        make_doc(f"junk{i}.de", score=20, status="junk", text=PARKED_TEXT)
        for i in range(4)
    ]
    docs += [
        make_doc(f"dead{i}.de", score=0, status="dead", text=" ") for i in range(2)
    ]
    return docs


def test_score_buckets_cover_the_boundary_zone():
    """The 5-20 band exists and is where the empty/ok argument lives."""
    assert score_bucket(0) == "s0"
    assert score_bucket(4) == "s1-4"
    assert score_bucket(5) == "s5-20"
    assert score_bucket(20) == "s5-20"
    assert score_bucket(21) == "s21-100"
    assert score_bucket(10_000) == "s501+"


def test_language_buckets_keep_german_and_english_apart():
    """Everything that is neither German nor English shares one bucket."""
    assert language_bucket("de") == "de"
    assert language_bucket("EN") == "en"
    assert language_bucket("nl") == "other"
    assert language_bucket("") == "none"


def test_junk_border_flags_a_document_near_the_dominance_threshold():
    """A document with some, but not dominant, junk vocabulary is a border case."""
    borderline = "Seite im Aufbau\n" + "\n".join(
        f"Wir bauen Ladeinfrastruktur in Halle {i}" for i in range(8)
    )
    assert junk_border(borderline) is True
    assert (
        junk_border("Elektrotechnik, Photovoltaik und Wallboxen in Dortmund") is False
    )


def test_stratum_key_splits_status_score_and_edge():
    """The stratum is the three axes that decide a document's fate."""
    doc = make_doc("a.de", score=9)
    assert stratum_key(doc) == "ok|s5-20|clear"


def test_stratum_ignores_a_stale_stored_status():
    """A third of the real cache is stored under verdicts the code has dropped.

    Stratifying on the column would spend the reading budget on decisions
    nothing makes any more — and leave today's junk diluted in the ok strata.
    """
    stale_junk = make_doc("rossmann-filiale.de", score=300, status="junk")
    assert stratum_key(stale_junk).startswith("ok|")

    stale_ok = make_doc("parked.de", score=8, status="ok", text=PARKED_TEXT)
    assert stratum_key(stale_ok).startswith("junk|")


def test_same_seed_gives_the_same_sample():
    """Reproducibility: a run is comparable with the last one or it is noise."""
    docs = corpus()
    first = [item.website for item in stratify(docs, 40, seed=7)]
    second = [item.website for item in stratify(docs, 40, seed=7)]
    assert first == second


def test_a_different_seed_gives_a_different_sample():
    """The seed actually seeds something."""
    docs = corpus()
    first = [item.website for item in stratify(docs, 40, seed=7)]
    other = [item.website for item in stratify(docs, 40, seed=8)]
    assert first != other


def test_rare_strata_are_reached():
    """Junk is 1 % of this corpus; a random draw of 40 would usually miss it."""
    items = stratify(corpus(), 40, seed=3)
    assert any(item.stratum.startswith("junk") for item in items)
    assert any(item.stratum.startswith("dead") for item in items)


def test_weights_reconstruct_the_corpus():
    """Weighted counts add up to the corpus, which is what makes them priors."""
    docs = corpus()
    items = stratify(docs, 60, seed=11)
    assert round(sum(item.weight for item in items)) == len(docs)


def test_weights_undo_the_oversampling_of_junk():
    """An oversampled junk document stands for fewer corpus documents."""
    docs = corpus()
    items = stratify(docs, 60, seed=11)
    junk = [item for item in items if item.stratum.startswith("junk")]
    real = [item for item in items if item.stratum.startswith("ok")]
    assert junk and real
    assert max(item.weight for item in junk) < max(item.weight for item in real)


def test_holdout_share_is_respected():
    """Roughly the requested share is held out, and both splits are non-empty."""
    items = stratify(corpus(), 50, seed=5, holdout_share=0.4)
    held = [item for item in items if item.split == SPLIT_HOLDOUT]
    assert 18 <= len(held) <= 22
    assert len(held) < len(items)


def test_the_sample_is_blind():
    """A sample item carries no machine verdict for the annotator to copy."""
    item = stratify(corpus(), 5, seed=1)[0]
    assert not hasattr(item, "status")
    assert not hasattr(item, "signal_score")


def test_sampling_more_than_the_corpus_returns_everything_once():
    """A worklist longer than the cache is a smaller worklist, not a repeat."""
    docs = corpus(30)
    items = stratify(docs, 500, seed=1)
    assert len(items) == len(docs)
    assert len({item.website for item in items}) == len(docs)


def test_stratum_sizes_counts_the_corpus():
    """The corpus census and the sample agree on which strata exist."""
    docs = corpus()
    sizes = stratum_sizes(docs)
    assert sum(sizes.values()) == len(docs)
    assert set(item.stratum for item in stratify(docs, 60, seed=2)) <= set(sizes)


def test_clip_marks_a_truncated_document():
    """Both readers must see the same text, and know when it was cut."""
    text = "wort " * 2000
    clipped = clip(text, 100)
    assert len(clipped) < 200
    assert clipped.endswith("truncated for labelling ...]")
    assert clip("short", 100) == "short"

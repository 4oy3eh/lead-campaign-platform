"""How well the privacy filter finds personal data in the synthetic fixture.

Every marked person, email, phone and IBAN of ``test/fixtures/pii_de`` must
be replaced, at the recall set in ``RECALL``; text
that must stay (firm, street, city, product) may be hit in at most 5 % of its
spans, and the firm's own name never. The firm's own name is passed as
``keep``, as the letter text does. Runs on the real German model.
"""

from __future__ import annotations

import re
import time
from dataclasses import dataclass, field

import pytest

from shared.llm import pii
from test.fixtures.pii_de.docs import Doc, Span, all_docs

#: Minimum share of each kind that must be replaced.
RECALL = {"E": 0.99, "T": 0.97, "P": 0.90, "I": 1.0}
#: Most share of the spans that must stay which may be hit.
KEEP_HIT_LIMIT = 0.05
#: Seconds the filter may take for a letter's 15,000 characters.
LETTER_SECONDS = 1.5


@dataclass
class Score:
    """Hits per kind and the spans that must stay but were hit."""

    found: dict[str, int] = field(default_factory=dict)
    total: dict[str, int] = field(default_factory=dict)
    missed: list[str] = field(default_factory=list)
    keep_hit: list[str] = field(default_factory=list)
    own_name_hit: list[str] = field(default_factory=list)

    def recall(self, kind: str) -> float:
        """Share of the *kind* spans that were replaced."""
        return self.found.get(kind, 0) / self.total[kind]


#: Words of a marked name that are no part of the name itself.
_TITLES = {"herr", "herrn", "frau", "dr", "prof", "med", "dent", "familie", "apothekerin"}


def _replaced_offsets(redacted: str, mapping: dict[str, str]) -> set[int]:
    """The offsets of the original text that a placeholder replaced.

    Text outside the placeholders is the original unchanged, so walking the
    redacted text and expanding each placeholder to its original value gives
    the original offsets.
    """
    offsets: set[int] = set()
    position = last = 0
    for match in pii.PLACEHOLDER.finditer(redacted):
        position += match.start() - last
        value = mapping[match.group()]
        offsets.update(range(position, position + len(value)))
        position += len(value)
        last = match.end()
    return offsets


def _covered(span: Span, offsets: set[int]) -> bool:
    """True when the identifying part of *span* was replaced.

    A name: each of its words but titles. An email or IBAN: every letter and
    digit. A phone number: its last six digits (a country code may stay).
    """
    if span.kind == "P":
        words = [m for m in re.finditer(r"\w+", span.value)
                 if m.group().casefold() not in _TITLES]
        return all(span.start + m.start() + i in offsets
                   for m in words for i in range(len(m.group())))
    chars = [i for i, char in enumerate(span.value) if char.isalnum()]
    if span.kind == "T":
        chars = [i for i in chars if span.value[i].isdigit()][-6:]
    return all(span.start + i in offsets for i in chars)


def _score_doc(doc: Doc, score: Score) -> None:
    """Add the spans of *doc* to *score*."""
    text, spans = doc.parse()
    result = pii.redact({"text": text}, pii.Policy.FULL, keep=[doc.firm])
    offsets = _replaced_offsets(result.values["text"], result.mapping)
    own = {word.casefold() for word in re.findall(r"\w+", doc.firm)}
    for span in spans:
        score.total[span.kind] = score.total.get(span.kind, 0) + 1
        if span.kind == "K":
            hit = any(i in offsets for i in range(span.start, span.end))
            own_name = {w.casefold() for w in re.findall(r"\w+", span.value)} <= own
            if hit:
                (score.own_name_hit if own_name else score.keep_hit).append(span.value)
        elif _covered(span, offsets):
            score.found[span.kind] = score.found.get(span.kind, 0) + 1
        else:
            score.missed.append(f"{span.kind}:{span.value}")


@pytest.fixture(scope="module")
def score() -> Score:
    """The filter's score over the whole fixture."""
    result = Score()
    for doc in all_docs():
        _score_doc(doc, result)
    keep_share = len(result.keep_hit) / result.total["K"]
    print("\nprivacy filter on", len(all_docs()), "docs:",
          {kind: f"{result.found.get(kind, 0)}/{result.total[kind]}" for kind in RECALL},
          f"keep hit {len(result.keep_hit)}/{result.total['K']} ({keep_share:.1%})",
          "\nmissed:", result.missed, "\nkeep hit:", result.keep_hit)
    return result


def test_the_fixture_is_big_enough():
    assert len(all_docs()) >= 100


@pytest.mark.parametrize("kind", sorted(RECALL))
def test_recall(score, kind):
    assert score.recall(kind) >= RECALL[kind], score.missed


def test_text_that_must_stay_is_rarely_hit(score):
    assert len(score.keep_hit) / score.total["K"] <= KEEP_HIT_LIMIT, score.keep_hit


def test_the_firms_own_name_is_never_hit(score):
    assert score.own_name_hit == []


@pytest.mark.timing
def test_a_letters_text_is_filtered_in_time():
    text = " ".join(doc.parse()[0] for doc in all_docs())[:15000]
    pii.redact({"warm": "Herr Beispiel"}, pii.Policy.FULL)
    started = time.perf_counter()
    pii.redact({"text": text}, pii.Policy.FULL)
    assert time.perf_counter() - started <= LETTER_SECONDS

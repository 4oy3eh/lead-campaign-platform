#!/usr/bin/env python3
"""Lexical retrieval over the WZ catalog: BM25 on character 5-grams.

The embedding retriever misses codes whose decisive word is a precise term
("Zahnarztpraxis", "Kfz-Werkstatt") that the vector space blurs. A lexical
ranking catches those, and fused with the vector ranking
(:mod:`enrichment.wz_classifier.retrieval`) it put the adjudicated reference
code into the top 20 for 96 % of the 397 golden documents, against 93.5 %
for the vectors alone (2026-10-10).

Words are split into character 5-grams (``_zahn``, ``zahna`` ...), because
German compounds share their parts, not their whole: "Zahnarztpraxis" on a
site and "Zahnarztpraxen" in the catalog have no word in common but most of
their 5-grams. Word-level BM25 helped far less on the same golden.

The catalog side is the text the index embeds (``descriptions.build_all``),
so both retrievers look at the same description of a code. The index is
built in memory in about a second and needs no file and no API call.
"""
from __future__ import annotations

import functools
import math
import re
from collections import Counter
from collections.abc import Mapping

import numpy as np

#: Changes whenever tokenization or scoring changes; part of a run's identity
#: through ``CandidateConfig``, so runs ranked differently never mix.
LEXICAL_VERSION = "bm25-char5-v1"
GRAM = 5
BM25_K1 = 1.2
BM25_B = 0.75
_WORD = re.compile(r"[a-zäöüß]{3,}")
#: Function words and catalog filler that match everywhere.
_STOPWORDS = frozenset((
    "und oder der die das den dem des ein eine einer eines einem für von mit "
    "auf aus bei nach über unter zum zur sowie sonstige sonstigen anderweitig "
    "nicht genannt auch sind wird werden wir sie ihre ihr unsere unser ist als "
    "wie bis vom im in an zu").split())


def tokenize(text: str) -> list[str]:
    """Character 5-grams of the content words of *text*.

    Args:
        text: Any German or English text.

    Returns:
        The 5-grams, each word padded with ``_`` so its start and end count;
        a word shorter than a gram yields itself, padded.
    """
    grams: list[str] = []
    for word in _WORD.findall(text.lower()):
        if word in _STOPWORDS:
            continue
        padded = f"_{word}_"
        grams += [padded[i:i + GRAM]
                  for i in range(max(1, len(padded) - GRAM + 1))]
    return grams


class LexicalIndex:
    """BM25 over a fixed set of code descriptions, as an inverted index.

    Each posting already holds the term's BM25 contribution for its code,
    so a query only adds arrays: scoring a 5,000-character site is a few
    thousand vector additions, not a pass over every code.
    """

    def __init__(self, documents: Mapping[str, str]) -> None:
        """Index the descriptions.

        Args:
            documents: ``code → description``.
        """
        self.codes = list(documents)
        frequencies = [Counter(tokenize(documents[code])) for code in self.codes]
        lengths = np.array([sum(f.values()) for f in frequencies], dtype=np.float64)
        average = float(lengths.mean()) if len(lengths) else 1.0
        norms = BM25_K1 * (1 - BM25_B + BM25_B * lengths / max(average, 1e-9))
        postings: dict[str, tuple[list[int], list[float]]] = {}
        for row, counts in enumerate(frequencies):
            for term, tf in counts.items():
                ids, weights = postings.setdefault(term, ([], []))
                ids.append(row)
                weights.append(tf * (BM25_K1 + 1) / (tf + norms[row]))
        total = len(self.codes)
        self._postings = {
            term: (np.array(ids, dtype=np.int32),
                   np.array(weights) * math.log(
                       1 + (total - len(ids) + 0.5) / (len(ids) + 0.5)))
            for term, (ids, weights) in postings.items()
        }

    def rank(self, text: str, top_k: int) -> list[str]:
        """The *top_k* codes whose descriptions best match *text*.

        Each distinct query term counts once, so a site that repeats one word
        a hundred times does not drown the rest.

        Args:
            text: The site document.
            top_k: How many codes to return.

        Returns:
            Codes, best first; codes that share no term with *text* are left
            out, so fewer than *top_k* may come back.
        """
        scores = np.zeros(len(self.codes))
        for term in set(tokenize(text)):
            posting = self._postings.get(term)
            if posting is not None:
                np.add.at(scores, posting[0], posting[1])
        matched = np.flatnonzero(scores)
        count = min(top_k, len(matched))
        if count == 0:
            return []
        best = matched[np.argpartition(-scores[matched], count - 1)[:count]]
        best = best[np.argsort(-scores[best], kind="stable")]
        return [self.codes[i] for i in best]


@functools.lru_cache(maxsize=1)
def default_lexical_index() -> LexicalIndex:
    """The lexical index over the shipped catalog, built once per process.

    Returns:
        An index over ``descriptions.build_all()``, the texts the vector
        index embeds.
    """
    from enrichment.wz_classifier.descriptions import build_all

    return LexicalIndex(build_all())

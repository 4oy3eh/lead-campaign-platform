#!/usr/bin/env python3
"""How a run picks the candidates its judge sees, and how it shows them.

Two choices, both optional and both part of a run's identity:

* **Ranking** (``mode``). ``vector`` is the embedding ranking alone, exactly
  as before this module existed. ``hybrid`` fuses it with the lexical BM25
  ranking (:mod:`enrichment.wz_classifier.lexical`) by reciprocal rank
  fusion: a code scores ``1 / (rrf_k + vector rank)`` plus
  ``lexical_weight / (rrf_k + lexical rank)``. The lexical side is weighted
  down because alone it is far weaker (top-20 recall 56 % against 93.5 % on
  the golden); fused at 0.2 it lifted top-20 recall to about 96 %.
* **Presentation** (``detailed``). The first ``detailed`` candidates get
  their full description and exclusions in the prompt, the rest one title
  line. That lets a run offer 20 candidates for about 12 % more prompt
  instead of doubling it. ``0`` shows every candidate in full.

The default config is the pre-hybrid behaviour; it adds nothing to a run's
config key, so existing runs keep their identity.
"""
from __future__ import annotations

import json
from collections.abc import Sequence
from dataclasses import asdict, dataclass

from enrichment.wz_classifier.lexical import LEXICAL_VERSION

MODES = ("vector", "hybrid")
#: Weight of the lexical ranking chosen on the golden (stable on both halves).
DEFAULT_LEXICAL_WEIGHT = 0.2
#: The usual reciprocal-rank-fusion constant.
DEFAULT_RRF_K = 60
#: Vector candidates a hybrid fusion reads: deep enough that a code the
#: lexical side ranks first can still be found among the vector ones.
HYBRID_VECTOR_DEPTH = 50


@dataclass(frozen=True)
class CandidateConfig:
    """Ranking and presentation of a run's candidates.

    Attributes:
        mode: ``vector`` or ``hybrid``.
        lexical_weight: Weight of the lexical ranking in a hybrid fusion.
        rrf_k: Reciprocal-rank-fusion constant.
        detailed: Candidates shown with their full description; 0 = all.
    """

    mode: str = "vector"
    lexical_weight: float = DEFAULT_LEXICAL_WEIGHT
    rrf_k: int = DEFAULT_RRF_K
    detailed: int = 0

    def check(self, top_k: int) -> None:
        """Validate against the run's candidate count.

        Args:
            top_k: Candidates the judge is offered.

        Raises:
            ValueError: A value the run cannot use.
        """
        if self.mode not in MODES:
            raise ValueError(f"retrieval {self.mode!r} is not one of {MODES}")
        if not 0.0 < self.lexical_weight <= 1.0:
            raise ValueError("lexical weight must be in (0, 1]")
        if self.rrf_k < 1:
            raise ValueError("rrf_k must be positive")
        if not 0 <= self.detailed <= top_k:
            raise ValueError(f"detailed candidates must be between 0 and top_k "
                             f"({top_k}); 0 shows all in full")

    @property
    def is_default(self) -> bool:
        """Whether this is the pre-hybrid behaviour."""
        return self.mode == "vector" and self.detailed == 0

    def vector_depth(self, top_k: int) -> int:
        """Vector candidates this config needs per document."""
        return max(top_k, HYBRID_VECTOR_DEPTH) if self.mode == "hybrid" else top_k

    def to_json(self) -> str | None:
        """The stored form: None for the default, else canonical JSON.

        A hybrid config records the lexical version, so a change to the
        tokenizer or scoring makes a new run rather than a silently
        different one.
        """
        if self.is_default:
            return None
        data = asdict(self)
        if self.mode == "hybrid":
            data["lexical"] = LEXICAL_VERSION
        else:
            del data["lexical_weight"], data["rrf_k"]
        return json.dumps(data, sort_keys=True, separators=(",", ":"))

    @classmethod
    def from_json(cls, text: str | None) -> CandidateConfig:
        """Rebuild a stored config; None or empty is the default.

        Raises:
            ValueError: The stored hybrid config used another lexical
                version than this code implements.
        """
        if not text:
            return cls()
        data = json.loads(text)
        lexical = data.pop("lexical", None)
        if data.get("mode") == "hybrid" and lexical != LEXICAL_VERSION:
            raise ValueError(f"run ranked with {lexical}, this code implements "
                             f"{LEXICAL_VERSION}")
        return cls(**data)

    def describe(self) -> str:
        """Short rendering for logs."""
        ranking = (f"hybrid (lexical weight {self.lexical_weight:g})"
                   if self.mode == "hybrid" else "vector")
        detail = f", first {self.detailed} in full" if self.detailed else ""
        return f"{ranking}{detail}"


def fuse(vector: Sequence[tuple[str, float]], lexical: Sequence[str],
         config: CandidateConfig, top_k: int) -> list[tuple[str, float]]:
    """Fuse a vector and a lexical ranking by reciprocal rank fusion.

    Args:
        vector: ``(code, cosine)``, best first.
        lexical: Codes, best first.
        config: Weight and constant.
        top_k: Candidates to return.

    Returns:
        ``(code, cosine)`` best first by fused score; a code only the
        lexical side found carries cosine 0.0. Ties keep the vector order.
    """
    scores: dict[str, float] = {}
    for rank, (code, _) in enumerate(vector, 1):
        scores[code] = scores.get(code, 0.0) + 1.0 / (config.rrf_k + rank)
    for rank, code in enumerate(lexical, 1):
        scores[code] = (scores.get(code, 0.0)
                        + config.lexical_weight / (config.rrf_k + rank))
    cosine = dict(vector)
    order = {code: position for position, code in enumerate(scores)}
    best = sorted(scores, key=lambda code: (-scores[code], order[code]))[:top_k]
    return [(code, cosine.get(code, 0.0)) for code in best]

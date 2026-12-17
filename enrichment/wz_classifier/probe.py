#!/usr/bin/env python3
"""Measure retriever top-K recall on hand-written probes.

The pilot's real accuracy number needs human-labelled documents, which do not
exist yet. This is the cheap stand-in: 57 short German website snippets whose
correct WZ 2025 code is known by construction, run through the same embedding
path a real document takes. It answers the one question that gates the LLM
judge — *is the right code even among the candidates?* — for about $0.0004.

It is not an accuracy benchmark. The texts are written by the same hand that
picked the expected codes, so they are cleaner and more on-the-nose than a real
`CompactSiteDoc`. A high score here is a floor check, not evidence; a *low*
score is the informative outcome, because it means the retriever fails on easy
input and the judge will never see the right answer.

Usage:
    python -m enrichment.wz_classifier.probe
    python -m enrichment.wz_classifier.probe --top-k 20 --group longtail
"""
from __future__ import annotations

import argparse
import json
import logging
from dataclasses import dataclass
from pathlib import Path

from enrichment.wz_classifier.embeddings import (
    EmbeddingConfig,
    GeminiEmbedder,
    resolve_api_key,
)
from enrichment.wz_classifier.index import load_index
from shared.wz_taxonomy import WZ_VERSION, get_node, is_leaf

logger = logging.getLogger(__name__)

PROBES_PATH = Path(__file__).resolve().parents[2] / "test" / "fixtures" / \
    "wz_retrieval_probes.json"

# Ranks the summary reports recall at.
REPORTED_RANKS = (1, 3, 5, 10)


@dataclass(frozen=True)
class ProbeResult:
    """Outcome for one probe.

    Attributes:
        probe_id: Identifier from the fixture.
        group: ``pilot``, ``trade`` or ``longtail``.
        expected: Codes that count as correct.
        hit_rank: 1-based rank of the first expected code in the candidate
            list, or None when it is absent entirely.
        top_code: Highest-ranked candidate.
        top_title: Its official title.
        top_score: Its cosine similarity.
    """

    probe_id: str
    group: str
    expected: tuple[str, ...]
    hit_rank: int | None
    top_code: str
    top_title: str
    top_score: float


def load_probes(path: Path | None = None) -> list[dict]:
    """Read the probe fixture.

    Args:
        path: Fixture location; defaults to the bundled file.

    Returns:
        The probe entries.

    Raises:
        ValueError: The fixture targets a different classification, or names a
            code that is not a WZ 2025 Unterklasse.
    """
    with open(path or PROBES_PATH, encoding="utf-8") as handle:
        data = json.load(handle)

    if data.get("wz_version") != WZ_VERSION:
        raise ValueError(
            f"probe fixture is for {data.get('wz_version')!r}, not {WZ_VERSION!r}"
        )
    for probe in data["probes"]:
        for code in probe["expected"]:
            if not is_leaf(code):
                raise ValueError(
                    f"probe {probe['id']!r} expects {code!r}, which is not a "
                    f"{WZ_VERSION} Unterklasse"
                )
    return data["probes"]


def run_probes(probes: list[dict], top_k: int = 10,
               api_key: str | None = None) -> tuple[list[ProbeResult], float]:
    """Embed every probe and rank it against the index.

    Args:
        probes: Fixture entries.
        top_k: Candidates to retrieve per probe.
        api_key: Gemini key; read from ``config.json`` when omitted.

    Returns:
        ``(results, cost_usd)``.

    Raises:
        ValueError: No Gemini API key is configured.
    """
    key = api_key or resolve_api_key()
    if not key:
        raise ValueError("No Gemini API key — add a Gemini entry under Settings > AI (llm.entries)")

    index = load_index()
    config = EmbeddingConfig()
    # The whole point of the index carrying its space: a probe run that used a
    # different model would report a meaningless recall number.
    index.assert_compatible(config)

    embedder = GeminiEmbedder(key, config)
    vectors = embedder.embed_queries([probe["text"] for probe in probes])

    results = []
    for probe, vector in zip(probes, vectors):
        candidates = index.search(vector, top_k=top_k)
        expected = tuple(probe["expected"])
        hit_rank = next(
            (rank for rank, candidate in enumerate(candidates, 1)
             if candidate.code in expected), None,
        )
        results.append(ProbeResult(
            probe_id=probe["id"], group=probe["group"], expected=expected,
            hit_rank=hit_rank, top_code=candidates[0].code,
            top_title=candidates[0].title, top_score=candidates[0].score,
        ))
    return results, embedder.usage.estimated_cost_usd(config.model)


def recall_at(results: list[ProbeResult], rank: int) -> float:
    """Share of probes whose expected code appears within ``rank``.

    Args:
        results: Probe outcomes.
        rank: Cut-off to measure at.

    Returns:
        Recall in ``[0, 1]``, 0.0 for an empty result list.
    """
    if not results:
        return 0.0
    hits = sum(1 for r in results if r.hit_rank is not None and r.hit_rank <= rank)
    return hits / len(results)


def format_report(results: list[ProbeResult], cost_usd: float,
                  top_k: int) -> str:
    """Render the per-probe table and the recall summary.

    Args:
        results: Probe outcomes.
        cost_usd: What the run cost.
        top_k: Candidates retrieved per probe.

    Returns:
        The printable report.
    """
    lines = [f"{'probe':<32} {'rank':>5}  top-1 code and title",
             "-" * 96]
    for result in sorted(results, key=lambda r: (r.hit_rank or 99, r.probe_id)):
        rank = str(result.hit_rank) if result.hit_rank else f">{top_k}"
        mark = " " if result.hit_rank == 1 else ("~" if result.hit_rank else "X")
        lines.append(
            f"{mark} {result.probe_id:<30} {rank:>5}  "
            f"{result.top_score:.3f} {result.top_code} {result.top_title[:44]}"
        )

    lines.append("")
    for rank in REPORTED_RANKS:
        if rank <= top_k:
            lines.append(f"recall@{rank:<3} {recall_at(results, rank):6.1%}"
                         f"   ({len(results)} probes)")

    groups = sorted({r.group for r in results})
    if len(groups) > 1:
        lines.append("")
        for group in groups:
            subset = [r for r in results if r.group == group]
            lines.append(
                f"  {group:<10} n={len(subset):<3} "
                f"recall@1 {recall_at(subset, 1):6.1%}   "
                f"recall@10 {recall_at(subset, min(10, top_k)):6.1%}"
            )

    misses = [r for r in results if r.hit_rank is None]
    if misses:
        lines.append("")
        lines.append(f"missed entirely ({len(misses)}):")
        for result in misses:
            wanted = ", ".join(
                f"{code} {get_node(code).title[:40]}" for code in result.expected)
            lines.append(f"  {result.probe_id}")
            lines.append(f"     wanted : {wanted}")
            lines.append(f"     got    : {result.top_code} {result.top_title[:50]}")

    lines.append("")
    lines.append(f"cost: ${cost_usd:.5f}")
    return "\n".join(lines)


def main() -> None:
    """Command-line entry point."""
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--top-k", type=int, default=10,
                        help="candidates to retrieve per probe")
    parser.add_argument("--group", default=None,
                        help="restrict to one group (pilot / trade / longtail)")
    args = parser.parse_args()

    logging.basicConfig(level=logging.WARNING, format="%(levelname)s %(message)s")

    probes = load_probes()
    if args.group:
        probes = [p for p in probes if p["group"] == args.group]
    results, cost = run_probes(probes, top_k=args.top_k)
    print(format_report(results, cost, args.top_k))


if __name__ == "__main__":
    main()

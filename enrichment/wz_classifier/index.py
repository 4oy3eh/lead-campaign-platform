#!/usr/bin/env python3
"""The WZ 2025 embedding index — build, load, and top-K retrieval.

``data/wz2025/wz_index.npz`` holds one unit vector per Unterklasse plus the
:class:`~enrichment.wz_classifier.embeddings.EmbeddingConfig` it was built with.
Because every vector is L2-normalised, cosine similarity is a single matrix
product, and 983 × 1536 floats stay small enough that no vector database is
warranted — the whole index searches in under a millisecond.

**Snippets.** The index may also hold four short synthetic "typical company
website" texts per code (``data/wz2025/wz_snippets.jsonl``, embedded in the
same space). A code's score is then ``0.5 × cosine(official description) +
0.5 × best cosine over its snippets``. The official texts read like a
statistics manual and the snippets like a website, so the mix ranks the right
main code higher, above all for associations (94.x). Measured in the WZ lab
on its held-out half: primary accuracy of gemini-3.1-flash-lite 70.1 → 74.2 %.

**Mixed vector spaces are the failure this module exists to prevent.** An index
built with one embedding model and queried with another returns a confident
ranking of noise: no exception, no NaN, just wrong answers that look like right
ones. :meth:`WZIndex.assert_compatible` compares the stored space key against
the live one and refuses the query instead.

Build it with::

    python -m enrichment.wz_classifier.index --build
"""
from __future__ import annotations

import argparse
import json
import logging
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path

import numpy as np

from enrichment.wz_classifier.descriptions import DescriptionConfig, build_all
from enrichment.wz_classifier.embeddings import (
    EmbeddingConfig,
    GeminiEmbedder,
    resolve_api_key,
)
from shared.wz_taxonomy import WZ_VERSION, get_node

logger = logging.getLogger(__name__)

INDEX_PATH = "data/wz2025/wz_index.npz"
SNIPPETS_PATH = "data/wz2025/wz_snippets.jsonl"
#: Snippets per code; the lab measured exactly four.
SNIPPETS_PER_CODE = 4
#: Weight of the official description vector in the mixed score.
OFFICIAL_WEIGHT = 0.5


@dataclass(frozen=True)
class Candidate:
    """One retrieved WZ code.

    Attributes:
        code: WZ 2025 Unterklasse.
        title: Its official German title, for prompts and logs.
        score: Cosine similarity in ``[-1, 1]`` (with snippets: the mixed
            score, see the module docstring); higher is closer.
    """

    code: str
    title: str
    score: float


class WZIndex:
    """Loaded catalog vectors, searchable by cosine similarity.

    Attributes:
        codes: Unterklassen in row order of :attr:`matrix`.
        matrix: ``(n_codes, dim)`` float32, rows unit length.
        space_key: Identity of the vector space the rows live in.
        built_at: UTC timestamp of the build.
        wz_version: Classification the codes belong to.
        snippets: ``(n_codes, n_snippets, dim)`` float32 unit vectors, row
            ``i`` belonging to ``codes[i]``; ``None`` for a plain index.
    """

    def __init__(self, codes: np.ndarray, matrix: np.ndarray, space_key: str,
                 built_at: str, wz_version: str,
                 snippets: np.ndarray | None = None) -> None:
        """Wrap the arrays read from an ``.npz`` file.

        Args:
            codes: Unterklassen, one per matrix row.
            matrix: Unit-length row vectors.
            space_key: Stored embedding-space identity.
            built_at: ISO timestamp of the build.
            wz_version: Classification version string.
            snippets: Optional snippet vectors, aligned with ``codes``.

        Raises:
            ValueError: Codes, rows and snippets disagree in length or width,
                or the index holds a classification other than WZ 2025.
        """
        if len(codes) != matrix.shape[0]:
            raise ValueError(
                f"index has {len(codes)} codes but {matrix.shape[0]} vectors"
            )
        if snippets is not None and (
                snippets.ndim != 3 or snippets.shape[0] != len(codes)
                or snippets.shape[2] != matrix.shape[1]):
            raise ValueError(
                f"snippets of shape {snippets.shape} do not fit {len(codes)} "
                f"codes of width {matrix.shape[1]}"
            )
        if wz_version != WZ_VERSION:
            raise ValueError(
                f"index was built for {wz_version!r}, this app speaks "
                f"{WZ_VERSION!r}"
            )
        self.codes = codes
        self.matrix = matrix
        self.space_key = space_key
        self.built_at = built_at
        self.wz_version = wz_version
        self.snippets = snippets

    def assert_compatible(self, config: EmbeddingConfig) -> None:
        """Refuse to serve queries from a different vector space.

        Args:
            config: The embedding settings the query vectors were produced with.

        Raises:
            ValueError: The query space differs from the index space. Cosine
                similarity between two embedding spaces is meaningless but
                perfectly well-formed, so this has to be an error, not a
                warning.
        """
        if config.space_key() != self.space_key:
            raise ValueError(
                f"embedding space mismatch: index was built as "
                f"{self.space_key!r}, query uses {config.space_key()!r}. "
                f"Rebuild the index or query with the original model — "
                f"comparing across spaces returns confident nonsense."
            )

    def search(self, query: np.ndarray, top_k: int = 10) -> list[Candidate]:
        """Rank codes by similarity to one query vector.

        Without snippets the score is the cosine to the official description;
        with snippets it is the mixed score of the module docstring.

        Args:
            query: A single unit-length vector of the index's dimensionality.
            top_k: Number of candidates to return.

        Returns:
            Up to ``top_k`` candidates, highest score first.

        Raises:
            ValueError: The query width does not match the index.
        """
        vector = np.asarray(query, dtype=np.float32).reshape(-1)
        if vector.shape[0] != self.matrix.shape[1]:
            raise ValueError(
                f"query has {vector.shape[0]} dimensions, index has "
                f"{self.matrix.shape[1]}"
            )
        scores = self.matrix @ vector
        if self.snippets is not None:
            best = (self.snippets @ vector).max(axis=1)
            scores = OFFICIAL_WEIGHT * scores + (1.0 - OFFICIAL_WEIGHT) * best
        count = min(top_k, scores.shape[0])
        # argpartition finds the top-k without sorting all 983 rows; the slice
        # is then sorted so the caller gets them in rank order.
        top = np.argpartition(-scores, count - 1)[:count]
        top = top[np.argsort(-scores[top])]
        return [
            Candidate(code=str(self.codes[i]),
                      title=_title_of(str(self.codes[i])),
                      score=float(scores[i]))
            for i in top
        ]


def _title_of(code: str) -> str:
    """Official title of a code, empty when it is unknown.

    Args:
        code: WZ 2025 code.

    Returns:
        The German title, or ``""``.
    """
    node = get_node(code)
    return node.title if node else ""


def load_index(path: str | Path | None = None) -> WZIndex:
    """Read the index from disk.

    Args:
        path: ``.npz`` location; defaults to the bundled
            ``data/wz2025/wz_index.npz``.

    Returns:
        The loaded index.

    Raises:
        FileNotFoundError: The index has not been built yet.
    """
    if path is None:
        from shared.paths import get_resource_path
        path = get_resource_path(INDEX_PATH)
    path = Path(path)
    if not path.exists():
        raise FileNotFoundError(
            f"{path} does not exist — build it with "
            f"'python -m enrichment.wz_classifier.index --build'"
        )
    with np.load(path, allow_pickle=False) as data:
        return WZIndex(
            codes=data["codes"],
            matrix=data["matrix"],
            space_key=str(data["space_key"]),
            built_at=str(data["built_at"]),
            wz_version=str(data["wz_version"]),
            snippets=data["snippets"] if "snippets" in data.files else None,
        )


def save_index(path: str | Path, codes: list[str], matrix: np.ndarray,
               config: EmbeddingConfig, snippets: np.ndarray | None = None,
               built_at: str | None = None) -> None:
    """Write vectors and their provenance to an ``.npz``.

    Args:
        path: Destination file.
        codes: Unterklassen, one per matrix row.
        matrix: Unit-length row vectors.
        config: The embedding space the vectors live in.
        snippets: Optional ``(n_codes, n_snippets, dim)`` snippet vectors.
        built_at: Build timestamp to keep; now when omitted.
    """
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    extra = {} if snippets is None else {"snippets": snippets.astype(np.float32)}
    np.savez_compressed(
        path,
        codes=np.array(codes, dtype="U8"),
        matrix=matrix.astype(np.float32),
        space_key=config.space_key(),
        built_at=built_at or datetime.now(timezone.utc).isoformat(timespec="seconds"),
        wz_version=WZ_VERSION,
        **extra,
    )


def load_snippet_texts(codes: list[str], path: str | Path | None = None) -> list[str]:
    """The frozen snippet texts, code-major, :data:`SNIPPETS_PER_CODE` per code.

    Args:
        codes: Unterklassen in index row order.
        path: ``.jsonl`` of ``{"code", "snippets"}`` rows; defaults to the
            bundled ``data/wz2025/wz_snippets.jsonl``.

    Returns:
        ``len(codes) × SNIPPETS_PER_CODE`` texts.

    Raises:
        ValueError: A code has fewer snippets than required.
    """
    if path is None:
        from shared.paths import get_resource_path
        path = get_resource_path(SNIPPETS_PATH)
    rows = {}
    with open(path, encoding="utf-8") as handle:
        for line in handle:
            if line.strip():
                row = json.loads(line)
                rows[row["code"]] = row["snippets"]
    texts = []
    for code in codes:
        snippets = rows.get(code, [])
        if len(snippets) < SNIPPETS_PER_CODE:
            raise ValueError(f"{code}: {len(snippets)} snippets, need {SNIPPETS_PER_CODE}")
        texts.extend(snippets[:SNIPPETS_PER_CODE])
    return texts


def embed_snippets(embedder: GeminiEmbedder, codes: list[str],
                   path: str | Path | None = None) -> np.ndarray:
    """Embed the frozen snippets as documents, aligned with *codes*.

    Args:
        embedder: Embedder of the index's space.
        codes: Unterklassen in index row order.
        path: Snippet file; the bundled one when omitted.

    Returns:
        ``(len(codes), SNIPPETS_PER_CODE, dim)`` unit vectors.
    """
    vectors = embedder.embed_documents(load_snippet_texts(codes, path))
    return vectors.reshape(len(codes), SNIPPETS_PER_CODE, -1)


def build_index(path: str | Path | None = None,
                embedding_config: EmbeddingConfig | None = None,
                description_config: DescriptionConfig | None = None,
                api_key: str | None = None) -> dict[str, object]:
    """Embed every Unterklasse description and its snippets, write the index.

    Args:
        path: Destination ``.npz``; defaults to ``data/wz2025/wz_index.npz``
            in the project tree.
        embedding_config: Vector-space settings.
        description_config: How the embedded text is assembled.
        api_key: Gemini key; read from ``config.json`` when omitted.

    Returns:
        Build stats: ``codes``, ``dimensions``, ``space_key``, ``calls``,
        ``characters``, ``overflow_texts``, ``cost_usd``, ``path``.

    Raises:
        ValueError: No Gemini API key is configured.
    """
    embedding_config = embedding_config or EmbeddingConfig()
    if path is None:
        path = Path(__file__).resolve().parents[2] / INDEX_PATH

    documents = build_all(description_config)
    codes = list(documents)
    texts = [documents[code] for code in codes]

    key = api_key or resolve_api_key()
    if not key:
        raise ValueError(
            "No Gemini API key — add a Gemini entry under Settings > AI (llm.entries)"
        )

    embedder = GeminiEmbedder(key, embedding_config)
    logger.info("embedding %d WZ descriptions with %s (%d dims)…",
                len(texts), embedding_config.model,
                embedding_config.output_dimensionality)
    matrix = embedder.embed_documents(texts)
    logger.info("embedding %d snippets…", len(codes) * SNIPPETS_PER_CODE)
    snippets = embed_snippets(embedder, codes)
    save_index(path, codes, matrix, embedding_config, snippets=snippets)

    usage = embedder.usage
    return {
        "codes": len(codes),
        "dimensions": matrix.shape[1],
        "space_key": embedding_config.space_key(),
        "calls": usage.calls,
        "characters": usage.characters,
        "overflow_texts": usage.overflow_texts,
        "cost_usd": round(usage.estimated_cost_usd(embedding_config.model), 4),
        "path": str(path),
    }


def main() -> None:
    """Command-line entry point for building and inspecting the index."""
    parser = argparse.ArgumentParser(description="WZ 2025 embedding index")
    parser.add_argument("--build", action="store_true",
                        help="embed all 983 descriptions and write the index")
    parser.add_argument("--model", default=EmbeddingConfig.model,
                        help="embedding model (one model per index)")
    parser.add_argument("--dimensions", type=int,
                        default=EmbeddingConfig.output_dimensionality,
                        help="output dimensionality")
    parser.add_argument("--path", default=None, help="index .npz location")
    args = parser.parse_args()

    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(message)s")

    if args.build:
        stats = build_index(
            path=args.path,
            embedding_config=EmbeddingConfig(
                model=args.model, output_dimensionality=args.dimensions,
            ),
        )
        for name, value in stats.items():
            print(f"{name:>15}: {value}")
        return

    index = load_index(args.path)
    print(f"          codes: {len(index.codes)}")
    print(f"     dimensions: {index.matrix.shape[1]}")
    print(f"      space key: {index.space_key}")
    print(f"       built at: {index.built_at}")
    print(f"     WZ version: {index.wz_version}")
    snippets = "none" if index.snippets is None else index.snippets.shape[1]
    print(f"  snippets/code: {snippets}")


if __name__ == "__main__":
    main()

#!/usr/bin/env python3
"""Gemini embedding seam for the WZ retriever — one model, one vector space.

**The single rule of this module: index and queries come from the same model,
the same output dimensionality and the same task-type pair.** Two embedding
models produce two spaces whose cosine similarity is noise that looks like a
score — no exception is raised, no number looks wrong, the ranking is simply
meaningless. :class:`EmbeddingConfig` is therefore recorded inside the index
file and checked on load (see :mod:`enrichment.wz_classifier.index`).

Model choice for the pilot: ``gemini-embedding-001`` at $0.15/1M input tokens
with a 2048-token input window. The alternative, ``gemini-embedding-2``, costs
$0.20/1M for a 8192-token window. At 983 catalog documents plus a few hundred
site documents the price difference is cents either way; the window matters
more, and the site documents that overflow 2048 tokens lose their tail — the
least discriminating part of a `CompactSiteDoc`. The overflow rate is logged so
the pilot can decide with a number instead of an argument.

Task types: catalog descriptions are embedded as ``RETRIEVAL_DOCUMENT``, site
documents as ``RETRIEVAL_QUERY``. The pair is designed to share one space.
"""
from __future__ import annotations

import logging
import time
from dataclasses import dataclass, replace
from typing import Sequence

import numpy as np

from config_manager import ConfigManager, ConfigReader

logger = logging.getLogger(__name__)

# Prices per 1M input tokens, for the $/company figure the pilot reports.
_PRICE_PER_1M_TOKENS = {
    "gemini-embedding-001": 0.15,
    "gemini-embedding-2": 0.20,
}

# Gemini bills embeddings per character but meters the input window in tokens.
# German runs near 4 characters per token; used only for cost/overflow
# reporting, never to decide what gets sent.
_CHARS_PER_TOKEN = 4.0

# Transport-level retries. The generativelanguage endpoint resets the TLS
# handshake often enough that a 31-call index build fails outright without
# them. Only connect/read failures are retried here — an API error (bad key,
# quota, malformed request) still surfaces on the first attempt.
_TRANSPORT_RETRIES = 4
_TRANSPORT_BACKOFF_SECONDS = 2.0


@dataclass(frozen=True)
class EmbeddingConfig:
    """Everything that defines the vector space.

    Any difference between the config an index was built with and the one a
    query is embedded with makes the cosine meaningless, so this whole object
    is stored in the index and compared on load.

    Attributes:
        model: Gemini embedding model id. One model per index, no mixing.
        output_dimensionality: Vector width. ``gemini-embedding-001`` returns
            3072 and supports Matryoshka truncation to 1536 / 768. Truncated
            vectors need re-normalising, which :meth:`GeminiEmbedder.embed`
            always does.
        document_task_type: Task type for catalog descriptions.
        query_task_type: Task type for site documents.
        batch_size: Texts per API call.
        input_token_limit: The model's input window, for overflow accounting.
    """

    model: str = "gemini-embedding-001"
    output_dimensionality: int = 1536
    document_task_type: str = "RETRIEVAL_DOCUMENT"
    query_task_type: str = "RETRIEVAL_QUERY"
    batch_size: int = 32
    input_token_limit: int = 2048

    def space_key(self) -> str:
        """Identity of the vector space, for index compatibility checks.

        ``batch_size`` is excluded — it changes throughput, not geometry.

        Returns:
            A stable string such as
            ``"gemini-embedding-001/1536/RETRIEVAL_DOCUMENT+RETRIEVAL_QUERY"``.
        """
        return (f"{self.model}/{self.output_dimensionality}/"
                f"{self.document_task_type}+{self.query_task_type}")


@dataclass
class EmbeddingUsage:
    """Running cost and overflow counters for one embedding session.

    Attributes:
        calls: API calls made.
        texts: Texts embedded.
        characters: Billable characters reported by the API.
        overflow_texts: Texts whose estimated token count exceeded the model's
            input window and were therefore truncated by the service.
    """

    calls: int = 0
    texts: int = 0
    characters: int = 0
    overflow_texts: int = 0

    def estimated_tokens(self) -> int:
        """Token estimate derived from the billed character count.

        Returns:
            Characters divided by the German characters-per-token ratio.
        """
        return int(self.characters / _CHARS_PER_TOKEN)

    def estimated_cost_usd(self, model: str) -> float:
        """Dollar cost of the session at list price.

        Args:
            model: Embedding model the texts were sent to.

        Returns:
            Cost in USD, 0.0 for a model with no recorded price.
        """
        price = _PRICE_PER_1M_TOKENS.get(model, 0.0)
        return self.estimated_tokens() / 1_000_000 * price


class GeminiEmbedder:
    """Embeds text with one fixed Gemini model.

    Attributes:
        config: The vector space this embedder produces.
        usage: Cost and overflow counters, accumulated across calls.
    """

    def __init__(self, api_key: str, config: EmbeddingConfig | None = None,
                 client=None) -> None:
        """Create a client for one embedding model.

        API errors propagate to the caller unretried (the WZ run sends its
        embeddings through the LLM client's retry engine, see
        ``batch.DocumentSource``); only transport errors are tried again here.

        Args:
            api_key: Gemini API key; unused when *client* is given.
            config: Vector-space settings; defaults to
                :class:`EmbeddingConfig`.
            client: An existing ``google.genai.Client`` (or an object with the
                same ``models.embed_content``) to send through, so a batch
                run shares one client between embedding and judging and a
                test can pass a fake. Built from *api_key* when omitted.

        Raises:
            ImportError: The google-genai SDK is not installed.
            ValueError: No API key and no client were given.
        """
        if client is None:
            try:
                from google import genai
            except ImportError as exc:
                raise ImportError(
                    "google-genai is not installed. Run: pip install google-genai"
                ) from exc
            if not api_key:
                raise ValueError("Gemini API key is required for embedding")
            client = genai.Client(api_key=api_key)

        self.config = config or EmbeddingConfig()
        self.usage = EmbeddingUsage()
        self._client = client

    @property
    def client(self):
        """The client the embeddings go through unless a call names another."""
        return self._client

    def embed(self, texts: Sequence[str], task_type: str, client=None) -> np.ndarray:
        """Embed texts and return L2-normalised row vectors.

        Normalising here makes cosine similarity a plain dot product and, more
        importantly, makes Matryoshka-truncated dimensionalities valid — the
        API does not re-normalise after truncation.

        Args:
            texts: Texts to embed. Empty strings are embedded as-is rather than
                skipped, so the caller's row order always survives.
            task_type: ``RETRIEVAL_DOCUMENT`` or ``RETRIEVAL_QUERY``.
            client: Send through this client (another key's) instead.

        Returns:
            Array of shape ``(len(texts), output_dimensionality)``, dtype
            float32, every row unit length.

        Raises:
            RuntimeError: The API returned a different number of vectors than
                texts sent — silently misaligning codes and vectors is the one
                failure that would poison the whole index.
        """
        if not texts:
            return np.zeros((0, self.config.output_dimensionality), dtype=np.float32)

        rows: list[list[float]] = []
        for start in range(0, len(texts), self.config.batch_size):
            batch = list(texts[start:start + self.config.batch_size])
            rows.extend(self._embed_batch(batch, task_type, client or self._client))

        if len(rows) != len(texts):
            raise RuntimeError(
                f"embedding returned {len(rows)} vectors for {len(texts)} texts"
            )
        matrix = np.asarray(rows, dtype=np.float32)
        return _l2_normalise(matrix)

    def embed_documents(self, texts: Sequence[str]) -> np.ndarray:
        """Embed catalog descriptions for the index side.

        Args:
            texts: WZ code descriptions.

        Returns:
            Normalised vectors, one row per text.
        """
        return self.embed(texts, self.config.document_task_type)

    def embed_queries(self, texts: Sequence[str], client=None) -> np.ndarray:
        """Embed site documents for the query side.

        Args:
            texts: ``CompactSiteDoc.assembled_text`` values.
            client: Send through this client (another key's) instead.

        Returns:
            Normalised vectors, one row per text.
        """
        return self.embed(texts, self.config.query_task_type, client)

    def _embed_batch(self, batch: list[str], task_type: str, client) -> list[list[float]]:
        """Send one batch and update the usage counters.

        Args:
            batch: Texts for a single API call.
            task_type: Task type for this call.
            client: The client to send through.

        Returns:
            Raw (un-normalised) vectors in request order.
        """
        from google.genai import types

        config = types.EmbedContentConfig(
            task_type=task_type,
            output_dimensionality=self.config.output_dimensionality,
        )
        def call():
            return client.models.embed_content(
                model=self.config.model, contents=batch, config=config,
            )

        response = _retry_transport_errors(call)()

        self.usage.calls += 1
        self.usage.texts += len(batch)
        self.usage.characters += sum(len(text) for text in batch)
        limit_chars = self.config.input_token_limit * _CHARS_PER_TOKEN
        self.usage.overflow_texts += sum(1 for t in batch if len(t) > limit_chars)

        return [list(embedding.values) for embedding in response.embeddings]


def _retry_transport_errors(call, retries: int = _TRANSPORT_RETRIES,
                            backoff: float = _TRANSPORT_BACKOFF_SECONDS):
    """Wrap a call so connect/read failures are retried with backoff.

    Scoped deliberately narrowly: only ``httpx.TransportError`` (dropped TLS
    handshake, reset connection, read timeout) is retried, because those say
    nothing about the request. An HTTP error from the API — bad key, quota,
    malformed input — is raised on the first attempt, where the caller can act
    on it.

    Args:
        call: Zero-argument callable performing one API request.
        retries: Total attempts before giving up.
        backoff: Seconds before the first retry; doubles each attempt.

    Returns:
        A zero-argument callable with the retry behaviour applied.
    """
    def guarded():
        import httpx

        for attempt in range(retries):
            try:
                return call()
            except httpx.TransportError as exc:
                if attempt == retries - 1:
                    raise
                delay = backoff * (2 ** attempt)
                logger.warning(
                    "embedding transport error (%s), retry %d/%d in %.0fs",
                    type(exc).__name__, attempt + 1, retries - 1, delay,
                )
                time.sleep(delay)
        raise AssertionError("unreachable")  # pragma: no cover

    return guarded


def _l2_normalise(matrix: np.ndarray) -> np.ndarray:
    """Scale each row to unit length.

    Args:
        matrix: Row vectors.

    Returns:
        The same shape with every row unit length; all-zero rows are left as
        zeros rather than turned into NaN.
    """
    norms = np.linalg.norm(matrix, axis=1, keepdims=True)
    norms[norms == 0] = 1.0
    return (matrix / norms).astype(np.float32)


def resolve_api_key(config: ConfigReader | None = None) -> str:
    """Read the Gemini API key from ``config.json``.

    Args:
        config: The configuration. Defaults to the app's :class:`ConfigManager`.

    Returns:
        The key of the first Gemini entry of ``llm.entries``, else ``""``.
    """
    entries = (config or ConfigManager()).settings.llm.entries
    keys = [entry.api_key for entry in entries if entry.provider == "gemini"]
    return next((key.strip() for key in keys if key.strip()), "")


def price_per_1m_tokens(model: str) -> float:
    """List price of an embedding model.

    Args:
        model: Embedding model id.

    Returns:
        USD per 1M input tokens, 0.0 for a model with no recorded price.
    """
    return _PRICE_PER_1M_TOKENS.get(model, 0.0)


def with_dimensionality(config: EmbeddingConfig, dimensions: int) -> EmbeddingConfig:
    """Copy a config with a different vector width.

    Args:
        config: Base settings.
        dimensions: New output dimensionality.

    Returns:
        A new config — changing width means a new, incompatible index.
    """
    return replace(config, output_dimensionality=dimensions)

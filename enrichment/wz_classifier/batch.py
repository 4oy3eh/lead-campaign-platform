#!/usr/bin/env python3
"""Batch runner for the WZ 2025 classifier: crawl, classify, report, export.

Runs the classifier over the websites of a named scope (``scope.py``) and
stores every verdict in PostgreSQL through ``WzStore``. Qt-free: a
QThread worker can wrap :func:`run_batch` later, passing its own stop event
and progress callback.

**Stages.**

* ``crawl`` fetches the websites of the sample that have no
  ``site_crawl_cache`` row. At most :data:`MAX_CRAWL_WORKERS` threads fetch
  (the native HTML parser segfaults above eight); the calling thread stores
  every document, never a worker.
* ``classify`` reads the run's queue in chunks, reuses the run's verdict for
  identical documents, takes retrieval candidates from the cache or embeds,
  and judges. ``--mode interactive`` calls the judge in a bounded thread pool;
  ``--mode batch`` (:mod:`enrichment.wz_classifier.batch_jobs`) sends the
  same requests through the Gemini Batch API at half the list price.
* ``all`` with ``--until-done`` in batch mode is the full-run command and
  runs :mod:`enrichment.wz_classifier.pipeline`: a crawl portion, then what
  is ready goes to the Batch API while the crawl goes on, so Gemini works
  from the first hour instead of after a two-week crawl.

**The run identity.** A run is one classifier configuration. ``config_key``
is a sha256 over :data:`CLASSIFIER_VERSION`, the WZ version, the judge model,
its thinking setting, temperature, max_output_tokens, top_k, the execution
mode, a free variant tag, the sha256 of the prompt template, of
``catalog.json`` and of the index file, as read, and the embedding space key.
The same command resumes the same run; a change to any of these starts a new
one, so old verdicts are never mixed with new ones.

**Money.** ``--budget-usd`` caps what one invocation may spend.

* Interactive mode reserves every call it sends at its worst case before
  sending: the prompt's UTF-8 byte count (a provable bound on its tokens)
  plus :data:`PROMPT_OVERHEAD_TOKENS` at the input price, and
  ``max_output_tokens`` at the output price. Spent plus reserved never passes
  the budget, however many workers run.
* Batch mode reserves a whole job, so a job whose worst case does not fit is
  not submitted at all. ``--until-done`` keeps one budget over all its
  rounds: a job holds its worst case until it is collected, then its actual
  cost.
* Batch mode also sizes jobs to the key's batch enqueued-token limit
  (``--max-enqueued-tokens``, :data:`TIER_ENQUEUED_TOKENS`); what does not
  fit waits in the queue, unattempted.
* Thinking tokens are billed as output and counted; cached input tokens are
  counted and priced at the cache rate. A call that failed after it was sent
  (read timeout) may have been billed: its worst case counts against the
  budget, but not as recorded cost.

**Nothing paid for is lost.** Interactive results are stored in batches of at
most :data:`STORE_BATCH` as they arrive. Ctrl+C stops sending, waits for the
calls in flight, stores everything and marks the run ``stopped``; a second
Ctrl+C abandons the calls in flight. Only failures that provably were not
billed are retried on the spot: HTTP 429 / RESOURCE_EXHAUSTED and 5xx
answers with backoff, and connect-phase errors; a 5xx that persists leaves
the document queued without spending an attempt. A read error (the request
may have been billed) becomes an ``error`` result with ``attempts + 1``,
retried by a later run, never in a loop.

Usage::

    python -m enrichment.wz_classifier.batch estimate --config C --sample 1000 ...
    python -m enrichment.wz_classifier.batch run --config C --yes --budget-usd 8 ...
    python -m enrichment.wz_classifier.batch run ... --mode batch --until-done
    python -m enrichment.wz_classifier.batch batch poll --config C --wait
    python -m enrichment.wz_classifier.batch report RUN --config C --csv out.csv
    python -m enrichment.wz_classifier.batch export RUN --config C --out run.sql

The README of this package lists the full pilot sequence.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import logging
import math
import random
import re
import signal
import socket
import sys
import threading
import time
from collections import Counter, deque
from collections.abc import Callable, Iterator, Mapping, Sequence
from concurrent.futures import FIRST_COMPLETED, Future, ThreadPoolExecutor, wait
from dataclasses import dataclass, field, replace
from datetime import datetime, timezone
from pathlib import Path
from types import MappingProxyType

from config_manager import ConfigError, ConfigReader, ReadOnlyConfig, default_config_path
from enrichment.wz_classifier.embeddings import (
    EmbeddingConfig,
    GeminiEmbedder,
    price_per_1m_tokens,
)
from enrichment.wz_classifier.index import INDEX_PATH, Candidate, WZIndex, load_index
from enrichment.wz_classifier.judge import (
    CONFIDENCE_LEVELS,
    PROMPT_PATH,
    SHORT_PROMPT_PATH,
    build_prompt,
    parse_verdict,
    response_schema,
)
from enrichment.wz_classifier.gemini_keys import GeminiKeys, as_keys, entry_one, own_keys
from enrichment.wz_classifier.lexical import default_lexical_index
from enrichment.wz_classifier.retrieval import (
    DEFAULT_LEXICAL_WEIGHT,
    CandidateConfig,
    fuse,
)
from database.wz import WZBusyError, WzStore
from database.wz.scope import SCOPES, scope_parts
from shared.i18n import tr
from shared.i18n_keys import K
from shared.llm.errors import RATE_KINDS, AllEntriesOut, ErrorKind, LLMError
from shared.wz_taxonomy import CATALOG_PATH, WZ_VERSION, get_node

logger = logging.getLogger(__name__)

#: Bumped when the code changes how a verdict is produced, so the new
#: behaviour gets a new run instead of resuming an old one. 2: the document's
#: whitespace runs are collapsed before the prompt (judge.normalize_document).
#: 3: up to three secondary codes (judge.MAX_SECONDARY_CODES); the response
#: schema is not part of the key, so the version carries the change.
CLASSIFIER_VERSION = "wz-batch-3"

DEFAULT_SCOPE = "eligible"
DEFAULT_SEED = 20261003
DEFAULT_TOP_K = 10
#: Zero, as in every measured run: at the default temperature two runs of the
#: same prompt differed by as much as a prompt change did.
DEFAULT_TEMPERATURE = 0.0
#: The temperature a model that takes none runs at (Gemini 3's default).
MODEL_DEFAULT_TEMPERATURE = 1.0
#: Generous for a verdict of a few fields; thinking counts against it.
DEFAULT_MAX_OUTPUT_TOKENS = 4096
#: What ``estimate`` recommends without thinking, as an explicit flag (the
#: default stays, and the value is part of the run identity). In the pilot
#: (576 answers of gemini-2.5-flash, thinking 0) every successful verdict
#: used at most 2,005 output tokens (median 166, p99 about 790), while an
#: answer that loops costs the whole ceiling.
RECOMMENDED_MAX_OUTPUT_TOKENS = 2048
DEFAULT_WORKERS = 4
#: Judge calls in flight at most. Bounded so the worst-case reservation of
#: the calls in flight stays a small slice of any budget.
MAX_WORKERS = 16
DEFAULT_CRAWL_WORKERS = 6
#: The native HTML parser (selectolax/lexbor) segfaulted at 16 workers after
#: about 25 sites of a live test crawl. Never more than this.
MAX_CRAWL_WORKERS = 8
#: Websites per queue read; each queue row carries its whole document.
QUEUE_CHUNK = 200
#: Results per store_wz_results transaction.
STORE_BATCH = 50
#: Candidates kept per document in wz_retrieval_cache, so a later run with a
#: larger top_k (up to this) does not embed again.
RETRIEVAL_CACHE_K = 20
#: Judge errors in a row after which a run stops sending: a broken key or a
#: systematic cut-off, and every further call would fail the same way.
MAX_CONSECUTIVE_FAILURES = 10
#: Added to the prompt's UTF-8 byte count when bounding its tokens: the
#: response schema and the request framing.
PROMPT_OVERHEAD_TOKENS = 1_000
#: HTTP timeout per request. A request without one can block a worker forever.
REQUEST_TIMEOUT_MS = 120_000
#: Thinking levels the SDK knows (``types.ThinkingLevel``, google-genai 1.59).
THINKING_LEVELS = ("minimal", "low", "medium", "high")
MODES = ("interactive", "batch")
#: Requests per Gemini batch job; a larger queue is split into several jobs.
DEFAULT_JOB_SIZE = 10_000
STAGES = ("crawl", "classify", "contacts", "all")
#: Batch enqueued-token limit of gemini-2.5-flash by usage tier: "the maximum
#: number of tokens that can be enqueued for batch processing" over a key's
#: active jobs (https://ai.google.dev/gemini-api/docs/rate-limits, last
#: updated 2026-09-02, read 2026-10-04). Tier 2 takes $100 paid and 3 days
#: since the first payment, Tier 3 $1,000 and 30 days. A job that would
#: pass the limit is refused with 429 RESOURCE_EXHAUSTED.
TIER_ENQUEUED_TOKENS: Mapping[int, int] = MappingProxyType(
    {1: 3_000_000, 2: 400_000_000, 3: 1_000_000_000})
#: ``--max-enqueued-tokens`` default: Tier 1, the customer key's tier.
DEFAULT_MAX_ENQUEUED_TOKENS = TIER_ENQUEUED_TOKENS[1]
#: The same limit per model (same page, read 2026-10-12): the lite models get
#: 10M at Tier 1 and 500M at Tier 2, more than gemini-2.5-flash. Tiers rise
#: by themselves once the account qualifies; the pipeline's ``auto`` tier
#: finds out by asking for the next tier's room (``pipeline.Pipeline``).
_LITE_ENQUEUED_TOKENS: Mapping[int, int] = MappingProxyType(
    {1: 10_000_000, 2: 500_000_000, 3: 1_000_000_000})
MODEL_ENQUEUED_TOKENS: Mapping[str, Mapping[int, int]] = MappingProxyType({
    "gemini-2.5-flash": TIER_ENQUEUED_TOKENS,
    "gemini-2.5-flash-lite": _LITE_ENQUEUED_TOKENS,
    "gemini-3.1-flash-lite": _LITE_ENQUEUED_TOKENS,
    "gemini-3.5-flash-lite": _LITE_ENQUEUED_TOKENS,
})


def enqueued_cap(model: str, tier: int) -> int:
    """The batch enqueued-token limit of *model* at usage *tier*.

    Args:
        model: Model name; one not listed gets gemini-2.5-flash's limits,
            the smallest.
        tier: 1, 2 or 3.

    Returns:
        Tokens the key's batch queue holds for the model.

    Raises:
        KeyError: *tier* is not 1, 2 or 3.
    """
    return MODEL_ENQUEUED_TOKENS.get(model, TIER_ENQUEUED_TOKENS)[tier]
#: Share of ``--max-enqueued-tokens`` the runner fills, so a miscount or a
#: job the database does not know about does not get a job refused.
ENQUEUED_HEADROOM = 0.9
#: UTF-8 bytes per token assumed for the cap. The pilot's German prompts
#: measured about 3.75 (18 KB for 4.8k tokens); 3 overstates every prompt by
#: a quarter on purpose.
ENQUEUE_BYTES_PER_TOKEN = 3.0
#: A typical prompt in bytes (the pilot: about 18 KB), for the rounds the
#: estimate predicts.
TYPICAL_PROMPT_BYTES = 18_000
#: More rounds than this, one after another, and the estimate warns.
PRACTICAL_ROUNDS = 25
#: Seconds between polls of ``run --until-done`` while jobs run at Google.
DEFAULT_POLL_INTERVAL = 60.0

#: Judge USD per document measured on the 400-document pilot
#: (research/wz2025/runs/), interactive list price, keyed
#: by (model, thinks). The estimate falls back to these until this database
#: has measured runs of its own.
PILOT_JUDGE_USD_PER_DOC: Mapping[tuple[str, bool], float] = MappingProxyType({
    ("gemini-2.5-flash", False): 0.0019,
    ("gemini-2.5-flash", True): 0.0076,
    ("gemini-2.5-flash-lite", False): 0.00056,
})
#: Embedding USD per document, measured on the same pilot.
PILOT_EMBED_USD_PER_DOC = 0.00016
#: Typical prompt of the pilot, for list-price estimates of unmeasured models.
PILOT_PROMPT_TOKENS = 4_800
#: Typical visible answer: what gemini-2.5-flash's measured $0.0019 implies.
PILOT_OUTPUT_TOKENS = 200
#: Largest prompt to expect, in bytes, for the estimate's worst case: the
#: ~4 KB template, a document cut at 12,000 characters and ten candidates
#: with their Erläuterungen and Ausschlüsse (up to ~1.7 KB each). A typical
#: prompt is about half of that; a budget sized on the typical one gets a
#: batch job refused.
WORST_PROMPT_BYTES = 34_000
#: Measured crawl throughput with 6 workers.
CRAWL_SITES_PER_SECOND = 2.0
#: Share of crawled sites that come back ``ok`` (79 % pooled over 2,715).
CRAWL_OK_SHARE = 0.79

#: Error kinds of :func:`classify_error`.
RATE_LIMITED = "rate_limited"
NOT_SENT = "not_sent"
SERVER_BUSY = "server_busy"
FATAL = "fatal"
FAILED = "failed"
INTERRUPTED = "interrupted"
#: Calls in a row that still got a 5xx after their retries; then the run
#: stops instead of hammering an overloaded API. Nothing is attempted.
MAX_BUSY_IN_A_ROW = 3
#: Text in a 400 answer that means the key or the account is refused, not
#: the request: every further call would fail the same way.
_AUTH_FAILURE_MARKERS = ("API_KEY_INVALID", "API key not valid",
                         "API_KEY_SERVICE_BLOCKED", "BILLING_DISABLED",
                         "User location is not supported")
#: Crawl failure kinds that say "the network" rather than "this site".
NETWORK_FAILURES = frozenset({"http:timeout", "http:connection"})
#: Crawl circuit breaker: when this many of the last :data:`CRAWL_WINDOW`
#: crawls failed at the network level, the local connection is presumed
#: down and the crawl stops without recording those sites as dead.
CRAWL_WINDOW = 20
CRAWL_TRIP_SHARE = 0.8
#: This many network failures in a row, then a site that comes through, look
#: like a short drop rather than dead sites: they are crawled once more, and
#: only one that fails again (with the connection working) is recorded dead.
CRAWL_BURST = 3


# =========================================================================
# Prices and judge settings
# =========================================================================

@dataclass(frozen=True)
class Price:
    """List price of one model in one execution mode, USD per 1M tokens.

    Attributes:
        input: Text input.
        output: Output, thinking tokens included.
        cached: Input served from the context cache.
    """

    input: float
    output: float
    cached: float


@dataclass(frozen=True)
class JudgeModel:
    """Prices and thinking controls of a judge model.

    Attributes:
        standard: Interactive (``generate_content``) price.
        batch: Gemini Batch API price.
        thinking_budget: Whether the model documents ``thinking_budget``.
        thinking_levels: The ``thinking_level`` values it documents.
        sampling: Whether it still takes ``temperature``. Google deprecated
            the sampling parameters for Gemini 3 (2026-07-21) and will reject
            them on upcoming models; such a model is sent none and runs at
            :data:`MODEL_DEFAULT_TEMPERATURE`.
        replaced_by: Set for a model kept only to read and price old runs:
            a new run is refused and names this model instead.
    """

    standard: Price
    batch: Price
    thinking_budget: bool
    thinking_levels: tuple[str, ...] = ()
    sampling: bool = True
    replaced_by: str | None = None


#: Where the prices come from.
PRICE_SOURCE = ("https://ai.google.dev/gemini-api/docs/pricing "
                "(page last updated 2026-10-01, read 2026-10-03; "
                "gemini-3.5-flash-lite added 2026-12-08, at gemini-2.5-flash's "
                "price, which it serves since 2026-12-01)")

#: Judge models a run may use. A model is listed only with its price, so a
#: budget can always be enforced, and with the thinking controls Google
#: documents for ``generate_content``: 2.5 takes ``thinking_budget`` (0 off,
#: -1 dynamic; checked live on gemini-2.5-flash 2026-10-03), Gemini 3 takes
#: ``thinking_level`` (https://ai.google.dev/gemini-api/docs/gemini-3).
#: gemini-2.5-flash is served by gemini-3.5-flash-lite since 2026-12-01 (same
#: price, Gemini-3 controls): its entry only reads and prices old runs.
JUDGE_MODELS: Mapping[str, JudgeModel] = MappingProxyType({
    "gemini-2.5-flash": JudgeModel(
        Price(0.30, 2.50, 0.03), Price(0.15, 1.25, 0.03), thinking_budget=True,
        replaced_by="gemini-3.5-flash-lite"),
    "gemini-2.5-flash-lite": JudgeModel(
        Price(0.10, 0.40, 0.01), Price(0.05, 0.20, 0.01), thinking_budget=True),
    "gemini-3.1-flash-lite": JudgeModel(
        Price(0.25, 1.50, 0.025), Price(0.125, 0.75, 0.0125),
        thinking_budget=False, thinking_levels=THINKING_LEVELS, sampling=False),
    "gemini-3.5-flash-lite": JudgeModel(
        Price(0.30, 2.50, 0.03), Price(0.15, 1.25, 0.03),
        thinking_budget=False, thinking_levels=THINKING_LEVELS, sampling=False),
})


@dataclass(frozen=True)
class JudgeProfile:
    """A judge prompt with its answer shape and post-filter.

    Attributes:
        prompt_path: The prompt template, relative to the app.
        schema_shape: ``judge.response_schema`` shape.
        secondary_floor: Secondary codes the model rates below this level
            are dropped; ``None`` keeps them all.
        model: The judge model the profile was measured with; the app runs
            the ``short`` profile on it.
    """

    prompt_path: str
    schema_shape: str
    secondary_floor: str | None
    model: str


#: The default profile; a run of it stores no profile and keeps its key.
DEFAULT_PROFILE = "standard"

#: Judge profiles the app can switch between (``wz.judge_profile``).
#: ``standard``: prompt V4 on gemini-3.1-flash-lite, test golden 74.2 % with
#: the snippet index. ``short``: the WZ lab's compact prompt for
#: gemini-2.5-flash-lite, test golden 68.0 % at about 40 % of the cost
#: (research/wz2025/KNOWLEDGE.md, lite rounds).
JUDGE_PROFILES: Mapping[str, JudgeProfile] = MappingProxyType({
    DEFAULT_PROFILE: JudgeProfile(PROMPT_PATH, "standard", None,
                                  "gemini-3.1-flash-lite"),
    "short": JudgeProfile(SHORT_PROMPT_PATH, "short", "mittel",
                          "gemini-2.5-flash-lite"),
})


@dataclass(frozen=True)
class TokenUsage:
    """Token counts of one judge response.

    Attributes:
        prompt: ``prompt_token_count``, cached tokens included.
        output: ``candidates_token_count``, the visible answer.
        thinking: ``thoughts_token_count``, billed as output.
        cached: ``cached_content_token_count``, a part of *prompt*.
    """

    prompt: int = 0
    output: int = 0
    thinking: int = 0
    cached: int = 0


@dataclass(frozen=True)
class JudgeSettings:
    """Everything that decides how the judge is asked.

    Attributes:
        model: A key of :data:`JUDGE_MODELS`.
        thinking_budget: Thinking tokens per call (2.5 models); 0 is off.
        thinking_level: Thinking level (Gemini 3 models).
        temperature: Sampling temperature.
        max_output_tokens: Response ceiling, thinking included.
        top_k: Candidates offered to the judge.
        mode: ``interactive`` or ``batch``.
        variant: Free tag that separates otherwise identical runs.
        candidates: How the candidates are ranked and shown
            (:class:`~enrichment.wz_classifier.retrieval.CandidateConfig`).
        profile: A key of :data:`JUDGE_PROFILES`: prompt, answer shape and
            secondary floor.
    """

    model: str
    thinking_budget: int | None = None
    thinking_level: str | None = None
    temperature: float = DEFAULT_TEMPERATURE
    max_output_tokens: int = DEFAULT_MAX_OUTPUT_TOKENS
    top_k: int = DEFAULT_TOP_K
    mode: str = "interactive"
    variant: str = ""
    candidates: CandidateConfig = CandidateConfig()
    profile: str = DEFAULT_PROFILE

    @property
    def judge_profile(self) -> JudgeProfile:
        """The profile's prompt, answer shape and floor."""
        return JUDGE_PROFILES[self.profile]

    @property
    def spec(self) -> JudgeModel:
        """The model's prices and controls.

        Raises:
            ValueError: The model is not in :data:`JUDGE_MODELS`.
        """
        try:
            return JUDGE_MODELS[self.model]
        except KeyError:
            raise ValueError(
                f"no price and thinking controls recorded for {self.model!r}; "
                f"known: {', '.join(sorted(JUDGE_MODELS))}"
            ) from None

    @property
    def price(self) -> Price:
        """The price that applies in this run's execution mode."""
        return self.spec.batch if self.mode == "batch" else self.spec.standard

    def check(self) -> list[str]:
        """Validate the settings.

        Returns:
            Warnings worth printing; empty when nothing is doubtful.

        Raises:
            ValueError: A setting the API would reject or might silently
                ignore, which would make the run quietly incomparable.
        """
        spec = self.spec
        if self.mode not in MODES:
            raise ValueError(f"mode {self.mode!r} is not one of {MODES}")
        if self.profile not in JUDGE_PROFILES:
            raise ValueError(f"judge profile {self.profile!r} is not one of "
                             f"{', '.join(JUDGE_PROFILES)}")
        if (self.thinking_budget is None) == (self.thinking_level is None):
            raise ValueError(
                "set exactly one of --thinking-budget (2.5 models) and "
                "--thinking-level (Gemini 3): the model's default thinking is "
                "not recorded anywhere, and it changes cost several-fold"
            )
        if self.thinking_budget is not None:
            if not spec.thinking_budget:
                raise ValueError(f"{self.model} takes --thinking-level, not "
                                 f"--thinking-budget")
            if self.thinking_budget < -1:
                raise ValueError("thinking budget: -1 is dynamic, 0 is off, "
                                 "anything lower is undefined")
        if self.thinking_level is not None and (
                self.thinking_level not in spec.thinking_levels):
            documented = ", ".join(spec.thinking_levels) or "none"
            raise ValueError(f"{self.model} does not take thinking level "
                             f"{self.thinking_level!r} (documented: {documented})")
        if not 0.0 <= self.temperature <= 2.0:
            raise ValueError(f"temperature {self.temperature} is outside 0-2")
        if not spec.sampling and self.temperature != MODEL_DEFAULT_TEMPERATURE:
            raise ValueError(
                f"{self.model} takes no temperature (Google deprecated it for "
                f"Gemini 3; none is sent and the model runs at "
                f"{MODEL_DEFAULT_TEMPERATURE:g}): omit --temperature")
        if self.max_output_tokens < 256:
            raise ValueError("max_output_tokens below 256 cuts ordinary verdicts")
        if not 2 <= self.top_k <= 50:
            raise ValueError("top_k must be between 2 and 50")
        if len(self.variant) > 40 or not all(
                ch.isalnum() or ch in "._-" for ch in self.variant):
            raise ValueError("variant: at most 40 letters, digits, '.', '_', '-'")
        self.candidates.check(self.top_k)
        warnings = []
        if self.thinks() and self.max_output_tokens < 8192:
            warnings.append(
                f"thinking counts against max_output_tokens: at 4096, "
                f"gemini-2.5-flash with thinking cut 10 % of answers; "
                f"{self.max_output_tokens} may cut answers too")
        return warnings

    def thinks(self) -> bool:
        """Whether the settings let the model think at all."""
        if self.thinking_level is not None:
            return True
        return self.thinking_budget is not None and self.thinking_budget != 0

    def thinking_label(self) -> str:
        """Short rendering for logs, e.g. ``budget 0`` or ``level low``."""
        if self.thinking_level is not None:
            return f"level {self.thinking_level}"
        if self.thinking_budget is not None:
            return f"budget {self.thinking_budget}"
        return "model default"

    def describe(self) -> str:
        """One line naming every setting."""
        tag = f", variant {self.variant}" if self.variant else ""
        if self.profile != DEFAULT_PROFILE:
            tag += f", profile {self.profile}"
        ranking = ("" if self.candidates.is_default
                   else f", candidates {self.candidates.describe()}")
        return (f"{self.model}, thinking {self.thinking_label()}, temperature "
                f"{self.temperature:g}, max_output_tokens "
                f"{self.max_output_tokens}, top_k {self.top_k}{ranking}, "
                f"{self.mode}{tag}")

    def cost_usd(self, usage: TokenUsage) -> float:
        """What one response costs at this mode's list price.

        Args:
            usage: Its token counts.

        Returns:
            USD: uncached input, cached input at the cache rate, and visible
            plus thinking output at the output rate.
        """
        price = self.price
        cached = min(usage.cached, usage.prompt)
        return ((usage.prompt - cached) * price.input + cached * price.cached
                + (usage.output + usage.thinking) * price.output) / 1_000_000

    def worst_case_usd(self, input_tokens: int) -> float:
        """The most one call can cost.

        Args:
            input_tokens: Upper bound on the prompt's tokens.

        Returns:
            USD with no cache discount and the answer at its ceiling.
        """
        price = self.price
        return (input_tokens * price.input
                + self.max_output_tokens * price.output) / 1_000_000

    def generate_config(self, candidates: list[Candidate]):
        """The ``GenerateContentConfig`` of one judge request.

        Args:
            candidates: The candidates offered, best first.

        Returns:
            A ``google.genai.types.GenerateContentConfig`` constraining the
            answer to these candidates.
        """
        shape = self.judge_profile.schema_shape
        # The standard call keeps its one-argument form, which the WZ lab's
        # harness replaces with schema variants of its own.
        schema = (response_schema(candidates) if shape == "standard"
                  else response_schema(candidates, shape))
        return self.generation_config(schema)

    def config_for(self, doc: PreparedDoc):
        """The request configuration for one prepared document.

        The interactive call and the batch renderer both ask this, so a
        line carries exactly what the interactive call would send.
        """
        return self.generate_config(doc.candidates)

    def generation_config(self, schema: dict):
        """The ``GenerateContentConfig`` of a request with this *schema*.

        The single place a request's configuration is built: the
        interactive path sends it, the batch path serialises it through the
        SDK, so both carry the same schema and thinking setting.

        Args:
            schema: The ``response_schema``.

        Returns:
            A ``google.genai.types.GenerateContentConfig``.
        """
        from google.genai import types

        config: dict = {
            "response_mime_type": "application/json",
            "response_schema": schema,
            "max_output_tokens": self.max_output_tokens,
        }
        if self.spec.sampling:
            config["temperature"] = self.temperature
        if self.thinking_budget is not None:
            config["thinking_config"] = types.ThinkingConfig(
                thinking_budget=self.thinking_budget)
        elif self.thinking_level is not None:
            config["thinking_config"] = types.ThinkingConfig(
                thinking_level=self.thinking_level)
        return types.GenerateContentConfig(**config)

    @classmethod
    def from_run(cls, run: Mapping) -> JudgeSettings:
        """Rebuild the settings a stored run was created with.

        Args:
            run: A row of ``list_wz_runs``.

        Returns:
            The settings.
        """
        level = run.get("thinking_level") or None
        return cls(
            model=run["judge_model"],
            thinking_budget=None if level else int(run["thinking_budget"]),
            thinking_level=level,
            temperature=float(run["temperature"]),
            max_output_tokens=int(run.get("max_output_tokens") or 0)
            or DEFAULT_MAX_OUTPUT_TOKENS,
            top_k=int(run["top_k"]),
            mode=run.get("execution_mode") or "interactive",
            variant=run.get("variant") or "",
            candidates=CandidateConfig.from_json(run.get("candidate_config")),
            profile=run.get("judge_profile") or DEFAULT_PROFILE,
        )


def enqueue_tokens(prompt_bytes: int) -> int:
    """Tokens a prompt counts as against the batch enqueued-token cap.

    A deliberate overestimate: :data:`ENQUEUE_BYTES_PER_TOKEN` bytes per
    token, where the pilot's prompts measured about 3.75.

    Args:
        prompt_bytes: The prompt's UTF-8 length.

    Returns:
        Estimated input tokens.
    """
    return math.ceil(prompt_bytes / ENQUEUE_BYTES_PER_TOKEN)


# =========================================================================
# Run identity
# =========================================================================

def text_sha256(text: str) -> str:
    """sha256 of text as read.

    Args:
        text: The text, newlines as Python reads them in text mode.

    Returns:
        Hex digest of its UTF-8 bytes. A file checked out with CRLF (git
        autocrlf on Windows) hashes like the LF original.
    """
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def file_sha256(path: str | Path) -> str:
    """sha256 of a binary file.

    Args:
        path: The file.

    Returns:
        Hex digest of its bytes.
    """
    digest = hashlib.sha256()
    with open(path, "rb") as handle:
        for block in iter(lambda: handle.read(1 << 20), b""):
            digest.update(block)
    return digest.hexdigest()


@dataclass(frozen=True)
class Resources:
    """The files a run reads, loaded once.

    Attributes:
        template: The judge prompt template, as read.
        index: The embedding index.
        index_sha256: sha256 of the index file.
        catalog_sha256: sha256 of ``catalog.json`` as read.
        embedding_config: The vector space queries are embedded in.
        profile: The judge profile whose template was read.
    """

    template: str
    index: WZIndex
    index_sha256: str
    catalog_sha256: str
    embedding_config: EmbeddingConfig
    profile: str = DEFAULT_PROFILE

    @property
    def prompt_sha256(self) -> str:
        """sha256 of the prompt template as read."""
        return text_sha256(self.template)


def load_resources(index_path: str | Path | None = None,
                   profile: str = DEFAULT_PROFILE) -> Resources:
    """Read the prompt template, the catalog hash and the index.

    Args:
        index_path: Index file; the bundled one when omitted.
        profile: Judge profile whose prompt template to read.

    Returns:
        The resources.

    Raises:
        ValueError: The index was built in another embedding space, or the
            profile is unknown.
    """
    from shared.paths import get_resource_path

    if profile not in JUDGE_PROFILES:
        raise ValueError(f"judge profile {profile!r} is not one of "
                         f"{', '.join(JUDGE_PROFILES)}")
    prompt_path = get_resource_path(JUDGE_PROFILES[profile].prompt_path)
    template = Path(prompt_path).read_text(encoding="utf-8")
    catalog = Path(get_resource_path(CATALOG_PATH)).read_text(encoding="utf-8")
    path = Path(index_path) if index_path else Path(get_resource_path(INDEX_PATH))
    index = load_index(path)
    config = EmbeddingConfig()
    index.assert_compatible(config)
    return Resources(template=template, index=index, index_sha256=file_sha256(path),
                     catalog_sha256=text_sha256(catalog), embedding_config=config,
                     profile=profile)


@dataclass(frozen=True)
class RunIdentity:
    """What makes two runs the same run.

    Attributes:
        settings: The judge settings.
        prompt_sha256: sha256 of the prompt template as read.
        catalog_sha256: sha256 of ``catalog.json`` as read.
        embedding_space_key: ``EmbeddingConfig.space_key()``.
        index_sha256: sha256 of the index file.
        classifier_version: :data:`CLASSIFIER_VERSION`.
        wz_version: The classification.
    """

    settings: JudgeSettings
    prompt_sha256: str
    catalog_sha256: str
    embedding_space_key: str
    index_sha256: str
    classifier_version: str = CLASSIFIER_VERSION
    wz_version: str = WZ_VERSION

    @classmethod
    def of(cls, settings: JudgeSettings, resources: Resources) -> RunIdentity:
        """The identity of *settings* over *resources*.

        Raises:
            ValueError: The resources hold another profile's prompt.
        """
        if resources.profile != settings.profile:
            raise ValueError(
                f"the resources hold the {resources.profile!r} prompt, the "
                f"settings ask for the {settings.profile!r} profile: "
                f"load_resources(profile={settings.profile!r})")
        return cls(settings=settings, prompt_sha256=resources.prompt_sha256,
                   catalog_sha256=resources.catalog_sha256,
                   embedding_space_key=resources.embedding_config.space_key(),
                   index_sha256=resources.index_sha256)

    def components(self) -> dict:
        """Every value the key is computed from.

        The candidate config and the judge profile join only when they differ
        from the default, so every run made before they existed keeps its key.
        """
        s = self.settings
        components = {
            "classifier_version": self.classifier_version,
            "wz_version": self.wz_version,
            "judge_model": s.model,
            "thinking_budget": s.thinking_budget,
            "thinking_level": s.thinking_level,
            "temperature": round(float(s.temperature), 6),
            "max_output_tokens": int(s.max_output_tokens),
            "top_k": int(s.top_k),
            "execution_mode": s.mode,
            "variant": s.variant,
            "prompt_sha256": self.prompt_sha256,
            "catalog_sha256": self.catalog_sha256,
            "embedding_space_key": self.embedding_space_key,
            "index_sha256": self.index_sha256,
        }
        stored = s.candidates.to_json()
        if stored is not None:
            components["candidate_config"] = stored
        if s.profile != DEFAULT_PROFILE:
            components["judge_profile"] = s.profile
        return components

    def config_key(self) -> str:
        """sha256 over :meth:`components` as canonical JSON."""
        payload = json.dumps(self.components(), sort_keys=True,
                             separators=(",", ":"))
        return hashlib.sha256(payload.encode("utf-8")).hexdigest()

    def run_fields(self, host: str | None = None, notes: str | None = None) -> dict:
        """The fields ``get_or_create_wz_run`` stores for a new run."""
        s = self.settings
        return {
            "classifier_version": self.classifier_version,
            "wz_version": self.wz_version,
            "judge_model": s.model,
            "thinking_budget": s.thinking_budget or 0,
            "thinking_level": s.thinking_level or "",
            "temperature": float(s.temperature),
            "max_output_tokens": int(s.max_output_tokens),
            "top_k": int(s.top_k),
            "execution_mode": s.mode,
            "variant": s.variant,
            "prompt_sha256": self.prompt_sha256,
            "catalog_sha256": self.catalog_sha256,
            "embedding_space_key": self.embedding_space_key,
            "index_sha256": self.index_sha256,
            "candidate_config": s.candidates.to_json(),
            "judge_profile": None if s.profile == DEFAULT_PROFILE else s.profile,
            "host": host,
            "notes": notes,
        }


# =========================================================================
# Sampling
# =========================================================================

@dataclass(frozen=True)
class Sample:
    """The websites one invocation works on.

    Attributes:
        websites: The websites, in hash order, so an early stop still leaves
            a random, stratified subset done.
        drawn_part: Website -> the scope part it was drawn for.
        allocation: Part -> websites drawn for it.
        size: The requested size, or None for the whole scope.
        seed: Seed of the hash order.
        weights: Normalised part weights, or None for the default.
        scope: The scope drawn from.
    """

    websites: tuple[str, ...]
    drawn_part: Mapping[str, str]
    allocation: Mapping[str, int]
    size: int | None
    seed: int
    weights: Mapping[str, float] | None
    scope: str

    def spec(self) -> dict:
        """The parameters that redraw this sample, for the run's notes."""
        return {"scope": self.scope, "sample": self.size, "seed": self.seed,
                "weights": dict(self.weights) if self.weights else None}

    def digest(self) -> str:
        """sha256 of the drawn websites, sorted: what a redraw must reproduce.

        Recorded in the run's notes next to :meth:`spec`. The same
        parameters draw other websites once the scope's companies change
        (or the sampling code does), and ``report`` must notice.
        """
        return sample_digest(self.websites)


def sample_digest(websites) -> str:
    """sha256 over the sorted websites, one per line."""
    return hashlib.sha256("\n".join(sorted(websites)).encode("utf-8")).hexdigest()


def rank_key(website: str, seed: int) -> str:
    """The hash a website is ordered by: ``md5(website || '|' || seed)``.

    Depends on the website and the seed alone, so the same command draws the
    same sample on any machine, and a larger sample with the same seed and
    weights contains the smaller one.

    Args:
        website: The website.
        seed: The seed.

    Returns:
        Hex digest.
    """
    return hashlib.md5(f"{website}|{seed}".encode("utf-8")).hexdigest()


def parse_part_weights(text: str, parts: Sequence[str]) -> dict[str, float]:
    """Read ``verbaende=0.5,osm_contact=0.5``.

    Args:
        text: The option value.
        parts: The scope's part names.

    Returns:
        Weights normalised to sum to 1; parts not named get 0.

    Raises:
        ValueError: An unknown part, a malformed or negative weight, or no
            positive weight at all.
    """
    weights = {part: 0.0 for part in parts}
    for item in filter(None, (piece.strip() for piece in text.split(","))):
        name, sep, value = item.partition("=")
        name = name.strip()
        if not sep or name not in weights:
            raise ValueError(f"part weight {item!r}: expected one of "
                             f"{', '.join(parts)} as name=weight")
        try:
            weight = float(value)
        except ValueError:
            raise ValueError(f"part weight {item!r} is not a number") from None
        if weight < 0 or math.isnan(weight) or math.isinf(weight):
            raise ValueError(f"part weight {item!r} must be a finite number >= 0")
        weights[name] = weight
    total = sum(weights.values())
    if total <= 0:
        raise ValueError("part weights need at least one positive weight")
    return {part: weight / total for part, weight in weights.items()}


def allocate(size: int, weights: Mapping[str, float],
             capacity: Mapping[str, int],
             order: Sequence[str] | None = None) -> dict[str, int]:
    """Split *size* across parts by weight, capped by what each part holds.

    Largest remainder rounding, so the counts add up to *size* exactly; a
    part that runs out passes its shortfall to the others by weight.

    Ties between equal remainders (5 sites at 50/50) go to the part that
    comes first in *order*, never to whichever key a dict happens to hold
    first: a sample drawn by ``run`` and the same sample drawn again from the
    run's notes (written with sorted keys) must split the same way.

    Args:
        size: Websites wanted.
        weights: Part weights (any scale), in any key order.
        capacity: Websites available per part.
        order: The fixed part order for ties: the scope's part order. Part
            names sorted when omitted.

    Returns:
        Part -> websites to draw.
    """
    order = list(order) if order is not None else sorted(weights)
    rank = {part: order.index(part) if part in order else len(order)
            for part in weights}
    parts = sorted(weights, key=lambda part: (rank[part], part))
    allocation = {part: 0 for part in parts}
    active = {part: weights[part] for part in parts
              if weights[part] > 0 and capacity.get(part)}
    remaining = size
    while remaining > 0 and active:
        total = sum(active.values())
        shares = {part: remaining * w / total for part, w in active.items()}
        floors = {part: int(math.floor(share)) for part, share in shares.items()}
        left = remaining - sum(floors.values())
        ties = sorted(active, key=lambda part: (-(shares[part] - floors[part]),
                                                rank[part], part))
        for part in ties[:left]:
            floors[part] += 1
        progress = 0
        for part, want in floors.items():
            take = min(want, capacity[part] - allocation[part])
            allocation[part] += take
            progress += take
        remaining -= progress
        active = {part: w for part, w in active.items()
                  if allocation[part] < capacity[part]}
        if progress == 0:
            break
    return allocation


def draw_sample(website_parts: Mapping[str, Sequence[str]], parts: Sequence[str],
                size: int | None, seed: int,
                weights: Mapping[str, float] | None = None,
                scope: str = DEFAULT_SCOPE) -> Sample:
    """Draw a deterministic sample, stratified by scope part.

    Each part's websites are ordered by :func:`rank_key` and the first ones
    taken, the number per part set by :func:`allocate`. A website in two
    parts is drawn once, for the first part that reaches it; if that leaves
    the sample short, the next websites in hash order fill it.

    Args:
        website_parts: Website -> parts, from
            ``WzStore.get_wz_scope_website_parts``.
        parts: The scope's part names, in order.
        size: Websites wanted, or None for all.
        seed: Seed of the hash order.
        weights: Part weights; None means proportional to the parts' sizes.
        scope: The scope's name, recorded on the sample.

    Returns:
        The sample.

    Raises:
        ValueError: *size* is below 1.
    """
    ordered = sorted(website_parts, key=lambda w: (rank_key(w, seed), w))
    first_part = {w: next((p for p in parts if p in website_parts[w]), "")
                  for w in ordered}
    if size is None or size >= len(ordered):
        if size is not None and size < 1:
            raise ValueError("--sample must be at least 1")
        return Sample(websites=tuple(ordered), drawn_part=first_part,
                      allocation=dict(Counter(first_part.values())), size=size,
                      seed=seed, weights=dict(weights) if weights else None,
                      scope=scope)
    if size < 1:
        raise ValueError("--sample must be at least 1")

    capacity = {part: sum(1 for w in ordered if part in website_parts[w])
                for part in parts}
    plan = allocate(size, weights or capacity, capacity, order=parts)
    taken: dict[str, str] = {}
    for part in parts:
        need = plan.get(part, 0)
        for website in ordered:
            if need <= 0:
                break
            if part in website_parts[website] and website not in taken:
                taken[website] = part
                need -= 1
    for website in ordered:
        if len(taken) >= size:
            break
        taken.setdefault(website, first_part[website])
    websites = tuple(w for w in ordered if w in taken)
    return Sample(websites=websites, drawn_part=taken,
                  allocation=dict(Counter(taken.values())), size=size, seed=seed,
                  weights=dict(weights) if weights else None, scope=scope)


def sample_for(db, scope: str, size: int | None, seed: int,
               weights_text: str | None) -> Sample:
    """Draw the sample of a command line's sampling options.

    Args:
        db: A connected manager.
        scope: Scope name.
        size: ``--sample``.
        seed: ``--seed``.
        weights_text: ``--part-weights``.

    Returns:
        The sample.
    """
    wz = WzStore(db)
    parts = [name for name, _ in scope_parts(scope)]
    weights = parse_part_weights(weights_text, parts) if weights_text else None
    return draw_sample(wz.get_wz_scope_website_parts(scope), parts, size, seed,
                       weights, scope)


# =========================================================================
# Crawl stage
# =========================================================================

@dataclass
class CrawlSummary:
    """What the crawl stage did.

    Attributes:
        considered: Websites of the sample.
        cached: Of those, already in ``site_crawl_cache``.
        crawled: Crawls that returned a document.
        stored: Documents written to the cache.
        store_failed: Documents the cache refused.
        crashed: Crawls that raised.
        statuses: Document status -> count.
        seconds: Wall time.
        stopped: The stage ended before its queue did.
        reason: Why it stopped early, if it did.
        not_recorded: Sites that failed at the network level while the
            connection looked down; they are not recorded as dead, so a
            later run crawls them again.
        requeued: Sites crawled a second time because they failed in a burst
            of network failures (see :data:`CRAWL_BURST`).
        network_down: It stopped because the connection looked down (the
            circuit breaker), not because it was asked to or the cache
            failed; the pipeline waits and crawls on.
    """

    considered: int = 0
    cached: int = 0
    crawled: int = 0
    stored: int = 0
    store_failed: int = 0
    crashed: int = 0
    statuses: Counter = field(default_factory=Counter)
    seconds: float = 0.0
    stopped: bool = False
    reason: str = ""
    not_recorded: int = 0
    requeued: int = 0
    network_down: bool = False


def crawl_workers_for(requested: int) -> int:
    """Clamp a requested crawl worker count to ``1 .. MAX_CRAWL_WORKERS``."""
    workers = max(1, min(int(requested), MAX_CRAWL_WORKERS))
    if workers < requested:
        logger.warning("crawl workers capped at %d (asked for %d): the native "
                       "HTML parser segfaults above that", workers, requested)
    return workers


def _safe_crawl(crawl_fn: Callable, website: str, config) -> tuple:
    """Run one crawl on a worker thread; never raises.

    Args:
        crawl_fn: ``crawler.crawl`` or a stand-in.
        website: The website.
        config: The ``ExtractConfig``.

    Returns:
        ``(document, None)`` or ``(None, exception)``.
    """
    try:
        return crawl_fn(website, config), None
    except Exception as exc:  # noqa: BLE001 - one site must not end the stage
        return None, exc


def crawl_stage(db, websites: Sequence[str], *, workers: int = DEFAULT_CRAWL_WORKERS,
                extract_config=None, crawl_fn: Callable | None = None,
                stop_event: threading.Event | None = None,
                progress: Callable[[dict], None] | None = None,
                recrawl: bool = False,
                breaker: bool | None = None) -> CrawlSummary:
    """Crawl the websites that have no cache row; store on this thread.

    Args:
        db: A connected manager.
        websites: The sample.
        workers: Fetch threads, capped at :data:`MAX_CRAWL_WORKERS`.
        extract_config: ``ExtractConfig``; defaults with Playwright off.
        crawl_fn: The crawler; ``site_extractor.crawler.crawl`` by default.
        stop_event: Set to stop: no new crawls start, the ones in flight are
            stored.
        progress: Called per stored document with a dict.
        recrawl: Crawl every website again, cached or not (the pipeline's
            one retry of dead sites). Every result is stored and the circuit
            breaker is off: these sites are recorded dead already, so most
            failing again is the expected outcome, not an outage, and a site
            that fails again only stays what it was.
        breaker: Hold back network-level failures and stop when most recent
            crawls fail that way (the connection looks down). Defaults to
            off with *recrawl*, on otherwise; the pipeline turns it off once
            it has checked that the internet works.

    Returns:
        What happened.
    """
    from enrichment.site_extractor.cache import store
    from enrichment.site_extractor.models import ExtractConfig

    if crawl_fn is None:
        from enrichment.site_extractor.crawler import crawl as crawl_fn
    config = extract_config or ExtractConfig(use_playwright=False)
    stop_event = stop_event or threading.Event()
    width = crawl_workers_for(workers)
    breaker = (not recrawl) if breaker is None else breaker
    started = time.monotonic()
    summary = CrawlSummary(considered=len(websites))
    pending = (list(dict.fromkeys(websites)) if recrawl
               else db.site_crawl.filter_uncrawled_websites(list(websites)))
    summary.cached = summary.considered - len(pending)
    if not pending:
        return summary
    logger.info("crawling %d websites with %d workers (%d already cached)",
                len(pending), width, summary.cached)
    # Circuit breaker: a site that fails at the network level is held back
    # until a site comes through, which proves the connection works. When
    # most of the recent window fails that way, the local network is presumed
    # down: the crawl stops and the held-back sites stay uncrawled instead of
    # being recorded as dead, so a later run crawls them again.
    window: deque[bool] = deque(maxlen=min(CRAWL_WINDOW, len(pending)))
    trip_at = max(3, math.ceil(CRAWL_TRIP_SHARE * window.maxlen))
    held_back: list = []
    retried: set[str] = set()
    tripped = False
    failures_in_a_row = 0

    def keep(doc) -> None:
        nonlocal failures_in_a_row
        if store(db, doc):
            summary.stored += 1
            failures_in_a_row = 0
            return
        summary.store_failed += 1
        failures_in_a_row += 1
        if failures_in_a_row >= 5 and not summary.stopped:
            summary.stopped = True
            summary.reason = "5 crawl cache writes in a row failed"
            logger.error("5 crawl cache writes in a row failed; stopping the crawl")

    with ThreadPoolExecutor(max_workers=width, thread_name_prefix="wz-crawl") as pool:
        in_flight: dict[Future, str] = {}
        position = 0
        while position < len(pending) or in_flight:
            if stop_event.is_set() and not summary.stopped:
                summary.stopped = True
                summary.reason = "interrupted"
                logger.warning("stopping the crawl: waiting for %d sites in "
                               "flight", len(in_flight))
            while (not summary.stopped and position < len(pending)
                   and len(in_flight) < width):
                website = pending[position]
                in_flight[pool.submit(_safe_crawl, crawl_fn, website, config)] = website
                position += 1
            if not in_flight:
                break
            done, _ = wait(list(in_flight), timeout=0.5, return_when=FIRST_COMPLETED)
            for future in done:
                website = in_flight.pop(future)
                doc, error = future.result()
                if doc is None:
                    summary.crashed += 1
                    logger.warning("crawl of %s raised: %s", website, error)
                    continue
                summary.crawled += 1
                summary.statuses[doc.status] += 1
                network_dead = (breaker and doc.status == "dead"
                                and doc.fetch_method in NETWORK_FAILURES)
                window.append(network_dead)
                if network_dead:
                    held_back.append(doc)
                elif not tripped:
                    keep(doc)
                    for genuine in held_back:
                        if len(held_back) >= CRAWL_BURST and (
                                genuine.website not in retried):
                            # A short drop: crawl it again, do not count it.
                            retried.add(genuine.website)
                            pending.append(genuine.website)
                            summary.crawled -= 1
                            summary.statuses.subtract([genuine.status])
                            summary.statuses += Counter()  # drop zero counts
                            summary.requeued += 1
                        else:
                            keep(genuine)
                    held_back.clear()
                else:
                    keep(doc)
                if (not tripped and len(window) == window.maxlen
                        and sum(window) >= trip_at):
                    tripped = True
                    summary.stopped = summary.network_down = True
                    summary.reason = (f"{sum(window)} of the last {len(window)} "
                                      f"sites failed at the network level: the "
                                      f"connection looks down")
                    logger.error("stopping the crawl: %s; those sites are not "
                                 "recorded as dead", summary.reason)
                if progress:
                    progress({"stage": "crawl", "website": website,
                              "status": doc.status, "done": summary.crawled,
                              "total": len(pending)})
                if summary.crawled % 50 == 0:
                    rate = summary.crawled / max(time.monotonic() - started, 1e-6)
                    logger.info("crawled %d/%d (%.1f sites/s)", summary.crawled,
                                len(pending), rate)
    if tripped:
        summary.not_recorded = len(held_back)
    else:
        # Nothing came through after these to show the connection works.
        burst = len(held_back) >= CRAWL_BURST
        for doc in held_back:
            if burst and doc.website not in retried:
                summary.not_recorded += 1
            else:
                keep(doc)
    summary.seconds = time.monotonic() - started
    return summary


# =========================================================================
# Errors, retries, budget
# =========================================================================

@dataclass(frozen=True)
class RetryPolicy:
    """Backoff for failures that provably were not billed.

    Attributes:
        retries: Retries after the first attempt.
        base_delay: Seconds before the first retry; doubles each time.
        max_delay: Ceiling on one delay.
        jitter: Up to this share of the delay is added at random, so workers
            that were rate limited together do not retry together.
    """

    retries: int = 5
    base_delay: float = 2.0
    max_delay: float = 60.0
    jitter: float = 0.25

    def delay(self, attempt: int) -> float:
        """Seconds to wait before retry number *attempt* (0-based)."""
        base = min(self.max_delay, self.base_delay * (2 ** attempt))
        return base + base * self.jitter * random.random()


def classify_error(exc: BaseException) -> str:
    """Sort a failed API call by what it says about billing.

    Args:
        exc: What the SDK raised.

    Returns:
        :data:`RATE_LIMITED` (HTTP 429 / RESOURCE_EXHAUSTED: refused, not
        billed), :data:`NOT_SENT` (the connection never carried the
        request), :data:`SERVER_BUSY` (a 5xx answer: the server failed, not
        billed, worth retrying later), :data:`FATAL` (401/403/404, or a 400
        that refuses the key or the account: every call will fail) or
        :data:`FAILED` (anything else: a read error, which may have been
        billed, or a 400 about this request).
    """
    try:
        import httpx
    except ImportError:  # pragma: no cover - httpx ships with google-genai
        httpx = None
    if httpx is not None and isinstance(
            exc, (httpx.ConnectError, httpx.ConnectTimeout, httpx.PoolTimeout)):
        return NOT_SENT
    code = getattr(exc, "code", None)
    status = str(getattr(exc, "status", "") or "")
    try:
        from google.genai import errors
        api_error = isinstance(exc, errors.APIError)
    except ImportError:  # pragma: no cover
        api_error = False
    if api_error or isinstance(code, int):
        if code == 429 or status == "RESOURCE_EXHAUSTED":
            return RATE_LIMITED
        if code in (401, 403, 404) or status in ("UNAUTHENTICATED",
                                                 "PERMISSION_DENIED"):
            return FATAL
        if code == 400 and any(marker in str(exc)
                               for marker in _AUTH_FAILURE_MARKERS):
            return FATAL
        if isinstance(code, int) and code >= 500:
            return SERVER_BUSY
    return FAILED


def billed_on_failure(exc: BaseException) -> bool:
    """Whether a failed call may still have been billed.

    The server answering with an error status bills nothing; a transport
    failure after the request left (read timeout, reset) may have.

    Args:
        exc: What the call raised.

    Returns:
        True unless the server answered with an error status.
    """
    try:
        from google.genai import errors
        return not isinstance(exc, errors.APIError)
    except ImportError:  # pragma: no cover
        return True


def refused_by_server(exc: BaseException) -> bool:
    """Whether the server answered with a 4xx, so the request had no effect.

    Only then may a caller conclude that a create call created nothing. A
    5xx or a transport failure says nothing about what happened on the
    server side.

    Args:
        exc: What the call raised.

    Returns:
        True for an API error with a 4xx status.
    """
    code = getattr(exc, "code", None)
    try:
        from google.genai import errors
        api_error = isinstance(exc, errors.APIError)
    except ImportError:  # pragma: no cover
        api_error = False
    return api_error and isinstance(code, int) and 400 <= code < 500


class Halt(Exception):
    """A stage ends early.

    Attributes:
        status: The ``finish_wz_run`` status it implies.
        reason: Why, for the log and the summary.
    """

    def __init__(self, status: str, reason: str) -> None:
        """Record why.

        Args:
            status: ``stopped``, ``quota_exhausted`` or ``failed``.
            reason: Human-readable cause.
        """
        super().__init__(reason)
        self.status = status
        self.reason = reason


class BudgetReached(Halt):
    """The budget cannot pay for the next step; nothing failed.

    The pipeline keeps crawling (free) after one and stops only when nothing
    else can move; every other caller treats it as the ``stopped`` it is.
    """

    def __init__(self, reason: str) -> None:
        """Record why.

        Args:
            reason: Human-readable cause.
        """
        super().__init__("stopped", reason)


class QuotaDayHalt(Halt):
    """Every Gemini entry has used up its daily quota.

    The pipeline ends the run with it instead of waiting for the next tick:
    nothing can be sent before the reset.

    Attributes:
        reset_at: Epoch seconds when the first entry is usable again.
    """

    def __init__(self, reset_at: float) -> None:
        """Record when the first entry comes back.

        Args:
            reset_at: Epoch seconds (midnight Pacific time).
        """
        at = datetime.fromtimestamp(reset_at).strftime("%H:%M")
        super().__init__("quota_exhausted", tr(K.common.ai_wz_quota_day, time=at))
        self.reset_at = reset_at


def llm_halt(exc: LLMError, what: str) -> Halt | None:
    """The halt a failure of the LLM client's engine means for a WZ stage.

    Args:
        exc: What :meth:`GeminiKeys.run` raised.
        what: The step, for the reason (``"embedding"``, ``"judge job"``).

    Returns:
        A halt for Stop, for every Gemini entry out (daily quota:
        :class:`QuotaDayHalt` with the earliest reset; key or model: failed)
        and for ten minutes of limits (``quota_exhausted``) or outages
        (``stopped``); None when only this request failed.
    """
    if exc.kind is ErrorKind.STOPPED:
        return Halt("stopped", "interrupted")
    if isinstance(exc, AllEntriesOut):
        if exc.earliest_reset is not None:
            return QuotaDayHalt(exc.earliest_reset)
        return Halt("failed", f"{what}: no Gemini entry can answer ({exc.db_message})")
    if exc.kind is ErrorKind.STALLED and exc.cause in RATE_KINDS:
        return Halt("quota_exhausted", f"{what} rate limited for ten minutes on every "
                                       f"Gemini entry: {exc.db_message}")
    if exc.kind is ErrorKind.STALLED:
        return Halt("stopped", f"the {what} service keeps failing; run again later: "
                               f"{exc.db_message}")
    return None


class Ledger:
    """Budget accounting of one invocation, on one thread.

    Attributes:
        budget_usd: The cap, or None for none.
        spent_usd: Cost of responses received and texts embedded.
        uncertain_usd: Worst case of calls that failed after they were sent.
        reserved_usd: Worst case of the calls in flight.
    """

    def __init__(self, budget_usd: float | None) -> None:
        """Start empty.

        Args:
            budget_usd: The cap, or None.
        """
        self.budget_usd = budget_usd
        self.spent_usd = 0.0
        self.uncertain_usd = 0.0
        self.reserved_usd = 0.0

    def committed(self) -> float:
        """Spent, possibly spent, and reserved."""
        return self.spent_usd + self.uncertain_usd + self.reserved_usd

    def affordable(self, cost: float) -> bool:
        """Whether *cost* more stays within the budget."""
        if self.budget_usd is None:
            return True
        return self.committed() + cost <= self.budget_usd + 1e-12

    def reserve(self, cost: float) -> None:
        """Hold *cost* for a call about to be sent."""
        self.reserved_usd += cost

    def release(self, cost: float) -> None:
        """Free the reservation of a call that came back."""
        self.reserved_usd = max(0.0, self.reserved_usd - cost)

    def spend(self, cost: float) -> None:
        """Record money spent."""
        self.spent_usd += cost

    def spend_uncertain(self, cost: float) -> None:
        """Record money that may have been spent."""
        self.uncertain_usd += cost


@dataclass
class Usage:
    """Run counters not yet added to ``wz_runs``.

    Attributes mirror ``WzStore.add_wz_run_usage``.
    """

    sites_coded: int = 0
    sites_refused: int = 0
    sites_failed: int = 0
    sites_reused: int = 0
    prompt_tokens: int = 0
    output_tokens: int = 0
    thinking_tokens: int = 0
    cached_tokens: int = 0
    embed_chars: int = 0
    cost_usd: float = 0.0

    def add_tokens(self, usage: TokenUsage | None, cost: float) -> None:
        """Count one response."""
        if usage is not None:
            self.prompt_tokens += usage.prompt
            self.output_tokens += usage.output
            self.thinking_tokens += usage.thinking
            self.cached_tokens += usage.cached
        self.cost_usd += cost

    def count(self, outcome: str, reused: bool = False) -> None:
        """Count one stored verdict."""
        if reused:
            self.sites_reused += 1
        elif outcome == "coded":
            self.sites_coded += 1
        elif outcome == "refused":
            self.sites_refused += 1
        else:
            self.sites_failed += 1

    def delta(self) -> dict:
        """The non-zero counters, for ``add_wz_run_usage``."""
        values = {name: getattr(self, name) for name in (
            "sites_coded", "sites_refused", "sites_failed", "sites_reused",
            "prompt_tokens", "output_tokens", "thinking_tokens", "cached_tokens",
            "embed_chars", "cost_usd")}
        return {name: value for name, value in values.items() if value}

    def merge(self, other: Usage) -> None:
        """Add another set of counters to this one."""
        for name, value in other.delta().items():
            setattr(self, name, getattr(self, name) + value)


def rollback_quietly(db) -> None:
    """Roll back the shared connection after an interrupt.

    The manager's WZ helpers roll back on any ``BaseException`` themselves;
    other manager calls (``upsert_site_crawl``, ``get_site_crawl``) catch
    only ``Exception``. A KeyboardInterrupt inside one of those can leave a
    transaction open, and the next commit would publish its half. Rolling
    back first makes the next write start clean.

    Args:
        db: The manager.
    """
    conn = getattr(db, "conn", None)
    if conn is None:
        return
    try:
        conn.rollback()
    except Exception:  # noqa: BLE001 - best effort on a broken connection
        pass


#: Seconds before the first retry of a WZ write that found the database busy.
BUSY_RETRY_SECONDS = 5.0
#: Tries of a WZ write that keeps finding the database busy.
BUSY_ATTEMPTS = 4


def retry_busy(operation: Callable, *args, **kwargs):
    """Run a WZ write, backing off while another session holds its lock.

    ``WzStore`` raises ``WZBusyError`` after a full rollback when a lock
    wait runs out (``WZ_LOCK_TIMEOUT``): nothing was written, so the same
    call with the same batch is simply repeated.

    Args:
        operation: The bound ``WzStore`` method.
        *args: Its positional arguments.
        **kwargs: Its keyword arguments.

    Returns:
        What *operation* returns.

    Raises:
        WZBusyError: Still busy after :data:`BUSY_ATTEMPTS` tries.
    """
    for attempt in range(BUSY_ATTEMPTS):
        try:
            return operation(*args, **kwargs)
        except WZBusyError as exc:
            if attempt == BUSY_ATTEMPTS - 1:
                raise
            delay = BUSY_RETRY_SECONDS * (2 ** attempt)
            logger.warning("database busy (%s); same write again in %.0fs",
                           exc, delay)
            time.sleep(delay)
    raise AssertionError("unreachable")  # pragma: no cover


# =========================================================================
# Documents for the judge (shared by both modes)
# =========================================================================

@dataclass
class PreparedDoc:
    """One document ready for the judge.

    Attributes:
        website: The website.
        content_hash: Its document's hash.
        text: ``assembled_text``.
        language: Detected language, recomputed when the cache lacks it.
        candidates: Retrieved candidates offered to the judge, best first.
        score_margin: Cosine of candidate 1 minus candidate 2.
        prompt: The rendered prompt.
        input_tokens_max: Upper bound on the prompt's tokens.
    """

    website: str
    content_hash: str
    text: str = ""
    language: str = ""
    candidates: list[Candidate] = field(default_factory=list)
    score_margin: float | None = None
    input_sha256: str = ""
    prompt: str = ""
    input_tokens_max: int = 0


@dataclass
class ChunkPlan:
    """One queue chunk, prepared.

    Attributes:
        docs: Documents to judge.
        reused: Copies of the run's verdicts for identical documents, ready
            to store.
        failed: Error results that cost nothing (unreadable document,
            embedding failure), ready to store.
        embed_chars: Characters embedded.
        embed_usd: What embedding cost.
        halt: Why preparing stopped early, if it did.
    """

    docs: list[PreparedDoc] = field(default_factory=list)
    reused: list[dict] = field(default_factory=list)
    failed: list[dict] = field(default_factory=list)
    embed_chars: int = 0
    embed_usd: float = 0.0
    halt: Halt | None = None


def chunked(items: Sequence, size: int) -> Iterator[list]:
    """Consecutive slices of at most *size* items."""
    for start in range(0, len(items), size):
        yield list(items[start:start + size])


_SURROGATE = re.compile("[\ud800-\udfff]")


def clean_text(value: object) -> str | None:
    """Make text from a model or an API storable in PostgreSQL.

    PostgreSQL text cannot hold NUL, and a lone surrogate (a JSON
    ``"\\ud800"`` with no partner decodes to one) cannot be encoded as UTF-8.
    Either one in one verdict made a whole store batch fail: interactive runs
    paid for answers they could not store and paid again on every resume.

    Args:
        value: Text, or None.

    Returns:
        The text without NUL and with each lone surrogate replaced by U+FFFD;
        None stays None.
    """
    if value is None:
        return None
    text = str(value)
    if "\x00" in text:
        text = text.replace("\x00", "")
    return _SURROGATE.sub("�", text)


def error_result(website: str, content_hash: str, error: str,
                 language: str = "") -> dict:
    """An ``error`` result for ``store_wz_results``."""
    return {"website": website, "content_hash": content_hash, "outcome": "error",
            "language": language, "error": clean_text(error)[:500]}


def copy_verdict(source: dict, website: str) -> dict:
    """A verdict for another website with the same document.

    Args:
        source: A coded or refused result in ``store_wz_results`` shape.
        website: The website it is copied to.

    Returns:
        The copy; token counts stay with the source, which was billed.
    """
    copied = {key: value for key, value in source.items()
              if key not in ("prompt_tokens", "output_tokens", "thinking_tokens")}
    copied["website"] = website
    return copied


class DocumentSource:
    """Turns queue chunks into documents the judge can be asked about.

    Shared by both execution modes, so an interactive call and a batch line
    are built from the same document, candidates and prompt.
    """

    def __init__(self, db, run_id: int, settings: JudgeSettings,
                 resources: Resources, embedder, ledger: Ledger,
                 policy: RetryPolicy | None = None,
                 stop_event: threading.Event | None = None,
                 keys: GeminiKeys | None = None) -> None:
        """Bind the run.

        Args:
            db: A connected manager.
            run_id: The run.
            settings: Judge settings (top_k).
            resources: Template and index.
            embedder: A ``GeminiEmbedder`` (or the same interface).
            ledger: Budget the embedding cost is charged to.
            policy: Kept for the callers; the embedding waits are the
                LLM client's (minute limit: the server's ``retryDelay``).
            stop_event: Ends every wait.
            keys: The Gemini entries the embeddings go through; the
                embedder's own client as one entry when omitted.
        """
        self.db = db
        self.wz = WzStore(db)
        self.run_id = run_id
        self.settings = settings
        self.resources = resources
        self.embedder = embedder
        self.ledger = ledger
        self.policy = policy or RetryPolicy()
        self.stop_event = stop_event or threading.Event()
        self.keys = keys or as_keys(embedder.client)
        self._failed_embeds = 0

    def prepare(self, websites: list[str]) -> ChunkPlan:
        """Read a chunk of the queue and prepare it.

        Args:
            websites: Websites to look at; only those in the run's queue
                come back.

        Returns:
            The plan. A halt (budget, quota, broken key) is returned in it,
            so what was prepared before it is not lost.
        """
        from enrichment.site_extractor.assemble import detect_language
        from enrichment.site_extractor.cache import from_json

        plan = ChunkPlan()
        pending: list[PreparedDoc] = []
        for row in self.wz.get_wz_docs_to_classify(websites, self.run_id):
            content_hash = row.get("content_hash") or ""
            doc = from_json(row.get("compact_doc") or "")
            text = doc.assembled_text if doc is not None else ""
            if not text.strip():
                plan.failed.append(error_result(
                    row["website"], content_hash, "unreadable cached document"))
                continue
            language = (doc.language or detect_language(text) or "").strip()
            pending.append(PreparedDoc(website=row["website"],
                                       content_hash=content_hash, text=text,
                                       language=language))
        hashes = [doc.content_hash for doc in pending if doc.content_hash]
        reusable = (self.wz.get_wz_reusable_results(self.run_id, hashes)
                    if hashes else {})
        fresh = []
        for doc in pending:
            source = reusable.get(doc.content_hash) if doc.content_hash else None
            if source is not None:
                plan.reused.append(copy_verdict(source, doc.website))
            else:
                fresh.append(doc)
        try:
            ready = self._attach_candidates(fresh, plan)
        except Halt as halt:
            plan.halt = halt
            return plan
        template = self.resources.template
        for doc in ready:
            doc.prompt = build_prompt(doc.text, doc.candidates,
                                      doc.language or "unbekannt", template=template,
                                      detailed=self.settings.candidates.detailed)
            doc.input_tokens_max = (len(doc.prompt.encode("utf-8"))
                                    + PROMPT_OVERHEAD_TOKENS)
            plan.docs.append(doc)
        return plan

    def _attach_candidates(self, docs: list[PreparedDoc],
                           plan: ChunkPlan) -> list[PreparedDoc]:
        """Give every document its candidates: cached, else embedded.

        Args:
            docs: Documents without candidates.
            plan: Collects embedding failures and cost.

        Returns:
            The documents that have candidates now.

        Raises:
            Halt: The budget cannot cover the embedding, the quota is gone,
                or the key is refused.
        """
        if not docs:
            return []
        top_k = self.settings.top_k
        depth = self.settings.candidates.vector_depth(top_k)
        space = self.resources.embedding_config.space_key()
        index_sha = self.resources.index_sha256
        cached = self.wz.get_wz_retrieval([d.website for d in docs], space, index_sha)
        ranked: dict[str, list[tuple[str, float]]] = {}
        need: dict[str, str] = {}
        for doc in docs:
            hit = cached.get(doc.website)
            if hit is not None and len(hit) >= depth:
                ranked[doc.website] = hit
            else:
                need.setdefault(doc.content_hash or f"site:{doc.website}", doc.text)
        fresh: dict[str, list[tuple[str, float]]] = {}
        failed_keys: dict[str, str] = {}
        keys = list(need)
        batch = self.resources.embedding_config.batch_size
        for start in range(0, len(keys), batch):
            part = keys[start:start + batch]
            texts = [need[key] for key in part]
            try:
                vectors = self._embed(texts, plan)
            except _EmbedFailed as exc:
                for key in part:
                    failed_keys[key] = f"embedding failed: {exc}"
                continue
            for key, vector in zip(part, vectors):
                hits = self.resources.index.search(
                    vector, max(depth, RETRIEVAL_CACHE_K))
                fresh[key] = [(hit.code, hit.score) for hit in hits]
        to_store = []
        ready = []
        for doc in docs:
            key = doc.content_hash or f"site:{doc.website}"
            if doc.website in ranked:
                pairs = ranked[doc.website]
            elif key in fresh:
                pairs = fresh[key]
                if doc.content_hash:
                    to_store.append({
                        "website": doc.website, "content_hash": doc.content_hash,
                        "embedding_space_key": space, "index_sha256": index_sha,
                        "candidates": pairs})
            else:
                plan.failed.append(error_result(
                    doc.website, doc.content_hash,
                    failed_keys.get(key, "no candidates"), doc.language))
                continue
            doc.candidates = [Candidate(code, _title(code), score)
                              for code, score in self._rank(doc, pairs)
                              if get_node(code)]
            if len(pairs) >= 2:
                # The retriever's own confidence: the vector ranking's margin,
                # whatever the fusion did to the order.
                doc.score_margin = round(pairs[0][1] - pairs[1][1], 4)
            ready.append(doc)
        if to_store:
            self.wz.store_wz_retrieval(to_store)
        return ready

    def _rank(self, doc: PreparedDoc,
              vector: list[tuple[str, float]]) -> list[tuple[str, float]]:
        """The run's top_k candidates from a document's vector ranking.

        Args:
            doc: The document (its text feeds the lexical side).
            vector: ``(code, cosine)``, best first.

        Returns:
            ``(code, cosine)`` best first: the vector ranking itself, or its
            fusion with the lexical ranking for a hybrid run.
        """
        config = self.settings.candidates
        top_k = self.settings.top_k
        if config.mode != "hybrid":
            return vector[:top_k]
        depth = config.vector_depth(top_k)
        lexical = default_lexical_index().rank(doc.text, depth)
        return fuse(vector[:depth], lexical, config, top_k)

    def _embed(self, texts: list[str], plan: ChunkPlan):
        """Embed one API batch over the Gemini entries (LLM client's retry engine).

        A minute limit waits the server's ``retryDelay`` or moves to the next
        entry; Stop ends every wait.

        Args:
            texts: At most one API batch of documents.
            plan: Collects the cost.

        Returns:
            Unit vectors, one per text.

        Raises:
            Halt: Budget, Stop, every entry out (daily quota), or
                ten minutes of limits or outages.
            _EmbedFailed: This batch failed otherwise.
        """
        model = self.resources.embedding_config.model
        worst = (sum(len(text.encode("utf-8")) for text in texts)
                 * price_per_1m_tokens(model) / 1_000_000)
        if not self.ledger.affordable(worst):
            raise BudgetReached(f"budget ${self.ledger.budget_usd:.2f} reached "
                                f"before embedding")
        before_chars = self.embedder.usage.characters
        before_cost = self.embedder.usage.estimated_cost_usd(model)
        try:
            vectors = self.keys.run(lambda entry: self.embedder.embed_queries(
                texts, client=self.keys.client(entry)), self.stop_event)
        except Exception as exc:  # noqa: BLE001 - sorted below
            halt = llm_halt(exc, "embedding") if isinstance(exc, LLMError) else None
            if halt is not None:
                raise halt from exc
            self._failed_embeds += 1
            if self._failed_embeds >= 2:
                raise Halt("failed", f"embedding failed twice in a row: "
                                     f"{type(exc).__name__}: {exc}") from exc
            raise _EmbedFailed(f"{type(exc).__name__}: {exc}") from exc
        self._failed_embeds = 0
        chars = self.embedder.usage.characters - before_chars
        cost = self.embedder.usage.estimated_cost_usd(model) - before_cost
        plan.embed_chars += chars
        plan.embed_usd += cost
        self.ledger.spend(cost)
        return vectors


class _EmbedFailed(Exception):
    """One embedding batch failed in a way worth recording per document."""


def _title(code: str) -> str:
    """Official title of a code, ``""`` when unknown."""
    node = get_node(code)
    return node.title if node else ""


# =========================================================================
# Reading a judge response (shared by both modes)
# =========================================================================

def usage_of(response) -> TokenUsage | None:
    """Token counts of a response, or None when it reports none."""
    meta = getattr(response, "usage_metadata", None)
    if meta is None:
        return None
    return TokenUsage(
        prompt=int(getattr(meta, "prompt_token_count", 0) or 0),
        output=int(getattr(meta, "candidates_token_count", 0) or 0),
        thinking=int(getattr(meta, "thoughts_token_count", 0) or 0),
        cached=int(getattr(meta, "cached_content_token_count", 0) or 0),
    )


def finish_reason_of(response) -> str:
    """Why generation stopped, e.g. ``STOP`` or ``MAX_TOKENS``; ``""`` if unknown."""
    candidates = getattr(response, "candidates", None) or []
    reason = getattr(candidates[0], "finish_reason", None) if candidates else None
    return str(getattr(reason, "name", reason) or "")


def text_of(response) -> str | None:
    """The response's answer text; None when it holds none.

    A thinking model that spends ``max_output_tokens`` before answering
    returns a response whose ``text`` is None.
    """
    try:
        return response.text
    except Exception:  # noqa: BLE001 - an unreadable response is an error result
        return None


def read_reply(doc: PreparedDoc, response, settings: JudgeSettings,
               ) -> tuple[dict, TokenUsage | None, float]:
    """Turn one judge response into a ``store_wz_results`` dict.

    The same path for an interactive response and a batch result line:
    ``parse_verdict`` and ``combined_confidence`` decide, a response that
    hit MAX_TOKENS or carries no text becomes an ``error`` result, and its
    tokens are counted because it was billed. A profile with a secondary
    floor drops the secondary codes the model itself rated below it.

    Args:
        doc: The document asked about (candidates, language, hash).
        response: A ``GenerateContentResponse``.
        settings: Prices by mode.

    Returns:
        ``(result, usage or None, cost in USD)``.
    """
    usage = usage_of(response)
    cost = settings.cost_usd(usage) if usage is not None else 0.0
    verdict = parse_verdict(text_of(response), doc.candidates,
                            finish_reason=finish_reason_of(response))
    tokens = usage or TokenUsage()
    result = {
        "website": doc.website, "content_hash": doc.content_hash,
        "language": doc.language, "score_margin": doc.score_margin,
        "prompt_tokens": tokens.prompt, "output_tokens": tokens.output,
        "thinking_tokens": tokens.thinking,
    }
    if verdict.parse_error:
        result.update(outcome="error", error=clean_text(
            f"unreadable answer: {verdict.parse_error}")[:500])
        return result, usage, cost
    result.update(language_mismatch=verdict.language_mismatch,
                  evidence=clean_text(verdict.evidence) or None)
    if not verdict.assigned:
        result["outcome"] = "refused"
        return result, usage, cost
    ranks = {candidate.code: rank for rank, candidate in enumerate(doc.candidates, 1)}
    floor = settings.judge_profile.secondary_floor
    secondaries = [
        secondary for secondary in verdict.secondary_codes
        if floor is None or CONFIDENCE_LEVELS.index(secondary.confidence)
        >= CONFIDENCE_LEVELS.index(floor)]
    result["outcome"] = "coded"
    result["codes"] = [{
        "code": verdict.primary_code, "confidence": verdict.confidence,
        "self_confidence": verdict.primary_confidence,
        "retriever_rank": verdict.retriever_rank,
    }] + [{
        "code": secondary.code, "confidence": None,
        "self_confidence": secondary.confidence,
        "retriever_rank": ranks.get(secondary.code),
    } for secondary in secondaries]
    return result, usage, cost


# =========================================================================
# Interactive judging
# =========================================================================

@dataclass
class CallResult:
    """What one judge call produced on its worker thread.

    Attributes:
        response: The SDK response, when the call returned.
        error: What it raised otherwise.
        kind: :func:`classify_error`'s verdict, or :data:`INTERRUPTED`.
        retries: Retries spent on rate limits and connect errors.
    """

    response: object | None = None
    error: BaseException | None = None
    kind: str = ""
    retries: int = 0


def call_judge(client, settings: JudgeSettings, doc: PreparedDoc,
               policy: RetryPolicy, stop_event: threading.Event) -> CallResult:
    """Send one judge request; retry only what provably was not billed.

    Runs on a worker thread and touches no database.

    Args:
        client: A ``google.genai.Client`` (or the same interface).
        settings: Model and generation settings.
        doc: The prepared document.
        policy: Backoff for rate limits and connect errors.
        stop_event: Cuts a backoff short.

    Returns:
        The outcome.
    """
    config = settings.config_for(doc)
    retries = 0
    while True:
        try:
            response = entry_one(client).models.generate_content(
                model=settings.model, contents=doc.prompt, config=config)
            return CallResult(response=response, retries=retries)
        except Exception as exc:  # noqa: BLE001 - sorted by classify_error
            kind = classify_error(exc)
            if kind in (RATE_LIMITED, NOT_SENT, SERVER_BUSY):
                if stop_event.is_set():
                    return CallResult(error=exc, kind=INTERRUPTED, retries=retries)
                if retries < policy.retries:
                    delay = policy.delay(retries)
                    retries += 1
                    logger.warning("judge call for %s %s (%s), retry %d/%d in "
                                   "%.1fs", doc.website, kind, type(exc).__name__,
                                   retries, policy.retries, delay)
                    if stop_event.wait(delay):
                        return CallResult(error=exc, kind=INTERRUPTED,
                                          retries=retries)
                    continue
            return CallResult(error=exc, kind=kind, retries=retries)


@dataclass
class ClassifySummary:
    """What the classify stage did in one invocation.

    Attributes:
        run_id: The run.
        status: ``completed``, ``stopped``, ``quota_exhausted``, ``failed``,
            or ``running`` while batch jobs are pending.
        reason: Why it ended early, if it did.
        judged: Judge responses received (billed).
        coded: Of those, coded.
        refused: Of those, refused.
        errors: Error results stored (failed calls, unreadable answers).
        reused: Verdicts copied for identical documents.
        deferred: Documents left in the queue without an attempt because the
            API kept answering 5xx.
        stored: Results written.
        usage: Tokens and cost of this invocation.
        uncertain_usd: Worst case of failed calls that may have been billed.
        seconds: Wall time.
    """

    run_id: int
    status: str = "completed"
    reason: str = ""
    judged: int = 0
    coded: int = 0
    refused: int = 0
    errors: int = 0
    reused: int = 0
    deferred: int = 0
    stored: int = 0
    usage: Usage = field(default_factory=Usage)
    uncertain_usd: float = 0.0
    seconds: float = 0.0


class InteractiveClassifier:
    """Judges a run's queue with a bounded pool of ``generate_content`` calls.

    Every database call happens on the thread that calls :meth:`run`.
    """

    def __init__(self, db, run_id: int, settings: JudgeSettings,
                 resources: Resources, client, embedder, *,
                 budget_usd: float | None, workers: int = DEFAULT_WORKERS,
                 stop_event: threading.Event | None = None,
                 progress: Callable[[dict], None] | None = None,
                 policy: RetryPolicy | None = None,
                 store_batch: int = STORE_BATCH,
                 queue_chunk: int = QUEUE_CHUNK) -> None:
        """Bind the run.

        Args:
            db: A connected manager.
            run_id: The run.
            settings: Judge settings.
            resources: Template and index.
            client: Gemini client for the judge.
            embedder: Embedder for retrieval misses.
            budget_usd: Spend cap of this invocation.
            workers: Judge calls in flight, capped at :data:`MAX_WORKERS`.
            stop_event: Set to stop gracefully.
            progress: Called per stored verdict with a dict.
            policy: Backoff for retryable failures.
            store_batch: Results per store transaction (at most 50).
            queue_chunk: Websites per queue read.
        """
        self.db = db
        self.wz = WzStore(db)
        self.run_id = run_id
        self.settings = settings
        self.client = client
        self.workers = max(1, min(int(workers), MAX_WORKERS))
        if self.workers < workers:
            logger.warning("judge workers capped at %d", self.workers)
        self.stop_event = stop_event or threading.Event()
        self.progress = progress
        self.policy = policy or RetryPolicy()
        self.store_batch = max(1, min(store_batch, STORE_BATCH))
        self.queue_chunk = queue_chunk
        self.ledger = Ledger(budget_usd)
        self.source = DocumentSource(db, run_id, settings, resources, embedder,
                                     self.ledger, self.policy, self.stop_event,
                                     keys=own_keys(client))
        self.summary = ClassifySummary(run_id=run_id)
        self.pending: dict[str, dict] = {}
        self.unflushed = Usage()
        self.halted: Halt | None = None
        self.failures_in_a_row = 0
        self.busy_in_a_row = 0
        self._next_log = 25

    def run(self, websites: Sequence[str]) -> ClassifySummary:
        """Judge the queue of these websites once.

        Each website is looked at once per invocation; a document that fails
        stays in the queue for the next one.

        Args:
            websites: The sample.

        Returns:
            The summary; the caller finishes the run with its status.
        """
        started = time.monotonic()
        open_sites = self.wz.get_wz_open_batch_websites(self.run_id)
        chunks = deque(chunked([w for w in websites if w not in open_sites],
                               self.queue_chunk))
        ready: deque[PreparedDoc] = deque()
        waiting: dict[str, list[PreparedDoc]] = {}
        produced: dict[str, dict] = {}
        in_flight: dict[Future, tuple[PreparedDoc, float]] = {}
        pool = ThreadPoolExecutor(max_workers=self.workers,
                                  thread_name_prefix="wz-judge")
        aborted = False
        crashed: BaseException | None = None
        try:
            while True:
                if self.stop_event.is_set() and not self.halted:
                    self._halt(Halt("stopped", "interrupted"))
                while not self.halted and chunks and len(ready) < 2 * self.workers:
                    plan = self.source.prepare(chunks.popleft())
                    self._absorb(plan)
                    ready.extend(plan.docs)
                    if plan.halt:
                        self._halt(plan.halt)
                while not self.halted and ready and len(in_flight) < self.workers:
                    doc = ready[0]
                    if doc.content_hash and doc.content_hash in produced:
                        ready.popleft()
                        self._record(copy_verdict(produced[doc.content_hash],
                                                  doc.website), reused=True)
                        continue
                    if doc.content_hash and any(
                            other.content_hash == doc.content_hash
                            for other, _ in in_flight.values()):
                        ready.popleft()
                        waiting.setdefault(doc.content_hash, []).append(doc)
                        continue
                    reserve = self.settings.worst_case_usd(doc.input_tokens_max)
                    if not self.ledger.affordable(reserve):
                        self._halt(Halt("stopped", (
                            f"budget ${self.ledger.budget_usd:.2f} reached: "
                            f"${self.ledger.committed():.4f} spent or reserved, "
                            f"the next call could cost ${reserve:.4f}")))
                        break
                    ready.popleft()
                    self.ledger.reserve(reserve)
                    future = pool.submit(call_judge, self.client, self.settings,
                                         doc, self.policy, self.stop_event)
                    in_flight[future] = (doc, reserve)
                if not in_flight:
                    if self.halted or (not ready and not chunks):
                        break
                    continue
                done, _ = wait(list(in_flight), timeout=0.5,
                               return_when=FIRST_COMPLETED)
                for future in done:
                    doc, reserve = in_flight.pop(future)
                    self.ledger.release(reserve)
                    self._complete(doc, reserve, future.result(), produced,
                                   waiting, ready)
                self._flush()
        except KeyboardInterrupt:
            aborted = True
            rollback_quietly(self.db)
            self._halt(Halt("stopped", "aborted: Ctrl+C twice; the answers of "
                                       f"{len(in_flight)} calls in flight are lost"))
            raise
        except BaseException as exc:
            crashed = exc
            raise
        finally:
            pool.shutdown(wait=not aborted, cancel_futures=True)
            if crashed is not None:
                # The calls in flight finished during the shutdown: paid
                # answers, booked and stored before the error propagates.
                self._drain_finished(in_flight, produced, waiting, ready)
            if crashed is not None or aborted:
                try:
                    self._flush(force=True)
                except Exception as flush_error:  # noqa: BLE001 - keep the cause
                    logger.error("could not store %d results after the run "
                                 "stopped: %s", len(self.pending), flush_error)
            else:
                self._flush(force=True)
            self.summary.uncertain_usd = self.ledger.uncertain_usd
            self.summary.seconds = time.monotonic() - started
            if self.halted:
                self.summary.status = self.halted.status
                self.summary.reason = self.halted.reason
        return self.summary

    def _drain_finished(self, in_flight: dict, produced: dict, waiting: dict,
                        ready: deque) -> None:
        """Book the calls that finished after the loop was left by an error."""
        for future, (doc, reserve) in list(in_flight.items()):
            if not future.done() or future.cancelled():
                continue
            in_flight.pop(future)
            self.ledger.release(reserve)
            try:
                self._complete(doc, reserve, future.result(), produced, waiting,
                               ready)
            except Exception as exc:  # noqa: BLE001 - keep the original error
                logger.error("could not book the answer for %s: %s",
                             doc.website, exc)

    def _halt(self, halt: Halt) -> None:
        """Stop sending; the first reason wins."""
        if self.halted is None:
            self.halted = halt
            logger.warning("classification stops: %s", halt.reason)

    def _absorb(self, plan: ChunkPlan) -> None:
        """Queue a plan's ready results and charge its embedding."""
        self.unflushed.embed_chars += plan.embed_chars
        self.unflushed.cost_usd += plan.embed_usd
        self.summary.usage.embed_chars += plan.embed_chars
        self.summary.usage.cost_usd += plan.embed_usd
        for result in plan.reused:
            self._record(result, reused=True)
        for result in plan.failed:
            self._record(result)

    def _record(self, result: dict, reused: bool = False) -> None:
        """Queue one result for storing and count it."""
        self.pending[result["website"]] = result
        outcome = result["outcome"]
        self.unflushed.count(outcome, reused)
        self.summary.usage.count(outcome, reused)
        if reused:
            self.summary.reused += 1
        elif outcome == "error":
            self.summary.errors += 1
        if self.progress:
            self.progress({"stage": "classify", "website": result["website"],
                           "outcome": outcome, "reused": reused,
                           "judged": self.summary.judged,
                           "spent_usd": self.ledger.spent_usd})

    def _complete(self, doc: PreparedDoc, reserve: float, call: CallResult,
                  produced: dict, waiting: dict, ready: deque) -> None:
        """Book one finished call."""
        if call.response is not None:
            self.busy_in_a_row = 0
            result, usage, cost = read_reply(doc, call.response, self.settings)
            if usage is None:
                self.ledger.spend_uncertain(reserve)
            else:
                self.ledger.spend(cost)
                if cost > reserve:
                    logger.warning("a response cost $%.5f, above its reservation "
                                   "$%.5f", cost, reserve)
            self.summary.judged += 1
            self.unflushed.add_tokens(usage, cost)
            self.summary.usage.add_tokens(usage, cost)
            outcome = result["outcome"]
            if outcome == "coded":
                self.summary.coded += 1
            elif outcome == "refused":
                self.summary.refused += 1
            self._record(result)
            if outcome in ("coded", "refused"):
                self.failures_in_a_row = 0
                if doc.content_hash:
                    produced[doc.content_hash] = result
                    for other in waiting.pop(doc.content_hash, []):
                        self._record(copy_verdict(result, other.website), reused=True)
            else:
                self._failure(f"{result.get('error')}")
                ready.extendleft(reversed(waiting.pop(doc.content_hash, [])))
            self._log_progress()
            return
        ready.extendleft(reversed(waiting.pop(doc.content_hash, [])))
        error = f"{type(call.error).__name__}: {call.error}"
        if call.kind == INTERRUPTED:
            return
        if call.kind == RATE_LIMITED:
            self._halt(Halt("quota_exhausted",
                            f"rate limited after {call.retries} retries: {error}"))
        elif call.kind == FATAL:
            self._halt(Halt("failed", f"the API refused the request: {error}"))
        elif call.kind == NOT_SENT:
            self._halt(Halt("failed", f"no connection after {call.retries} "
                                      f"retries: {error}"))
        elif call.kind == SERVER_BUSY:
            # The server failed and billed nothing: no error row, no attempt.
            # The document stays in the queue for a later run.
            self.summary.deferred += 1
            self.busy_in_a_row += 1
            if self.busy_in_a_row >= MAX_BUSY_IN_A_ROW:
                self._halt(Halt("stopped", (
                    f"the API answered 5xx {self.busy_in_a_row} times in a row "
                    f"after retries (overloaded?); nothing was attempted, run "
                    f"again later: {error}")))
        else:
            if billed_on_failure(call.error):
                self.ledger.spend_uncertain(reserve)
            self._record(error_result(doc.website, doc.content_hash, error,
                                      doc.language))
            self._failure(error)

    def _failure(self, error: str) -> None:
        """Count a failure in a row; stop after too many."""
        self.failures_in_a_row += 1
        if self.failures_in_a_row >= MAX_CONSECUTIVE_FAILURES:
            self._halt(Halt("failed", f"{self.failures_in_a_row} judge calls in "
                                      f"a row failed, the last: {error}"))

    def _log_progress(self) -> None:
        """Log every 25 responses."""
        if self.summary.judged >= self._next_log:
            self._next_log += 25
            budget = self.ledger.budget_usd
            logger.info("judged %d (coded %d, refused %d, errors %d, reused %d) "
                        "$%.4f spent, $%.4f reserved%s", self.summary.judged,
                        self.summary.coded, self.summary.refused,
                        self.summary.errors, self.summary.reused,
                        self.ledger.spent_usd, self.ledger.reserved_usd,
                        f" of ${budget:.2f}" if budget is not None else "")

    def _flush(self, force: bool = False) -> None:
        """Store queued results in batches; usage follows its results."""
        while self.pending and (force or len(self.pending) >= self.store_batch):
            sites = list(self.pending)[:self.store_batch]
            retry_busy(self.wz.store_wz_results, self.run_id,
                       [self.pending[w] for w in sites])
            for website in sites:
                del self.pending[website]
            self.summary.stored += len(sites)
        if not self.pending:
            delta = self.unflushed.delta()
            if delta:
                retry_busy(self.wz.add_wz_run_usage, self.run_id, delta)
            self.unflushed = Usage()


# =========================================================================
# Orchestration
# =========================================================================

@dataclass
class BatchOptions:
    """What one ``run`` invocation does.

    Attributes:
        scope: Scope name.
        sample: Sample size, or None for the whole scope.
        seed: Sample seed.
        part_weights: ``--part-weights`` text, or None.
        stage: ``crawl``, ``classify``, ``contacts`` or ``all``.
        workers: Judge calls in flight (interactive mode).
        crawl_workers: Fetch threads.
        budget_usd: Spend cap of this invocation.
        job_size: Requests per Gemini batch job (batch mode).
        max_enqueued_tokens: The key's batch enqueued-token limit for the
            model (batch mode); None for no cap.
        until_done: Batch mode: keep submitting rounds as running jobs
            finish, until the run's queue is empty.
        poll_interval: Seconds between polls with *until_done*.
        results_dir: Where downloaded batch results are kept (*until_done*).
        contacts: With stage ``all``, read the contacts after classifying.
        contacts_model: The model the contacts stage asks.
        contacts_mode: ``interactive`` or ``batch`` for the contacts stage;
            the judge's mode when None.
        skip_classified: The pipeline (``--stage all --until-done``) in the
            app's mode: skip websites another run already classified or owes
            a verdict for, and collect and pay every run's open jobs.
    """

    scope: str = DEFAULT_SCOPE
    sample: int | None = None
    seed: int = DEFAULT_SEED
    part_weights: str | None = None
    stage: str = "all"
    workers: int = DEFAULT_WORKERS
    crawl_workers: int = DEFAULT_CRAWL_WORKERS
    budget_usd: float | None = None
    job_size: int = DEFAULT_JOB_SIZE
    max_enqueued_tokens: int | None = DEFAULT_MAX_ENQUEUED_TOKENS
    until_done: bool = False
    poll_interval: float = DEFAULT_POLL_INTERVAL
    results_dir: str | Path | None = None
    contacts: bool = False
    contacts_model: str = "gemini-2.5-flash-lite"
    contacts_mode: str | None = None
    skip_classified: bool = False


@dataclass
class BatchResult:
    """What ``run_batch`` did.

    Attributes:
        sample: The websites worked on; None for a pipeline over a whole
            scope (nothing is drawn).
        crawl: The crawl stage, if it ran.
        classify: The classify stage, if it ran (interactive mode).
        submit: The batch submission, if it ran (batch mode).
        until_done: The rounds of ``--until-done``, if it ran.
        run_id: The run, if classify or contacts ran.
        created: Whether the run was new.
        contacts: The contacts stage, if it ran.
        pipeline: The pipeline (``--stage all --until-done`` in batch
            mode), if it ran; then no other stage field is set.
    """

    sample: Sample | None
    crawl: CrawlSummary | None = None
    classify: ClassifySummary | None = None
    submit: object | None = None
    until_done: object | None = None
    run_id: int | None = None
    created: bool = False
    contacts: object | None = None
    pipeline: object | None = None


def invocation_note(options: BatchOptions, sample: Sample, settings: JudgeSettings,
                    host: str) -> str:
    """One JSON line for the run's notes: who ran what on which sample.

    Besides the parameters that redraw the sample, the line records how
    many websites were drawn and their :meth:`Sample.digest`, so ``report``
    can tell whether drawing again still gives the same websites.
    """
    note = {"at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
            "host": host, "stage": options.stage, "mode": settings.mode,
            **sample.spec(), "count": len(sample.websites),
            "digest": sample.digest(), "budget_usd": options.budget_usd}
    if settings.mode == "batch":
        note.update(max_enqueued_tokens=options.max_enqueued_tokens,
                    until_done=options.until_done)
    return json.dumps(note, ensure_ascii=False, sort_keys=True)


def _refuse_a_new_run_on_a_replaced_model(wz: WzStore, identity: RunIdentity) -> None:
    """A model kept only for old runs may resume one, never start one.

    Raises:
        ValueError: *identity* is a new run on such a model.
    """
    spec = identity.settings.spec
    if spec.replaced_by is None:
        return
    key = identity.config_key()
    if any(run.get("config_key") == key for run in wz.list_wz_runs()):
        return
    raise ValueError(f"{identity.settings.model} is kept only to read and price old "
                     f"runs (Google serves it with {spec.replaced_by} now): start a "
                     f"new run with {spec.replaced_by}")


def ensure_run(db, identity: RunIdentity, note: str, host: str) -> tuple[int, bool]:
    """Create or resume the run of *identity*, logging the invocation.

    Args:
        db: A manager with the WZ tables.
        identity: The configuration.
        note: Line for the run's notes.
        host: This PC.

    Returns:
        ``(run_id, created)``.
    """
    wz = WzStore(db)
    _refuse_a_new_run_on_a_replaced_model(wz, identity)
    run_id, created = wz.get_or_create_wz_run(
        identity.config_key(), identity.run_fields(host=host, notes=note))
    if not created:
        wz.append_wz_run_notes(run_id, note)
    return run_id, created


def run_batch(db, options: BatchOptions, settings: JudgeSettings | None = None, *,
              resources: Resources | None = None, client=None, embedder=None,
              crawl_fn: Callable | None = None, extract_config=None,
              stop_event: threading.Event | None = None,
              progress: Callable[[dict], None] | None = None,
              policy: RetryPolicy | None = None, host: str | None = None,
              sample: Sample | None = None, contacts_settings=None) -> BatchResult:
    """Crawl, classify and/or read the contacts of a sample of a scope.

    Args:
        db: A connected manager; the WZ tables must exist for classify.
        options: What to do.
        settings: Judge settings; required for classify.
        resources: Template and index; loaded when omitted.
        client: Gemini client (``models`` and, for batch mode, ``files`` and
            ``batches``); required for classify.
        embedder: Embedder; built on *client* when omitted.
        crawl_fn: Crawler stand-in for tests.
        extract_config: ``ExtractConfig`` for the crawl.
        stop_event: Set to stop gracefully.
        progress: Progress callback.
        policy: Retry policy.
        host: This PC; ``socket.gethostname()`` when omitted.
        sample: A sample drawn already; drawn from *options* when omitted.
        contacts_settings: ``ContactsSettings`` for the contacts stage;
            built from *options* and ``prompts/wz_contacts.txt`` when
            omitted.

    Returns:
        What happened. The run is finished with the classify stage's
        status, except in batch mode while jobs are pending; the contacts
        stage never changes it.

    Raises:
        ValueError: Classify was asked for without settings or a client.
        RunBusy: Another session works on the same run configuration;
            nothing was done.
    """
    wz = WzStore(db)
    stop_event = stop_event or threading.Event()
    host = host or socket.gethostname()
    lock_key = None
    if options.stage in ("classify", "contacts", "all"):
        if settings is None or client is None:
            raise ValueError(f"{options.stage} needs judge settings (they name "
                             f"the run) and a Gemini client")
        resources = resources or load_resources(profile=settings.profile)
    if pipeline_wanted(options, settings):
        return _pipeline_stage(
            db, options, settings, resources=resources, client=client,
            embedder=embedder, crawl_fn=crawl_fn, extract_config=extract_config,
            stop_event=stop_event, progress=progress, policy=policy, host=host,
            sample=sample, contacts_settings=contacts_settings)
    if options.stage in ("classify", "contacts", "all"):
        # Two invocations of one configuration would both read the queue
        # before either records anything, and both send (and pay for) the
        # same documents. The lock is taken before anything else, crawl
        # included, so the second one stops at once.
        lock_key = RunIdentity.of(settings, resources).config_key()
        if not wz.try_lock_wz_run(lock_key):
            raise RunBusy(_busy_message(db, lock_key))
    try:
        return _run_locked(db, options, settings, resources=resources,
                           client=client, embedder=embedder, crawl_fn=crawl_fn,
                           extract_config=extract_config, stop_event=stop_event,
                           progress=progress, policy=policy, host=host,
                           sample=sample, contacts_settings=contacts_settings)
    finally:
        if lock_key is not None:
            _unlock_quietly(db, lock_key)


class RunBusy(RuntimeError):
    """Another session works on the same run configuration right now."""


def pipeline_wanted(options: BatchOptions, settings: JudgeSettings | None) -> bool:
    """Whether ``run`` is the full-run command: ``--stage all --until-done``, batch.

    That command used to crawl everything before classifying anything; it
    now runs :mod:`pipeline`, which interleaves the two.
    """
    return (options.stage == "all" and options.until_done
            and settings is not None and settings.mode == "batch")


def _pipeline_stage(db, options: BatchOptions, settings: JudgeSettings, *,
                    resources: Resources, client, embedder,
                    crawl_fn: Callable | None, extract_config,
                    stop_event: threading.Event,
                    progress: Callable[[dict], None] | None,
                    policy: RetryPolicy | None, host: str,
                    sample: Sample | None, contacts_settings) -> BatchResult:
    """Run the pipeline over the scope, or over the drawn ``--sample``."""
    from enrichment.wz_classifier.pipeline import PipelineOptions, run_pipeline
    from enrichment.wz_classifier.selection import WZSelection

    if sample is None and options.sample is not None:
        sample = sample_for(db, options.scope, options.sample, options.seed,
                            options.part_weights)
    selection = WZSelection(
        scope=options.scope,
        websites=tuple(sample.websites) if sample is not None else None)
    contacts = None
    if options.contacts:
        contacts = contacts_settings or _contacts_settings_of(options)
        if contacts.mode != "batch":
            raise ValueError("the pipeline reads contacts in batch mode: drop "
                             "--contacts-mode interactive")
    pipeline_options = PipelineOptions(
        selection=selection, budget_usd=options.budget_usd,
        contacts=options.contacts, crawl_workers=options.crawl_workers,
        job_size=options.job_size, max_enqueued_tokens=options.max_enqueued_tokens,
        poll_interval=options.poll_interval, seed=options.seed,
        results_dir=options.results_dir, skip_classified=options.skip_classified)
    summary = run_pipeline(
        db, settings, resources, client, pipeline_options,
        contacts_settings=contacts, embedder=embedder, stop_event=stop_event,
        progress=progress, policy=policy, host=host, crawl_fn=crawl_fn,
        extract_config=extract_config)
    return BatchResult(sample=sample, run_id=summary.run_id, pipeline=summary)


def _contacts_settings_of(options: BatchOptions):
    """The contacts settings ``--contacts-model`` / ``--contacts-mode`` name."""
    from enrichment.wz_classifier.contacts_stage import (
        ContactsSettings,
        load_contacts_template,
    )

    return ContactsSettings.build(options.contacts_model,
                                  options.contacts_mode or "batch",
                                  load_contacts_template())


def _busy_message(db, config_key: str) -> str:
    """Why a run is refused: which run, and who holds it, as far as known."""
    wz = WzStore(db)
    run, holder = None, None
    try:
        run = find_run(db, config_key)
        holder = wz.wz_run_lock_holder(config_key)
    except Exception as exc:  # noqa: BLE001 - only decorates the message
        logger.warning("could not look up the run's lock holder: %s", exc)
        rollback_quietly(db)
    what = f"run {run['id']}" if run else "this run configuration"
    who = ""
    if holder:
        parts = [f"pid {holder['pid']}"]
        if holder.get("application_name"):
            parts.append(str(holder["application_name"]))
        if holder.get("client_addr"):
            parts.append(f"from {holder['client_addr']}")
        if holder.get("backend_start"):
            parts.append(f"connected {holder['backend_start']:%Y-%m-%d %H:%M}")
        who = f" ({', '.join(parts)})"
    return (f"another process is working on {what}{who}; a second one would "
            f"send the same documents again. Wait for it to end, or stop it "
            f"first ('batch status' shows its jobs)")


def _unlock_quietly(db, config_key: str) -> None:
    """Release the run lock; the connection's end releases it anyway."""
    wz = WzStore(db)
    try:
        wz.unlock_wz_run(config_key)
    except Exception as exc:  # noqa: BLE001 - never mask the real outcome
        logger.warning("could not release the run lock (%s); it goes with the "
                       "connection", exc)
        rollback_quietly(db)


def _run_locked(db, options: BatchOptions, settings: JudgeSettings | None, *,
                resources: Resources | None, client, embedder,
                crawl_fn: Callable | None, extract_config,
                stop_event: threading.Event,
                progress: Callable[[dict], None] | None,
                policy: RetryPolicy | None, host: str,
                sample: Sample | None, contacts_settings=None) -> BatchResult:
    """:func:`run_batch` once the run's lock is held (or not needed)."""
    if sample is None:
        sample = sample_for(db, options.scope, options.sample, options.seed,
                            options.part_weights)
    result = BatchResult(sample=sample)
    logger.info("sample: %d websites of scope %s (%s)", len(sample.websites),
                sample.scope, ", ".join(f"{part} {count}" for part, count
                                        in sorted(sample.allocation.items())))
    if options.stage in ("crawl", "all"):
        result.crawl = crawl_stage(db, sample.websites, workers=options.crawl_workers,
                                   extract_config=extract_config, crawl_fn=crawl_fn,
                                   stop_event=stop_event, progress=progress)
        if result.crawl.stopped:
            return result
    if options.stage == "contacts":
        run = find_run(db, RunIdentity.of(settings, resources).config_key())
        if run is None:
            raise ValueError("this run configuration has no run yet: classify "
                             "first (the contacts stage reads verdicts' sites)")
        result.run_id = run["id"]
    elif options.stage in ("classify", "all"):
        _classify_stage(db, options, settings, result, resources=resources,
                        client=client, embedder=embedder, stop_event=stop_event,
                        progress=progress, policy=policy, host=host)
        if not (options.contacts and _classify_finished(result)):
            return result
    else:
        return result
    budget = _remaining_budget(options.budget_usd, result)
    result.contacts = _contacts_stage(
        db, result.run_id, options, client, list(sample.websites),
        contacts_settings=contacts_settings, budget_usd=budget,
        stop_event=stop_event, policy=policy, host=host)
    return result


def _classify_stage(db, options: BatchOptions, settings: JudgeSettings,
                    result: BatchResult, *, resources: Resources, client,
                    embedder, stop_event: threading.Event,
                    progress: Callable[[dict], None] | None,
                    policy: RetryPolicy | None, host: str) -> None:
    """The classify stage of :func:`run_batch`; fills *result*."""
    wz = WzStore(db)
    sample = result.sample
    if embedder is None:
        embedder = GeminiEmbedder("", resources.embedding_config,
                                  client=entry_one(client))
    identity = RunIdentity.of(settings, resources)
    note = invocation_note(options, sample, settings, host)
    run_id, created = ensure_run(db, identity, note, host)
    result.run_id, result.created = run_id, created
    logger.info("%s run %d: %s", "new" if created else "resuming", run_id,
                settings.describe())
    if settings.mode == "batch":
        _classify_batch(db, options, settings, result, resources=resources,
                        client=client, embedder=embedder, stop_event=stop_event,
                        policy=policy, host=host)
        return
    classifier = InteractiveClassifier(
        db, run_id, settings, resources, client, embedder,
        budget_usd=options.budget_usd, workers=options.workers,
        stop_event=stop_event, progress=progress, policy=policy)
    try:
        result.classify = classifier.run(sample.websites)
    except KeyboardInterrupt:
        rollback_quietly(db)
        _finish_quietly(db, run_id, "stopped")
        raise
    except BaseException:
        rollback_quietly(db)
        _finish_quietly(db, run_id, "failed")
        raise
    wz.finish_wz_run(run_id, result.classify.status)


def _classify_batch(db, options: BatchOptions, settings: JudgeSettings,
                    result: BatchResult, *, resources: Resources, client,
                    embedder, stop_event: threading.Event,
                    policy: RetryPolicy | None, host: str) -> None:
    """The batch-mode classify stage: one submission, or rounds until done."""
    run_id, sample = result.run_id, result.sample
    from enrichment.wz_classifier.batch_jobs import submit_run, submit_until_done

    try:
        if options.until_done:
            result.until_done = submit_until_done(
                db, run_id, settings, resources, client, embedder,
                list(sample.websites), budget_usd=options.budget_usd,
                job_size=options.job_size,
                max_enqueued_tokens=options.max_enqueued_tokens,
                interval=options.poll_interval, stop_event=stop_event,
                policy=policy, host=host, results_dir=options.results_dir)
        else:
            result.submit = submit_run(
                db, run_id, settings, resources, client, embedder,
                list(sample.websites), budget_usd=options.budget_usd,
                job_size=options.job_size,
                max_enqueued_tokens=options.max_enqueued_tokens,
                stop_event=stop_event, policy=policy, host=host)
    except KeyboardInterrupt:
        rollback_quietly(db)
        _finish_batch_quietly(db, run_id, "stopped")
        raise
    except BaseException:
        rollback_quietly(db)
        _finish_batch_quietly(db, run_id, "failed")
        raise


def _contacts_batch(db, run_id: int, settings, client, websites: list[str],
                    options: BatchOptions, *, budget_usd: float | None,
                    stop_event: threading.Event, policy: RetryPolicy | None,
                    host: str):
    """The contacts stage in batch mode: one submission, or rounds until done."""
    from enrichment.wz_classifier.contacts_batch import (
        contacts_until_done,
        submit_contacts,
    )

    try:
        if options.until_done:
            return contacts_until_done(
                db, run_id, settings, client, websites, budget_usd=budget_usd,
                job_size=options.job_size,
                max_enqueued_tokens=options.max_enqueued_tokens,
                interval=options.poll_interval, stop_event=stop_event,
                policy=policy, host=host, results_dir=options.results_dir)
        return submit_contacts(db, run_id, settings, client, websites,
                               budget_usd=budget_usd, job_size=options.job_size,
                               max_enqueued_tokens=options.max_enqueued_tokens,
                               stop_event=stop_event, policy=policy, host=host)
    except BaseException:
        rollback_quietly(db)
        raise


def _classify_finished(result: BatchResult) -> bool:
    """Whether every verdict the contacts stage could read is in place.

    Interactive: the classify stage completed. Batch: ``--until-done``
    ended with the queue empty and every job collected.
    """
    if result.classify is not None:
        return result.classify.status == "completed"
    return result.until_done is not None and result.until_done.status == "completed"


def _remaining_budget(budget_usd: float | None, result: BatchResult) -> float | None:
    """What *budget_usd* leaves for the contacts stage after classifying."""
    if budget_usd is None:
        return None
    spent = 0.0
    if result.classify is not None:
        spent = result.classify.usage.cost_usd
    elif result.until_done is not None:
        spent = result.until_done.spent_usd + result.until_done.reserved_usd
    return max(0.0, budget_usd - spent)


def _contacts_stage(db, run_id: int, options: BatchOptions, client,
                    websites: list[str], *, contacts_settings, budget_usd,
                    stop_event: threading.Event, policy: RetryPolicy | None,
                    host: str):
    """Run the contacts stage in its mode; it never changes the run's status."""
    from enrichment.wz_classifier.contacts_stage import (
        ContactsSettings,
        InteractiveContacts,
        load_contacts_template,
    )

    mode = options.contacts_mode or (contacts_settings.mode if contacts_settings
                                     else "interactive")
    settings = contacts_settings or ContactsSettings.build(
        options.contacts_model, mode, load_contacts_template())
    logger.info("contacts stage of run %d: %s", run_id, settings.describe())
    if settings.mode == "batch":
        return _contacts_batch(db, run_id, settings, client, websites, options,
                               budget_usd=budget_usd, stop_event=stop_event,
                               policy=policy, host=host)
    stage = InteractiveContacts(db, run_id, settings, client, budget_usd=budget_usd,
                                workers=options.workers, stop_event=stop_event,
                                policy=policy)
    try:
        return stage.run(websites)
    except BaseException:
        rollback_quietly(db)
        raise


def _finish_quietly(db, run_id: int, status: str) -> None:
    """Record how a run ended on the way out of an exception."""
    wz = WzStore(db)
    try:
        wz.finish_wz_run(run_id, status)
    except Exception as exc:  # noqa: BLE001 - the original error matters more
        logger.error("could not mark run %d %s: %s", run_id, status, exc)


def _finish_batch_quietly(db, run_id: int, status: str) -> None:
    """Like :func:`_finish_quietly`, unless batch jobs of the run are open.

    A job at Google keeps running whatever happened here; the run stays
    ``running`` and the poll that collects its last job finishes it.
    """
    wz = WzStore(db)
    try:
        if wz.get_wz_batch_jobs(run_id=run_id, unresolved_only=True, task="judge"):
            return
    except Exception as exc:  # noqa: BLE001 - the original error matters more
        logger.error("could not read the batch jobs of run %d: %s", run_id, exc)
        rollback_quietly(db)
        return
    _finish_quietly(db, run_id, status)


# =========================================================================
# Estimate
# =========================================================================

def find_run(db, config_key: str) -> dict | None:
    """The stored run of a configuration, without creating one."""
    wz = WzStore(db)
    if not wz.wz_tables_exist():
        return None
    return next((run for run in wz.list_wz_runs()
                 if run["config_key"] == config_key), None)


def judge_cost_per_doc(db, settings: JudgeSettings) -> tuple[float, str]:
    """Expected judge + embedding USD per document, and where it comes from.

    Args:
        db: The manager.
        settings: The judge settings.

    Returns:
        ``(usd, source)``; the source says whether it was measured here.
    """
    wz = WzStore(db)
    measured = (wz.get_wz_measured_cost(settings.model,
                                        execution_mode=settings.mode)
                if wz.wz_tables_exist() else None)
    if measured is not None:
        return measured, (f"measured on earlier {settings.model} "
                          f"{settings.mode} runs of this database (any thinking "
                          f"setting), embedding included")
    pilot = PILOT_JUDGE_USD_PER_DOC.get((settings.model, settings.thinks()))
    scale = settings.price.output / settings.spec.standard.output
    if pilot is not None and settings.thinking_level is None:
        judge = pilot * scale
        source = (f"PILOT DEFAULT, not measured here: ${pilot:.5f}/doc measured "
                  f"interactively on the 400-document pilot")
        if settings.mode == "batch":
            source += ", halved for the Batch API"
    else:
        judge = (PILOT_PROMPT_TOKENS * settings.price.input
                 + PILOT_OUTPUT_TOKENS * settings.price.output) / 1_000_000
        source = (f"LIST-PRICE GUESS, never measured: {PILOT_PROMPT_TOKENS} "
                  f"prompt + {PILOT_OUTPUT_TOKENS} output tokens"
                  + (", thinking NOT included" if settings.thinks() else ""))
    return judge + PILOT_EMBED_USD_PER_DOC, source + (
        f"; + embedding ${PILOT_EMBED_USD_PER_DOC:.5f}/doc (pilot)")


def batch_rounds(documents: int, job_size: int,
                 max_enqueued_tokens: int | None) -> tuple[int, int, int]:
    """How a batch-mode queue is cut into rounds under the token cap.

    A round is what fits the key's enqueued-token limit at once; the next
    round goes in when the previous jobs have finished.

    Args:
        documents: Documents to judge.
        job_size: Requests per job.
        max_enqueued_tokens: The key's limit, or None for none.

    Returns:
        ``(documents per round, rounds, jobs)`` for typical prompts of
        :data:`TYPICAL_PROMPT_BYTES`.
    """
    if documents <= 0:
        return 0, 0, 0
    if max_enqueued_tokens is None:
        per_round = documents
    else:
        per_round = max(1, int(max_enqueued_tokens * ENQUEUED_HEADROOM)
                        // enqueue_tokens(TYPICAL_PROMPT_BYTES))
    full, rest = divmod(documents, per_round)
    jobs = full * math.ceil(per_round / job_size) + math.ceil(rest / job_size)
    return min(per_round, documents), full + (1 if rest else 0), jobs


def estimate(db, sample: Sample, settings: JudgeSettings, resources: Resources,
             *, crawl_workers: int = DEFAULT_CRAWL_WORKERS,
             job_size: int = DEFAULT_JOB_SIZE,
             max_enqueued_tokens: int | None = DEFAULT_MAX_ENQUEUED_TOKENS) -> dict:
    """What a ``run`` with these options would do and cost. Read-only.

    Args:
        db: A connected manager.
        sample: The sample.
        settings: The judge settings.
        resources: Template and index (for the run identity).
        crawl_workers: Fetch threads the run would use.
        job_size: Requests per batch job.
        max_enqueued_tokens: The key's batch enqueued-token limit.

    Returns:
        The figures :func:`format_estimate` prints.
    """
    wz = WzStore(db)
    overview = wz.get_wz_site_overview(list(sample.websites))
    statuses = Counter(row["crawl_status"] or "not crawled"
                       for row in overview.values())
    uncrawled = statuses.get("not crawled", 0)
    ok_sites = [w for w, row in overview.items() if row["crawl_status"] == "ok"]
    identity = RunIdentity.of(settings, resources)
    run = find_run(db, identity.config_key())
    open_sites: dict[str, str] = {}
    if run is None:
        to_classify = len(ok_sites)
    else:
        open_sites = wz.get_wz_open_batch_websites(run["id"])
        to_classify = 0
        for chunk in chunked([w for w in ok_sites if w not in open_sites],
                             QUEUE_CHUNK):
            to_classify += len(wz.get_wz_docs_to_classify(chunk, run["id"]))
    expected_new = round(uncrawled * CRAWL_OK_SHARE)
    documents = to_classify + expected_new
    per_doc, source = judge_cost_per_doc(db, settings)
    worst_per_doc = (settings.worst_case_usd(WORST_PROMPT_BYTES
                                             + PROMPT_OVERHEAD_TOKENS)
                     + PILOT_EMBED_USD_PER_DOC)
    rate = CRAWL_SITES_PER_SECOND * crawl_workers_for(crawl_workers) / 6
    if settings.mode == "batch":
        round_docs, rounds, jobs = batch_rounds(documents, job_size,
                                                max_enqueued_tokens)
    else:
        round_docs, rounds, jobs = documents, 1 if documents else 0, 0
    return {
        "scope": sample.scope, "sample": sample, "statuses": dict(statuses),
        "uncrawled": uncrawled, "crawl_minutes": uncrawled / rate / 60,
        "crawl_workers": crawl_workers_for(crawl_workers),
        "run": run, "config_key": identity.config_key(),
        "open_batch": len(open_sites), "to_classify": to_classify,
        "expected_new": expected_new, "documents": documents,
        "per_doc_usd": per_doc, "per_doc_source": source,
        "expected_usd": documents * per_doc,
        "worst_per_doc_usd": worst_per_doc,
        "worst_usd": documents * worst_per_doc,
        "jobs": jobs, "job_size": job_size, "rounds": rounds,
        "round_docs": round_docs, "max_enqueued_tokens": max_enqueued_tokens,
        "settings": settings, "ok_sites": ok_sites,
    }


def suggested_budget(figures: dict) -> float:
    """A ``--budget-usd`` that lets the run finish, rounded up to $0.50.

    Interactive mode needs the expected cost plus headroom. Batch mode
    reserves a job's worst case from submission until its actual cost is
    known: in one round that is the whole worst case; over several rounds
    (``--until-done``) the finished rounds count at their expected cost and
    only the round in flight at its worst case.
    """
    settings: JudgeSettings = figures["settings"]
    if settings.mode == "batch":
        if figures.get("rounds", 1) > 1:
            need = (figures["expected_usd"] * 1.5
                    + figures["round_docs"] * figures["worst_per_doc_usd"] * 1.05)
        else:
            need = figures["worst_usd"] * 1.05
    else:
        need = figures["expected_usd"] * 1.5 + (
            DEFAULT_WORKERS * figures["worst_per_doc_usd"])
    return max(0.5, math.ceil(need * 2) / 2)


def output_limit_hint(settings: JudgeSettings) -> list[str]:
    """The estimate's advice on ``--max-output-tokens``, if any.

    Without thinking, a ceiling above :data:`RECOMMENDED_MAX_OUTPUT_TOKENS`
    only raises what an answer that loops costs. With thinking the thoughts
    count against the ceiling too, so no lower value is advised.

    Args:
        settings: The judge settings.

    Returns:
        Lines to print; empty when there is nothing to advise.
    """
    if settings.thinks() or settings.max_output_tokens <= RECOMMENDED_MAX_OUTPUT_TOKENS:
        return []
    return [f"output limit   pass --max-output-tokens {RECOMMENDED_MAX_OUTPUT_TOKENS}"
            f" (now {settings.max_output_tokens}): every successful pilot answer "
            f"used at most 2,005 output tokens (median 166, p99 ~790), and one "
            f"that loops costs the whole ceiling; the limit is part of the run "
            f"identity"]


def _tier_hint(max_enqueued_tokens: int) -> str:
    """Which usage tier a limit belongs to, e.g. ``Tier 1``."""
    for tier, tokens in TIER_ENQUEUED_TOKENS.items():
        if tokens == max_enqueued_tokens:
            return f"Tier {tier}"
    return "custom limit"


def format_batch_rounds(figures: dict, scope_counts: dict | None = None) -> list[str]:
    """The estimate's lines about rounds under the enqueued-token cap.

    Args:
        figures: :func:`estimate`'s result (batch mode).
        scope_counts: ``count_wz_scope`` of the scope, for the whole-scope
            figure, or None.

    Returns:
        Lines to print.
    """
    cap = figures["max_enqueued_tokens"]
    if cap is None or not figures["documents"]:
        return []
    per_doc = enqueue_tokens(TYPICAL_PROMPT_BYTES)
    tier2 = TIER_ENQUEUED_TOKENS[2]
    lines = [
        f"batch rounds   ~{figures['round_docs']:,} documents per round under "
        f"--max-enqueued-tokens {cap:,} ({_tier_hint(cap)}; a typical "
        f"{TYPICAL_PROMPT_BYTES // 1000} KB prompt counts {per_doc:,} tokens, "
        f"{ENQUEUED_HEADROOM:.0%} of the limit is filled): {figures['rounds']:,} "
        f"round(s) one after another, {figures['jobs']:,} job(s)",
    ]
    if figures["rounds"] > 1:
        lines.append("               'run --until-done' submits each round when "
                     "the jobs before it finish (minutes to hours each, at most "
                     "24 h)")
    if figures["rounds"] > PRACTICAL_ROUNDS:
        _, tier2_rounds, _ = batch_rounds(figures["documents"], figures["job_size"],
                                          tier2)
        lines.append(f"WARNING        {figures['rounds']:,} rounds one after another "
                     f"is impractical; Tier 2 ({tier2:,} tokens: $100 paid + 3 "
                     f"days) takes it in ~{tier2_rounds} round(s)")
    if scope_counts:
        whole = (scope_counts.get("crawled_ok", 0)
                 + round(scope_counts.get("uncrawled", 0) * CRAWL_OK_SHARE))
        _, whole_rounds, _ = batch_rounds(whole, figures["job_size"], cap)
        if whole_rounds > PRACTICAL_ROUNDS:
            _, tier2_rounds, _ = batch_rounds(whole, figures["job_size"], tier2)
            lines.append(
                f"WARNING        the whole scope (~{whole:,} documents) would take "
                f"~{whole_rounds:,} rounds at this limit: impractical at Tier 1 "
                f"(~{figures['round_docs']:,} documents per round); Tier 2 or "
                f"higher takes it in ~{tier2_rounds} round(s)")
    return lines


def format_estimate(figures: dict, scope_counts: dict | None = None) -> str:
    """Render :func:`estimate` for the terminal."""
    sample: Sample = figures["sample"]
    settings: JudgeSettings = figures["settings"]
    lines = []
    if scope_counts:
        parts = ", ".join(f"{key[:-9]} {value:,}" for key, value
                          in scope_counts.items() if key.endswith("_websites"))
        lines.append(f"scope {figures['scope']}: {scope_counts['websites']:,} "
                     f"websites, {scope_counts['companies']:,} companies "
                     f"({parts})")
    allocation = ", ".join(f"{part} {count:,}" for part, count
                           in sorted(sample.allocation.items()))
    what = (f"sample of {len(sample.websites):,} (seed {sample.seed})"
            if sample.size is not None else f"whole scope, {len(sample.websites):,}")
    lines.append(f"websites       {what}: {allocation}")
    status = ", ".join(f"{name} {count:,}" for name, count
                       in sorted(figures["statuses"].items()))
    lines.append(f"crawl state    {status}")
    lines.append(f"to crawl       {figures['uncrawled']:,} -> about "
                 f"{figures['crawl_minutes']:.0f} min at "
                 f"{CRAWL_SITES_PER_SECOND * figures['crawl_workers'] / 6:.1f} "
                 f"sites/s ({figures['crawl_workers']} workers); about "
                 f"{figures['expected_new']:,} will be usable "
                 f"({CRAWL_OK_SHARE:.0%} measured)")
    run = figures["run"]
    if run is None:
        lines.append("run            new: this configuration has no run yet")
    else:
        lines.append(f"run            #{run['id']} exists ({run['status']}, "
                     f"{run['sites_coded']:,} coded so far); "
                     f"{figures['open_batch']:,} in pending batch jobs")
    lines.append(f"judge          {settings.describe()}")
    lines.extend(output_limit_hint(settings))
    lines.append(f"to classify    {figures['to_classify']:,} crawled now + "
                 f"~{figures['expected_new']:,} after the crawl = "
                 f"~{figures['documents']:,} documents"
                 + (f" in {figures['jobs']} batch job(s)"
                    if settings.mode == "batch" else ""))
    if settings.mode == "batch":
        lines.extend(format_batch_rounds(figures, scope_counts))
    lines.append(f"cost/document  ${figures['per_doc_usd']:.5f}  "
                 f"[{figures['per_doc_source']}]")
    lines.append(f"expected cost  ${figures['expected_usd']:.2f}")
    lines.append(f"worst case     ${figures['worst_usd']:.2f}  (every answer at "
                 f"{settings.max_output_tokens} output tokens, every prompt at "
                 f"{WORST_PROMPT_BYTES // 1000} KB)")
    if settings.mode != "batch":
        note = "interactive mode reserves only the calls in flight"
    elif figures.get("rounds", 1) > 1:
        note = ("--until-done reserves the worst case of the round in flight "
                "and counts finished rounds at their actual cost")
    else:
        note = "batch mode reserves a job's worst case before submitting it"
    if output_limit_hint(settings):
        capped = replace(settings, max_output_tokens=RECOMMENDED_MAX_OUTPUT_TOKENS)
        worst = (capped.worst_case_usd(WORST_PROMPT_BYTES + PROMPT_OVERHEAD_TOKENS)
                 + PILOT_EMBED_USD_PER_DOC)
        lower = suggested_budget(dict(figures, settings=capped,
                                      worst_per_doc_usd=worst,
                                      worst_usd=figures["documents"] * worst))
        note += (f"; {lower:.2f} with --max-output-tokens "
                 f"{RECOMMENDED_MAX_OUTPUT_TOKENS}")
    lines.append(f"--budget-usd   {suggested_budget(figures):.2f} suggested "
                 f"({note})")
    lines.append(f"prices         {PRICE_SOURCE}")
    return "\n".join(lines)


# =========================================================================
# Command line
# =========================================================================

def database_params(config: ConfigReader, db_name: str | None = None) -> dict:
    """psycopg2 connection settings from ``config.json``.

    Empty values are left out, so libpq falls back to its environment
    variables (``PGPASSWORD`` ...).

    Args:
        config: The configuration.
        db_name: Database to use instead of ``database.postgres_database``.

    Returns:
        Keyword arguments for ``psycopg2.connect``.
    """
    database = config.settings.database
    params = {
        "host": database.postgres_host,
        "port": database.postgres_port,
        "dbname": db_name or database.postgres_database,
        "user": database.postgres_user,
        "password": database.postgres_password,
        "client_encoding": "UTF8",
        "application_name": "wz_batch",
    }
    return {key: value for key, value in params.items() if value != ""}


#: Why a command (or the WZ service) refuses a database whose WZ tables are
#: missing or old.
SCHEMA_OUTDATED = ("the WZ tables of this database are missing or older than this "
                   "code: start the app once on it, it brings the schema up to date")


def open_database(config: ConfigReader, db_name: str | None = None,
                  refuse_outdated: bool = True):
    """Connect without running the app's startup heal or any DDL.

    The schema is the app's job: it runs the Alembic migrations at start
    (``database.migrate.upgrade``). WZ tables an older app created lack the
    columns every command reads; such a database is refused until the app
    has been started on it once.

    Args:
        config: The configuration.
        db_name: Database override.
        refuse_outdated: Exit on old WZ tables. The WZ service passes False:
            it reports :data:`SCHEMA_OUTDATED` to the app itself, which needs
            a connection.

    Returns:
        A connected ``Database``.

    Raises:
        SystemExit: The database cannot be reached, or its WZ tables are
            older than this code.
    """
    from database.connection import Database

    params = database_params(config, db_name)
    db = Database(params)
    if not db.connect(quiet=True):
        raise SystemExit(f"cannot connect to PostgreSQL database "
                         f"{params.get('dbname')!r} on {params.get('host')}")
    wz = WzStore(db)
    if (refuse_outdated and wz.wz_tables_exist()
            and not wz.wz_tables_exist(with_added_columns=True)):
        db.disconnect()
        raise SystemExit(SCHEMA_OUTDATED)
    return db


def make_keys(config: ConfigReader) -> GeminiKeys:
    """The Gemini entries of the app's AI list, each client with a request timeout.

    Args:
        config: The app's configuration.

    Returns:
        The entries for the Batch API and the embeddings, in list order.

    Raises:
        NoGeminiEntry: The AI list has no Gemini entry.
    """
    return GeminiKeys.from_settings(config.settings, timeout=REQUEST_TIMEOUT_MS / 1000)


def _common_parser() -> argparse.ArgumentParser:
    """Options every command takes."""
    common = argparse.ArgumentParser(add_help=False)
    common.add_argument("--config", type=Path,
                        help="config.json to read the database settings and the "
                             "Gemini key from, read-only (default: the app's)")
    common.add_argument("--db-name",
                        help="database to use instead of database.postgres_database")
    return common


def _sampling_parser() -> argparse.ArgumentParser:
    """Options that choose the websites."""
    sampling = argparse.ArgumentParser(add_help=False)
    sampling.add_argument("--scope", default=DEFAULT_SCOPE, choices=sorted(SCOPES))
    sampling.add_argument("--sample", type=int,
                          help="draw this many websites (default: the whole scope)")
    sampling.add_argument("--seed", type=int, default=DEFAULT_SEED,
                          help="seed of the hash order (default %(default)s)")
    sampling.add_argument("--part-weights", metavar="PART=W,...",
                          help="e.g. verbaende=0.5,osm_contact=0.5 (default: "
                               "proportional to the parts' sizes)")
    return sampling


def _judge_parser() -> argparse.ArgumentParser:
    """Options that are part of the run identity."""
    judge = argparse.ArgumentParser(add_help=False)
    judge.add_argument("--judge-model", choices=sorted(JUDGE_MODELS))
    thinking = judge.add_mutually_exclusive_group()
    thinking.add_argument("--thinking-budget", type=int,
                          help="2.5 models: thinking tokens per call, 0 = off")
    thinking.add_argument("--thinking-level", type=str.lower,
                          choices=THINKING_LEVELS, help="Gemini 3 models")
    judge.add_argument("--temperature", type=float, default=None,
                       help=f"{DEFAULT_TEMPERATURE:g} by default; a model that "
                            f"takes none (Gemini 3) runs at "
                            f"{MODEL_DEFAULT_TEMPERATURE:g}")
    judge.add_argument("--max-output-tokens", type=int,
                       default=DEFAULT_MAX_OUTPUT_TOKENS)
    judge.add_argument("--top-k", type=int, default=DEFAULT_TOP_K)
    judge.add_argument("--mode", choices=MODES, default="interactive",
                       help="interactive calls, or the Gemini Batch API at half "
                            "the price (results within 24 h; poll them)")
    judge.add_argument("--variant", default="",
                       help="tag that keeps otherwise identical runs apart")
    judge.add_argument("--judge-profile", choices=sorted(JUDGE_PROFILES),
                       default=DEFAULT_PROFILE,
                       help="prompt and answer shape (short: the compact prompt "
                            "for gemini-2.5-flash-lite)")
    judge.add_argument("--retrieval", choices=("vector", "hybrid"),
                       default="vector",
                       help="candidate ranking: embeddings alone, or fused with "
                            "a lexical BM25 ranking")
    judge.add_argument("--lexical-weight", type=float,
                       default=DEFAULT_LEXICAL_WEIGHT,
                       help="weight of the lexical ranking in a hybrid fusion")
    judge.add_argument("--detailed-candidates", type=int, default=0,
                       help="candidates shown with their full description; the "
                            "rest get a title line (0 = all in full)")
    return judge


def build_parser() -> argparse.ArgumentParser:
    """The command line."""
    common, sampling, judge = _common_parser(), _sampling_parser(), _judge_parser()
    parser = argparse.ArgumentParser(
        prog="python -m enrichment.wz_classifier.batch",
        description="WZ 2025 batch runner: crawl, classify, report, export.")
    sub = parser.add_subparsers(dest="command", required=True)

    cap_help = ("batch mode: the key's batch enqueued-token limit for the model, "
                "as Google's rate-limits page gives it (Tier 1 3000000, the "
                "default; Tier 2 400000000; Tier 3 1000000000). Jobs fill "
                f"{ENQUEUED_HEADROOM:.0%} of it, prompts counted at "
                f"{ENQUEUE_BYTES_PER_TOKEN:g} bytes per token").replace("%", "%%")
    est = sub.add_parser("estimate", parents=[common, sampling, judge,
                                              _contacts_parser()],
                         help="what a run would crawl, judge and cost (read-only)")
    est.add_argument("--crawl-workers", type=int, default=DEFAULT_CRAWL_WORKERS)
    est.add_argument("--job-size", type=int, default=DEFAULT_JOB_SIZE)
    est.add_argument("--max-enqueued-tokens", type=int,
                     default=DEFAULT_MAX_ENQUEUED_TOKENS, help=cap_help)

    run = sub.add_parser("run", parents=[common, sampling, judge, _contacts_parser()],
                         help="crawl, classify, read contacts; needs --yes and "
                              "--budget-usd")
    run.add_argument("--stage", choices=STAGES, default="all")
    run.add_argument("--yes", action="store_true",
                     help="confirm: classify sends paid API requests")
    run.add_argument("--budget-usd", type=float,
                     help="the most this invocation may spend")
    run.add_argument("--workers", type=int, default=DEFAULT_WORKERS,
                     help=f"judge calls in flight (max {MAX_WORKERS})")
    run.add_argument("--crawl-workers", type=int, default=DEFAULT_CRAWL_WORKERS,
                     help=f"fetch threads (max {MAX_CRAWL_WORKERS})")
    run.add_argument("--job-size", type=int, default=DEFAULT_JOB_SIZE,
                     help="requests per Gemini batch job (batch mode)")
    run.add_argument("--max-enqueued-tokens", type=int,
                     default=DEFAULT_MAX_ENQUEUED_TOKENS, help=cap_help)
    run.add_argument("--until-done", action="store_true",
                     help="batch mode: keep going until the run's queue is empty: "
                          "poll, and submit the next round whenever running jobs "
                          "free capacity; --budget-usd covers all rounds together. "
                          "With --stage all this is the pipeline: crawl a portion, "
                          "submit what is ready, crawl on (the full-run command)")
    run.add_argument("--skip-classified", action="store_true",
                     help="with --stage all --until-done (the pipeline): the app's "
                          "mode: skip websites another run already classified or "
                          "still owes a verdict for, and collect and pay every "
                          "run's open jobs")
    run.add_argument("--interval", type=float, default=DEFAULT_POLL_INTERVAL,
                     help="seconds between polls with --until-done")
    run.add_argument("--results-dir", type=Path,
                     help="with --until-done: where downloaded results are kept "
                          "(default: <app data dir>/wz_batch_results)")

    batch = sub.add_parser("batch", help="Gemini Batch API jobs")
    batch_sub = batch.add_subparsers(dest="batch_command", required=True)
    status = batch_sub.add_parser("status", parents=[common],
                                  help="list jobs and refresh their state")
    status.add_argument("--run", type=int)
    status.add_argument("--all", action="store_true", help="resolved jobs too")
    poll = batch_sub.add_parser("poll", parents=[common],
                                help="collect finished jobs into the database")
    poll.add_argument("--run", type=int)
    poll.add_argument("--wait", action="store_true",
                      help="keep polling while jobs are still running at Google")
    poll.add_argument("--interval", type=float, default=60.0,
                      help="seconds between polls with --wait")
    poll.add_argument("--results-dir", type=Path,
                      help="where downloaded results are kept (default: "
                           "<app data dir>/wz_batch_results)")
    cancel = batch_sub.add_parser("cancel", parents=[common], help="cancel a job")
    cancel.add_argument("job", help="local job id or batches/... name")
    recollect = batch_sub.add_parser(
        "recollect", parents=[common],
        help="read a held job's saved results again (nothing is downloaded)")
    recollect.add_argument("job", help="local job id or batches/... name")
    recollect.add_argument("--force", action="store_true",
                           help="store even if too many lines are unreadable")
    abandon = batch_sub.add_parser(
        "abandon", parents=[common],
        help="give up on a job; its websites go back to the queue unattempted")
    abandon.add_argument("job", help="local job id or batches/... name")
    abandon.add_argument("--force", action="store_true",
                         help="also when it is still running at Google (its "
                              "answers are paid for and lost)")

    sub.add_parser("runs", parents=[common], help="list runs")
    for name in ("publish", "unpublish"):
        command = sub.add_parser(name, parents=[common],
                                 help=f"{name} a run's verdicts")
        command.add_argument("run_id", type=int)
    contacts = sub.add_parser(
        "contacts", parents=[common],
        help="apply a run's stored Impressum contacts to companies again "
             "(publish does it; use this after applying an export elsewhere)")
    contacts.add_argument("run_id", type=int)
    compare = sub.add_parser("compare", parents=[common],
                             help="primary codes of two runs on the same documents")
    compare.add_argument("run_a", type=int)
    compare.add_argument("run_b", type=int)
    compare.add_argument("--csv", type=Path)
    show = sub.add_parser("show", parents=[common], help="one website's verdicts")
    show.add_argument("website")
    report = sub.add_parser("report", parents=[common],
                            help="summary and CSV of one run")
    report.add_argument("run_id", type=int)
    report.add_argument("--csv", type=Path)
    report.add_argument("--sample", type=int,
                        help="cover this sample instead of the run's last one")
    report.add_argument("--seed", type=int)
    report.add_argument("--part-weights")
    report.add_argument("--scope", choices=sorted(SCOPES))
    export = sub.add_parser("export", parents=[common],
                            help="SQL script that applies a run to another database")
    export.add_argument("run_id", type=int)
    export.add_argument("--out", type=Path, required=True)
    export.add_argument("--with-crawl-cache", action="store_true")
    return parser


def settings_from_args(parser: argparse.ArgumentParser,
                       args: argparse.Namespace) -> JudgeSettings:
    """Judge settings from the command line, or a usage error (exit 2)."""
    if not args.judge_model:
        parser.error("--judge-model is required: the model is part of the run")
    temperature = args.temperature
    if temperature is None:
        spec = JUDGE_MODELS.get(args.judge_model)
        temperature = (MODEL_DEFAULT_TEMPERATURE
                       if spec is not None and not spec.sampling
                       else DEFAULT_TEMPERATURE)
    settings = JudgeSettings(
        model=args.judge_model, thinking_budget=args.thinking_budget,
        thinking_level=args.thinking_level, temperature=temperature,
        max_output_tokens=args.max_output_tokens, top_k=args.top_k,
        mode=args.mode, variant=args.variant, profile=args.judge_profile,
        candidates=CandidateConfig(
            mode=args.retrieval, lexical_weight=args.lexical_weight,
            detailed=args.detailed_candidates))
    try:
        for warning in settings.check():
            logger.warning(warning)
    except ValueError as exc:
        parser.error(str(exc))
    return settings


def _check_sampling(parser: argparse.ArgumentParser,
                    args: argparse.Namespace) -> None:
    """Usage errors in the sampling options."""
    if args.sample is not None and args.sample < 1:
        parser.error("--sample must be at least 1")
    if args.part_weights and args.sample is None:
        parser.error("--part-weights needs --sample")
    if args.part_weights:
        parts = [name for name, _ in scope_parts(args.scope)]
        try:
            parse_part_weights(args.part_weights, parts)
        except ValueError as exc:
            parser.error(str(exc))


class _StopOnInterrupt:
    """First Ctrl+C sets a stop event; the second raises KeyboardInterrupt."""

    #: What the first Ctrl+C prints.
    MESSAGE = ("stopping: no new requests; waiting for those in flight "
               "(Ctrl+C again to abandon them)")

    def __init__(self, event: threading.Event, message: str | None = None) -> None:
        """Remember the event to set.

        Args:
            event: Set by the first Ctrl+C.
            message: Printed then; :attr:`MESSAGE` when omitted.
        """
        self.event = event
        self.message = message or self.MESSAGE
        self.previous = None

    def __enter__(self) -> _StopOnInterrupt:
        """Install the handler (main thread only)."""
        if threading.current_thread() is threading.main_thread():
            self.previous = signal.signal(signal.SIGINT, self._handle)
        return self

    def __exit__(self, *exc_info) -> None:
        """Restore the previous handler."""
        if self.previous is not None:
            signal.signal(signal.SIGINT, self.previous)

    def _handle(self, signum, frame) -> None:
        """Stop gracefully once, abort the second time."""
        if self.event.is_set():
            raise KeyboardInterrupt
        self.event.set()
        print(f"\n{self.message}", file=sys.stderr)


def _print_run_result(result: BatchResult) -> None:
    """Summarise ``run_batch`` for the terminal."""
    crawl = result.crawl
    if crawl is not None:
        statuses = ", ".join(f"{name} {count}" for name, count
                             in crawl.statuses.most_common())
        print(f"crawl     {crawl.considered} websites, {crawl.cached} cached, "
              f"{crawl.crawled} crawled in {crawl.seconds:.0f}s ({statuses}); "
              f"stored {crawl.stored}"
              + (f", {crawl.store_failed} NOT stored" if crawl.store_failed else "")
              + (f", {crawl.crashed} crawls raised" if crawl.crashed else "")
              + (f", {crawl.not_recorded} left uncrawled (network)"
                 if crawl.not_recorded else "")
              + (f", {crawl.requeued} crawled again after a network drop"
                 if crawl.requeued else "")
              + (f" - STOPPED: {crawl.reason}" if crawl.stopped else ""))
    summary = result.classify
    if summary is not None:
        usage = summary.usage
        print(f"classify  run {summary.run_id}: judged {summary.judged} (coded "
              f"{summary.coded}, refused {summary.refused}), errors "
              f"{summary.errors}, reused {summary.reused}; stored {summary.stored}")
        print(f"tokens    prompt {usage.prompt_tokens:,} (cached "
              f"{usage.cached_tokens:,}), output {usage.output_tokens:,}, "
              f"thinking {usage.thinking_tokens:,}; embedded "
              f"{usage.embed_chars:,} chars")
        print(f"cost      ${usage.cost_usd:.4f}"
              + (f" (+ up to ${summary.uncertain_usd:.4f} for failed calls that "
                 f"may have been billed)" if summary.uncertain_usd else ""))
        print(f"status    {summary.status}"
              + (f": {summary.reason}" if summary.reason else ""))
    if result.submit is not None:
        from enrichment.wz_classifier.batch_jobs import format_submit

        print(format_submit(result.submit))
    if result.until_done is not None:
        from enrichment.wz_classifier.batch_jobs import format_until_done

        print(format_until_done(result.until_done))
    if result.contacts is not None:
        print(_format_contacts_result(result.contacts))
    if result.pipeline is not None:
        from enrichment.wz_classifier.pipeline import format_pipeline

        print(format_pipeline(result.pipeline))


def _format_contacts_result(contacts) -> str:
    """The contacts stage's summary, in whichever mode it ran."""
    from enrichment.wz_classifier.batch_jobs import (
        SubmitSummary,
        UntilDoneSummary,
        format_submit,
        format_until_done,
    )
    from enrichment.wz_classifier.contacts_stage import format_contacts_stage

    if isinstance(contacts, UntilDoneSummary):
        return ("contacts  " + format_until_done(contacts)
                + f"\ncontacts  read {contacts.contacts_read:,}, failed "
                  f"{contacts.contacts_failed:,}")
    if isinstance(contacts, SubmitSummary):
        return (f"contacts  {contacts.answered:,} sites without an Impressum "
                f"answered at once\n" + format_submit(contacts))
    return format_contacts_stage(contacts)


#: Smallest ``--max-enqueued-tokens`` accepted: one prompt alone counts
#: several thousand tokens.
MIN_ENQUEUED_TOKENS = 10_000


def _contacts_parser() -> argparse.ArgumentParser:
    """Options of the contacts stage, shared by ``run`` and ``estimate``."""
    from enrichment.wz_classifier.contacts import DEFAULT_CONTACTS_MODEL

    contacts = argparse.ArgumentParser(add_help=False)
    contacts.add_argument("--contacts", action="store_true",
                          help="with --stage all: read CEO, e-mail and address "
                               "from the Impressum after classifying (a separate "
                               "call; applied to companies on publish)")
    contacts.add_argument("--contacts-model", choices=sorted(JUDGE_MODELS),
                          default=DEFAULT_CONTACTS_MODEL)
    contacts.add_argument("--contacts-mode", choices=MODES,
                          help="interactive or batch for the contacts stage "
                               "(default: --mode)")
    return contacts


def _check_contacts_args(parser: argparse.ArgumentParser,
                         args: argparse.Namespace) -> None:
    """Refuse contacts options that do not fit the stage."""
    if args.contacts and args.stage != "all":
        parser.error("--contacts runs the contacts stage after classifying, with "
                     "--stage all; use --stage contacts on its own")
    contacts_batch = (args.contacts_mode or args.mode) == "batch"
    if args.stage == "contacts" and args.until_done and not contacts_batch:
        parser.error("--until-done needs --contacts-mode batch for the contacts "
                     "stage")


def check_run_args(parser: argparse.ArgumentParser,
                   args: argparse.Namespace) -> JudgeSettings | None:
    """Refuse a ``run`` before anything is read or connected (exit 2).

    Args:
        parser: The parser, for ``parser.error``.
        args: The parsed ``run`` arguments.

    Returns:
        The judge settings, or None for a crawl-only run.
    """
    if not args.yes:
        parser.error("run sends paid API requests and writes to the database: "
                     "pass --yes")
    settings = None
    if args.stage in ("classify", "contacts", "all"):
        if args.budget_usd is None:
            parser.error("--budget-usd is required: it caps what this run spends")
        if args.budget_usd <= 0:
            parser.error("--budget-usd must be positive")
        settings = settings_from_args(parser, args)
    _check_sampling(parser, args)
    if args.job_size < 1:
        parser.error("--job-size must be at least 1")
    if args.max_enqueued_tokens < MIN_ENQUEUED_TOKENS:
        parser.error(f"--max-enqueued-tokens must be at least "
                     f"{MIN_ENQUEUED_TOKENS:,}: one prompt alone counts several "
                     f"thousand tokens")
    _check_contacts_args(parser, args)
    if args.until_done and args.stage != "contacts" and (
            settings is None or settings.mode != "batch"):
        parser.error("--until-done needs --mode batch and a classify stage")
    if args.interval <= 0:
        parser.error("--interval must be positive")
    return settings


def _command_run(args, config: ConfigReader, settings: JudgeSettings | None) -> int:
    """``run``, after :func:`check_run_args`."""
    classify = settings is not None  # classify or contacts: needs the WZ tables
    db = open_database(config, args.db_name)
    try:
        client = None
        if classify:
            if not WzStore(db).wz_tables_exist(with_added_columns=True):
                raise SystemExit(SCHEMA_OUTDATED)
            client = make_keys(config)
        options = BatchOptions(
            scope=args.scope, sample=args.sample, seed=args.seed,
            part_weights=args.part_weights, stage=args.stage, workers=args.workers,
            crawl_workers=args.crawl_workers, budget_usd=args.budget_usd,
            job_size=args.job_size, max_enqueued_tokens=args.max_enqueued_tokens,
            until_done=args.until_done, poll_interval=args.interval,
            results_dir=args.results_dir, contacts=args.contacts,
            contacts_model=args.contacts_model,
            contacts_mode=args.contacts_mode or args.mode,
            skip_classified=args.skip_classified)
        stop = threading.Event()
        extract_config = _extract_config(config)
        message = None
        if args.until_done:
            message = ("stopping: no new batch jobs; jobs already submitted keep "
                       "running at Google and 'batch poll --wait' collects them "
                       "(Ctrl+C again to abort at once)")
        with _StopOnInterrupt(stop, message):
            try:
                result = run_batch(db, options, settings, client=client,
                                   stop_event=stop, extract_config=extract_config)
            except RunBusy as exc:
                print(f"refused: {exc}")
                return 1
        _print_run_result(result)
        return _run_exit_code(result)
    finally:
        db.disconnect()


def _run_exit_code(result: BatchResult) -> int:
    """0 when every stage that ran finished its work, else 1."""
    if result.pipeline is not None:
        return 0 if result.pipeline.status == "completed" else 1
    if result.crawl is not None and result.crawl.stopped:
        return 1
    if result.classify is not None and result.classify.status != "completed":
        return 1
    if result.until_done is not None and result.until_done.status != "completed":
        return 1
    if result.submit is not None and not result.submit.ok:
        return 1
    contacts = result.contacts
    if contacts is not None and not (contacts.ok if hasattr(contacts, "ok")
                                     else contacts.status == "completed"):
        return 1
    return 0


def _extract_config(config: ConfigReader):
    """The extractor settings from ``config.json``, with Playwright off.

    The batch crawls over HTTP only: a browser per worker thread would have
    to be closed on that thread, and the throughput figures were measured
    without one.
    """
    from enrichment.site_extractor.models import config_from_mapping

    return replace(config_from_mapping(config.settings.extractor.model_dump()),
                   use_playwright=False)


def _contacts_estimate_text(db, figures: dict, args) -> str:
    """The contacts stage's figures for ``estimate --contacts``."""
    from enrichment.wz_classifier.contacts_stage import (
        ContactsSettings,
        contacts_estimate,
        format_contacts_estimate,
        load_contacts_template,
    )

    settings = ContactsSettings.build(args.contacts_model,
                                      args.contacts_mode or args.mode,
                                      load_contacts_template())
    contacts = contacts_estimate(db, figures["run"], figures["ok_sites"],
                                 figures["documents"], settings)
    total = suggested_budget(figures) + math.ceil(contacts["worst_usd"] * 2) / 2
    return (format_contacts_estimate(contacts)
            + f"\n--budget-usd   {total:.2f} suggested for --stage all --contacts "
              f"(the WZ suggestion plus the contacts worst case)")


def _command_estimate(args, config: ConfigReader, settings: JudgeSettings) -> int:
    """``estimate``, after its arguments were checked."""
    db = open_database(config, args.db_name)
    try:
        sample = sample_for(db, args.scope, args.sample, args.seed, args.part_weights)
        figures = estimate(db, sample, settings, load_resources(profile=settings.profile),
                           crawl_workers=args.crawl_workers, job_size=args.job_size,
                           max_enqueued_tokens=args.max_enqueued_tokens)
        wz = WzStore(db)
        scope_counts = (wz.count_wz_scope(args.scope) if wz.wz_tables_exist()
                        else None)
        print(format_estimate(figures, scope_counts))
        if args.contacts:
            print(_contacts_estimate_text(db, figures, args))
        return 0
    finally:
        db.disconnect()


def main(argv: Sequence[str] | None = None) -> int:
    """Command-line entry point.

    Args:
        argv: Arguments; ``sys.argv[1:]`` when omitted.

    Returns:
        Exit code: 0 done, 1 stopped early or failed, 2 usage error.
    """
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        # A Windows console without UTF-8 must not crash on a German title.
        sys.stdout.reconfigure(errors="backslashreplace")
    except (AttributeError, ValueError, OSError):
        pass
    logging.basicConfig(level=logging.INFO,
                        format="%(asctime)s %(levelname)s %(message)s",
                        datefmt="%H:%M:%S")
    for noisy in ("httpx", "google_genai", "google_genai.models"):
        logging.getLogger(noisy).setLevel(logging.WARNING)
    settings = None
    if args.command == "run":
        settings = check_run_args(parser, args)
    elif args.command == "estimate":
        settings = settings_from_args(parser, args)
        _check_sampling(parser, args)
        if args.max_enqueued_tokens < MIN_ENQUEUED_TOKENS:
            parser.error(f"--max-enqueued-tokens must be at least "
                         f"{MIN_ENQUEUED_TOKENS:,}")
    config_path = args.config or default_config_path()
    try:
        config = ReadOnlyConfig(config_path)
    except ConfigError as exc:
        parser.error(str(exc))
    if args.command == "run":
        return _command_run(args, config, settings)
    if args.command == "estimate":
        return _command_estimate(args, config, settings)
    if args.command == "batch":
        from enrichment.wz_classifier.batch_jobs import command_batch

        return command_batch(args, config)
    from enrichment.wz_classifier.report import command_report

    return command_report(args, config)


if __name__ == "__main__":
    raise SystemExit(main())

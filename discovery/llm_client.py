#!/usr/bin/env python3
"""LLM access for the discovery module — candidate search and query refinement.

Provider-agnostic by design: the pipeline only depends on
:class:`DiscoveryLLM`'s two methods, so swapping Gemini for another vendor is
a matter of adding a second implementation. The shipped implementation is
:class:`GeminiDiscoveryLLM`.

Why Gemini with the Google Search tool rather than a separate SERP API: the
whole application already runs its AI calls through one LLM client
(:mod:`shared.llm`) with one ordered entry list, one retry engine and one
classification of failures — a second provider would mean a second retry path,
a second cost log and a second key to configure. Discovery uses the Gemini
entries of that list, in list order, with discovery's own model setting.

Output handling — measured against the live API, because the docs do not say:

===========================  ========  ====================================
config on a grounded call    searches  effect
===========================  ========  ====================================
tools only                   yes       answer is prose + fences
tools + response_mime_type   yes       answer is clean JSON
tools + response_schema      **NO**    schema silently wins, search is
                                       skipped, model answers from memory
===========================  ========  ====================================

A full ``response_schema`` therefore must NOT be set on the search call: it
returns perfectly well-formed JSON built from the model's training data, which
is the exact failure this module exists to avoid — and nothing in the response
flags it. The search uses ``response_mime_type='application/json'`` only (clean
JSON, grounding intact) and leans on :func:`parse_json_array` plus one repair
retry for structure. The ungrounded refinement call has no such constraint and
does use a full schema.

Callers are warned when a grounded search reports zero web searches: the answer
then came from memory, and the run's freshness guarantee did not hold.

The API stays on ``generate_content``. Google now recommends the newer
Interactions API for greenfield work, but ``generateContent`` is explicitly
"fully supported", while ``client.interactions`` in the pinned SDK still warns
that it is experimental — not a trade worth making for a production tool.
"""
from __future__ import annotations

import json
import logging
import re
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Optional, Protocol

from google.genai import errors as genai_errors
from google.genai import types as genai_types

from shared.llm.client import LLMClient
from shared.llm.errors import ErrorKind, LLMError, no_answer_now
from shared.llm.gate import Gate
from shared.llm.pii import Policy
from shared.llm.retry import LLMEvent
from shared.paths import get_resource_path

logger = logging.getLogger(__name__)

_FENCE_RE = re.compile(r"```(?:json)?\s*(.*?)\s*```", re.DOTALL)

# The grounded search cannot use a response schema (it would suppress the web
# search), so nothing pins the field names: the same prompt yields "name" on
# one call and "company_name" on the next. Accepting the obvious aliases costs
# nothing and turns a total parse failure into a normal result.
_NAME_KEYS = ("name", "company_name", "company", "title", "firma")
_URL_KEYS = ("url", "website", "homepage", "link", "site", "web")


class DiscoveryLLMError(Exception):
    """Raised when the model could not produce a usable answer."""


@dataclass
class Usage:
    """Token accounting for one discovery run.

    Attributes:
        tokens_in: Prompt tokens across all calls. On a grounded call this
            includes the retrieved web content, which dwarfs the prompt itself
            (measured: 303 → 2800-4700 tokens).
        tokens_out: Answer tokens across all calls.
        tokens_thinking: Reasoning tokens. Billed as output and by far the
            largest single item on a thinking model — measured around 5000 per
            grounded search against ~600 answer tokens — yet invisible unless
            read explicitly. Capped via ``discovery.thinking_budget``.
        calls: Number of model invocations.
        search_queries: Web searches reported by ``grounding_metadata``.
            Unreliable: some models retrieve without populating it, so treat a
            zero here as "unknown", not as "no search" — use
            :attr:`GeminiDiscoveryLLM.last_search_queries` and the prompt-token
            inflation instead.
    """

    tokens_in: int = 0
    tokens_out: int = 0
    tokens_thinking: int = 0
    calls: int = 0
    search_queries: int = 0

    @property
    def billed_out(self) -> int:
        """Total billed output tokens (answer + reasoning)."""
        return self.tokens_out + self.tokens_thinking

    def add(self, usage: dict) -> None:
        """Accumulate the token counts of one answer.

        Args:
            usage: ``LLMResult.usage`` (``input``, ``output``, ``thinking``,
                ``searches``); a missing count adds nothing.
        """
        self.calls += 1
        self.tokens_in += int(usage.get("input", 0) or 0)
        self.tokens_out += int(usage.get("output", 0) or 0)
        self.tokens_thinking += int(usage.get("thinking", 0) or 0)
        self.search_queries += int(usage.get("searches", 0) or 0)


@dataclass
class RefineResult:
    """Outcome of the query-refinement preflight.

    Attributes:
        ok: True when the query is specific enough to search with.
        query: The refined query; only meaningful when ``ok`` is True.
        question: Clarifying question to show the user when ``ok`` is False.
        suggestions: Ready-to-use refined queries offered alongside the question.
    """

    ok: bool
    query: str = ""
    question: str = ""
    suggestions: list[str] = field(default_factory=list)


class DiscoveryLLM(Protocol):
    """Interface the discovery pipeline depends on."""

    def refine_query(self, query: str) -> RefineResult:
        """Judge whether *query* is specific enough, or ask for a refinement."""

    def search_suppliers(
        self, query: str, count: int, exclude_domains: Optional[list[str]] = None
    ) -> list[dict]:
        """Return up to *count* ``{name, url}`` supplier candidates."""


def strip_fences(text: str) -> str:
    """Remove markdown code fences from a model answer.

    Args:
        text: Raw model output.

    Returns:
        The fenced content when a fence is present, otherwise *text* stripped.
    """
    if not text:
        return ""
    match = _FENCE_RE.search(text)
    return (match.group(1) if match else text).strip()


def parse_json_array(text: str) -> list[dict]:
    """Parse a model answer into a list of ``{name, url}`` dicts.

    Tolerates code fences and leading/trailing prose (grounded answers often
    carry a sentence of commentary), but never guesses: entries that are not
    objects with usable ``name`` and ``url`` strings are dropped.

    Args:
        text: Raw model output.

    Returns:
        List of validated dicts, possibly empty.

    Raises:
        DiscoveryLLMError: When no JSON array could be located or decoded.
    """
    payload = strip_fences(text)
    if not payload:
        raise DiscoveryLLMError("model returned an empty answer")

    start, end = payload.find("["), payload.rfind("]")
    if start == -1 or end == -1 or end < start:
        raise DiscoveryLLMError(
            f"no JSON array in answer (first 200 chars: {payload[:200]!r})"
        )

    try:
        data = json.loads(payload[start:end + 1])
    except json.JSONDecodeError as exc:
        raise DiscoveryLLMError(f"invalid JSON: {exc}") from exc

    if not isinstance(data, list):
        raise DiscoveryLLMError(f"expected a JSON array, got {type(data).__name__}")

    items: list[dict] = []
    for entry in data:
        if not isinstance(entry, dict):
            continue
        name = _first_value(entry, _NAME_KEYS)
        url = _first_value(entry, _URL_KEYS)
        if name and url:
            items.append({"name": name, "url": url})
    return items


def _first_value(entry: dict, keys: tuple[str, ...]) -> str:
    """Return the first non-empty string among *keys*, matched case-insensitively.

    Args:
        entry: One decoded JSON object from the model.
        keys: Candidate key names in priority order.

    Returns:
        The stripped value, or an empty string when no key carries one.
    """
    lowered = {str(k).lower(): v for k, v in entry.items()}
    for key in keys:
        value = lowered.get(key)
        if isinstance(value, str) and value.strip():
            return value.strip()
    return ""


def parse_json_object(text: str) -> dict:
    """Parse a model answer into a single JSON object.

    Args:
        text: Raw model output.

    Returns:
        The decoded object.

    Raises:
        DiscoveryLLMError: When no JSON object could be located or decoded.
    """
    payload = strip_fences(text)
    start, end = payload.find("{"), payload.rfind("}")
    if start == -1 or end == -1 or end < start:
        raise DiscoveryLLMError(
            f"no JSON object in answer (first 200 chars: {payload[:200]!r})"
        )
    try:
        data = json.loads(payload[start:end + 1])
    except json.JSONDecodeError as exc:
        raise DiscoveryLLMError(f"invalid JSON: {exc}") from exc
    if not isinstance(data, dict):
        raise DiscoveryLLMError(f"expected a JSON object, got {type(data).__name__}")
    return data


def _refine_schema():
    """Return the response schema for the query-refinement preflight."""
    return genai_types.Schema(
        type=genai_types.Type.OBJECT,
        required=["ok"],
        properties={
            "ok": genai_types.Schema(
                type=genai_types.Type.BOOLEAN,
                description="True when the query is specific enough to search",
            ),
            "query": genai_types.Schema(
                type=genai_types.Type.STRING,
                description="The refined query; only meaningful when ok is true",
            ),
            "question": genai_types.Schema(
                type=genai_types.Type.STRING,
                description="One short clarifying question when ok is false",
            ),
            "suggestions": genai_types.Schema(
                type=genai_types.Type.ARRAY,
                items=genai_types.Schema(type=genai_types.Type.STRING),
                description="2-4 ready-to-use refined queries when ok is false",
            ),
        },
    )


def _load_prompt(filename: str) -> str:
    """Read a prompt template from ``prompts/``.

    Args:
        filename: File name inside the prompts directory.

    Returns:
        Template text.

    Raises:
        DiscoveryLLMError: When the file cannot be read.
    """
    try:
        with open(get_resource_path(f"prompts/{filename}"), "r", encoding="utf-8") as fh:
            return fh.read()
    except OSError as exc:
        raise DiscoveryLLMError(f"cannot read prompts/{filename}: {exc}") from exc


class GeminiDiscoveryLLM:
    """Gemini implementation of :class:`DiscoveryLLM`, grounded in Google Search.

    Only the supplier search enables the search tool; query refinement is pure
    judgment and runs ungrounded, which keeps it cheap and fast.
    """

    def __init__(
        self,
        llm: LLMClient,
        model: str,
        *,
        gate: Optional[Gate] = None,
        on_event: Optional[Callable[[LLMEvent], None]] = None,
        timeout: int = 180,
        thinking_budget: int = 0,
    ) -> None:
        """Initialise the client.

        Args:
            llm: The process-wide LLM client; discovery uses its Gemini
                entries in list order.
            model: Model name (``discovery.model``) — discovery runs a handful
                of calls per run, so a stronger model than the per-company
                enrichment one is worth it. Prefer a ``-latest`` alias: pinned
                versions get retired and then answer 404 ("no longer available
                to new users").
            gate: Stop of the run; every wait of the LLM client ends on Stop.
            on_event: Gets the LLM client's failovers and waits.
            timeout: Per-request timeout in seconds. Grounded searches are slow
                (the model runs several web queries before answering).
            thinking_budget: Cap on reasoning tokens, which are billed as
                output and measured ~5000 per grounded search — the single
                largest cost item. 0 leaves the model's default in place;
                a few hundred cut both cost and latency roughly threefold in
                testing. Note that some models reject a budget of 0 outright,
                so "off" is expressed as "leave the default alone".
        """
        self._llm = llm
        self._model = model
        self._gate = gate
        self._on_event = on_event
        self._timeout = max(1, int(timeout))
        self._thinking_budget = thinking_budget
        self.usage = Usage()
        # Web searches the most recent search_suppliers call reported. Zero
        # means "not reported", not necessarily "none" — see _was_grounded.
        self.last_search_queries = 0
        # Whether the most recent search actually retrieved from the web.
        self.last_grounded = False

    # ------------------------------------------------------------------
    # Public API
    # ------------------------------------------------------------------

    def refine_query(self, query: str) -> RefineResult:
        """Judge whether *query* is specific enough to search with.

        Args:
            query: Raw product query as typed by the user.

        Returns:
            A :class:`RefineResult`. On any model or parsing failure the query
            is passed through unchanged (``ok=True``) — refinement is a helper,
            never a gate that can block the run.
        """
        prompt = _load_prompt("discovery_refine.txt").replace("{query}", query)
        try:
            answer = self._generate(prompt, grounded=False, schema=_refine_schema())
            data = parse_json_object(answer)
        except DiscoveryLLMError as exc:
            logger.warning(f"Query refinement failed ({exc}) — using the query as typed")
            return RefineResult(ok=True, query=query)

        if data.get("ok"):
            return RefineResult(ok=True, query=str(data.get("query") or query).strip())

        suggestions = [
            str(s).strip() for s in (data.get("suggestions") or []) if str(s).strip()
        ]
        return RefineResult(
            ok=False,
            question=str(data.get("question") or "").strip(),
            suggestions=suggestions,
        )

    def search_suppliers(
        self, query: str, count: int, exclude_domains: Optional[list[str]] = None
    ) -> list[dict]:
        """Search the web for suppliers matching *query*.

        Args:
            query: Refined product query.
            count: Ceiling on how many candidates to return.
            exclude_domains: Domains already accepted; the model is told not to
                repeat them (used by the top-up round).

        Returns:
            List of ``{name, url}`` dicts, possibly shorter than *count* and
            possibly empty.

        Raises:
            DiscoveryLLMError: When both the initial call and the repair retry
                produced unparsable output, or the API kept failing.
        """
        before_in = self.usage.tokens_in
        before_queries = self.usage.search_queries
        prompt = self._build_search_prompt(query, count, exclude_domains)

        answer = self._generate(prompt, grounded=True, schema=None)
        try:
            results = parse_json_array(answer)
        except DiscoveryLLMError as exc:
            logger.warning(f"Discovery answer unparsable ({exc}) — retrying with repair prompt")
            repair = (
                f"{prompt}\n\n"
                "Your previous answer was not valid JSON. Reply with the JSON array "
                "ONLY — starting with '[' and ending with ']'. No markdown fences, "
                "no explanation, no text before or after."
            )
            answer = self._generate(repair, grounded=True, schema=None)
            results = parse_json_array(answer)

        self.last_search_queries = self.usage.search_queries - before_queries
        self.last_grounded = self._was_grounded(prompt, self.usage.tokens_in - before_in)
        if not self.last_grounded:
            logger.warning(
                f"Discovery search for {query!r} shows no sign of a web search — "
                f"the model likely answered from its training data, so the list "
                f"may be out of date"
            )
        return results

    def _was_grounded(self, prompt: str, prompt_tokens: int) -> bool:
        """Decide whether the search call actually retrieved from the web.

        ``grounding_metadata`` is not a usable signal on its own: some models
        retrieve without ever populating it. Retrieved pages are billed as
        prompt tokens though, so a prompt that comes back several times larger
        than what was sent is direct evidence that content was pulled in
        (measured: 303 tokens sent, 2800-4700 billed).

        Args:
            prompt: The prompt text that was sent.
            prompt_tokens: Prompt tokens the API billed for the call(s).

        Returns:
            True when the model reported searches or the prompt was inflated.
        """
        if self.last_search_queries > 0:
            return True
        # ~4 chars per token is rough, so require a 2x margin before calling it
        # inflated — well below the 9-15x seen on real grounded calls.
        estimated = max(1, len(prompt) // 4)
        return prompt_tokens > estimated * 2

    # ------------------------------------------------------------------
    # Internals
    # ------------------------------------------------------------------

    @staticmethod
    def _build_search_prompt(
        query: str, count: int, exclude_domains: Optional[list[str]]
    ) -> str:
        """Fill the search prompt template.

        Args:
            query: Refined product query.
            count: Ceiling on returned candidates.
            exclude_domains: Domains to explicitly rule out, or None.

        Returns:
            Ready-to-send prompt text.
        """
        if exclude_domains:
            listed = ", ".join(sorted(exclude_domains))
            exclusions = (
                "7. These domains are already in the list — do NOT return them "
                f"again, and do not return other domains of the same companies: {listed}\n"
            )
        else:
            exclusions = ""
        return (
            _load_prompt("discovery_search.txt")
            .replace("{query}", query)
            .replace("{count}", str(count))
            .replace("{exclusions}", exclusions)
        )

    def _generate(self, prompt: str, grounded: bool, schema) -> str:
        """Call the model through the LLM client and record usage.

        The client tries the Gemini entries in list order and waits as the
        error kinds say (minute limit: next entry; 5xx: same entry again;
        Stop ends every wait). With the search tool only a JSON answer is
        asked for, never a schema — see the module docstring.

        Args:
            prompt: Full prompt text.
            grounded: Whether to enable the Google Search tool.
            schema: Response schema, used only on ungrounded calls.

        Returns:
            The model's raw text answer.

        Raises:
            DiscoveryLLMError: The call failed for this request (bad request,
                timeout, refused, empty) or the discovery model is missing.
            LLMError: No Gemini entry can answer now (``AllEntriesOut``,
                ``STALLED``), the Google search quota is used up
                (``SEARCH_QUOTA``) or Stop was pressed (``STOPPED``); the run ends.
        """
        try:
            result = self._llm.generate_prompt(
                # The user's query and known domains, no page text.
                prompt, task="discovery", pii=Policy.NONE, gate=self._gate,
                on_event=self._on_event,
                schema=None if grounded else schema, as_json=True, web_search=grounded,
                model=self._model, timeout=self._timeout,
                thinking_budget=self._thinking_budget)
        except LLMError as exc:
            if no_answer_now(exc) or exc.kind is ErrorKind.SEARCH_QUOTA:
                raise
            raise DiscoveryLLMError(f"model call failed: {exc.db_message}") from exc
        except genai_errors.APIError as exc:
            # Only a missing discovery model gets here (see LLMClient, model=).
            raise DiscoveryLLMError(
                f"the discovery model {self._model!r} is not available: {exc}") from exc
        self.usage.add(result.usage)
        return result.text.strip()

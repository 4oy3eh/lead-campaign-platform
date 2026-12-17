"""Google Gemini for the LLM client: the SDK call and its error classification.

Every ``genai.Client`` is built here, each with the configured timeout: a
client without one waits forever for a request that hangs. The SDK's own
retries stay off (its default), so the retry engine owns every retry.

Gemini puts the meaning of a 429 into the error details: a ``QuotaFailure``
names the quota (``...PerDay...`` or ``...PerMinute...``) and a ``RetryInfo``
says how long to wait. Both are read from ``APIError.details``.
"""

from __future__ import annotations

import re
import threading
from typing import Any

import httpx
from google import genai
from google.genai import errors as genai_errors
from google.genai import types

from shared.llm.errors import ErrorKind, LLMError

PROVIDER = "gemini"

_QUOTA_FAILURE = "type.googleapis.com/google.rpc.QuotaFailure"
#: Google search (grounding) has its own quotas (1,500 grounded requests a day
#: on Gemini 3, 5,000 free a month). VERIFIED: a 429 carries
#: ``google.rpc.QuotaFailure`` violations with ``quotaId`` and ``quotaMetric``
#: (google/rpc/error_details.proto; the PerDay/PerMinute ids are read the same
#: way). ASSUMED, not confirmed from the docs or the SDK (no grounding 429 was
#: seen yet): the grounding quota names "search" or "grounding" in its quotaId or
#: quotaMetric. Matched conservatively, case-insensitive, in those two fields only,
#: never in the message text.
_SEARCH_QUOTA_WORDS = ("search", "grounding")
_RETRY_INFO = "type.googleapis.com/google.rpc.RetryInfo"
_SECONDS = re.compile(r"^\s*(\d+(?:\.\d+)?)s\s*$")

#: Finish reasons that mean the model refused the content.
_REFUSED = frozenset({"SAFETY", "PROHIBITED_CONTENT", "BLOCKLIST", "SPII"})

_BY_CODE = {
    401: ErrorKind.AUTH,
    403: ErrorKind.AUTH,
    404: ErrorKind.MODEL,
    504: ErrorKind.TIMEOUT,
}


def classify_gemini(exc: BaseException) -> LLMError | None:
    """Return what a Gemini failure means.

    Args:
        exc: What the SDK call raised.

    Returns:
        The classified error, or None when *exc* is not a Gemini or network
        failure (a bug of ours, which must not be retried or hidden).
    """
    if isinstance(exc, genai_errors.APIError):
        return _classify_api_error(exc)
    if isinstance(exc, (httpx.ConnectError, httpx.ConnectTimeout)):
        return LLMError(ErrorKind.NOT_SENT, _describe(exc), provider=PROVIDER)
    if isinstance(exc, httpx.TransportError):
        # Read timeouts and connections dropped mid-answer alike: the request
        # reached Google and may have been billed.
        return LLMError(ErrorKind.TIMEOUT, _describe(exc), provider=PROVIDER)
    return None


def _classify_api_error(exc: genai_errors.APIError) -> LLMError:
    """Classify an HTTP error answer by its status code and details."""
    code = int(exc.code or 0)
    detail = f"{exc.status or ''}: {exc.message or ''}".strip(": ")
    retry_after = None
    if code == 429:
        details = _details(exc)
        violations = [violation for item in details if item.get("@type") == _QUOTA_FAILURE
                      for violation in item.get("violations", [])
                      if isinstance(violation, dict)]
        quota_ids = [str(violation.get("quotaId", "")) for violation in violations]
        retry_after = _retry_delay(details)
        if any(_search_daily_quota(violation) for violation in violations):
            kind, retry_after = ErrorKind.SEARCH_QUOTA, None
        elif any("PerDay" in quota_id for quota_id in quota_ids):
            kind, retry_after = ErrorKind.QUOTA_DAY, None
        elif quota_ids:
            kind = ErrorKind.RATE_MINUTE
        else:
            kind = ErrorKind.RATE_UNKNOWN
    elif code in _BY_CODE:
        kind = _BY_CODE[code]
    elif code >= 500:
        kind = ErrorKind.SERVER
    else:
        kind = ErrorKind.BAD_REQUEST
    return LLMError(kind, detail, code=code, retry_after=retry_after, provider=PROVIDER)


def _search_daily_quota(violation: dict) -> bool:
    """Whether a QuotaFailure violation is the daily quota of Google search."""
    named = f"{violation.get('quotaId', '')} {violation.get('quotaMetric', '')}".lower()
    return ("perday" in named
            and any(word in named for word in _SEARCH_QUOTA_WORDS))


def _details(exc: genai_errors.APIError) -> list[dict]:
    """The ``error.details`` list of the answer, or [] when it has none."""
    body = exc.details if isinstance(exc.details, dict) else {}
    details = body.get("error", body).get("details", [])
    return [item for item in details if isinstance(item, dict)] if isinstance(
        details, list) else []


def _retry_delay(details: list[dict]) -> float | None:
    """Seconds of the ``RetryInfo.retryDelay`` (``"7s"``), if there is one."""
    for item in details:
        if item.get("@type") == _RETRY_INFO:
            match = _SECONDS.match(str(item.get("retryDelay", "")))
            if match:
                return float(match.group(1))
    return None


def _describe(exc: BaseException) -> str:
    """``Type: text`` of a transport error."""
    text = str(exc).strip()
    return f"{type(exc).__name__}: {text}" if text else type(exc).__name__


class GeminiAdapter:
    """Sends one prompt on one entry; one SDK client per entry, with a timeout.

    Args:
        timeout: Seconds a request may take before it counts as ``TIMEOUT``.
    """

    provider = PROVIDER

    def __init__(self, timeout: float) -> None:
        """Remember the timeout; clients are built on first use."""
        self._timeout_ms = int(float(timeout) * 1000)
        self._clients: dict[str, genai.Client] = {}
        self._lock = threading.Lock()

    def client(self, entry: Any) -> genai.Client:
        """The SDK client of *entry*, built once with the timeout.

        Args:
            entry: A list entry (``id``, ``api_key``).
        """
        with self._lock:
            client = self._clients.get(entry.id)
            if client is None:
                client = genai.Client(
                    api_key=entry.api_key,
                    http_options=types.HttpOptions(timeout=self._timeout_ms))
                self._clients[entry.id] = client
            return client

    def generate(self, entry: Any, prompt: str, *, schema: Any = None,
                 as_json: bool = False, web_search: bool = False, model: str | None = None,
                 timeout: float | None = None, thinking_budget: int = 0) -> tuple[str, dict]:
        """Send *prompt* to the entry's model.

        Args:
            entry: The list entry to use.
            prompt: The full prompt.
            schema: The answer's JSON schema (a dict or a pydantic model);
                the model can only answer in it. Implies *as_json*.
            as_json: Ask for a JSON answer, without fences or prose.
            web_search: Let the model search Google before it answers
                (grounding). A schema would make it answer from memory, so the
                two are refused together.
            model: A model of the task's own setting instead of the entry's.
            timeout: Seconds for this request instead of the client's.
            thinking_budget: Cap on reasoning tokens; 0 keeps the model's default.

        Returns:
            The answer text and its token usage.

        Raises:
            LLMError: ``REFUSED``, ``TRUNCATED`` or ``EMPTY``; the SDK's own
                errors propagate for :func:`classify_gemini`.
            ValueError: *schema* together with *web_search*.
        """
        config = _config(schema, as_json, web_search, timeout, thinking_budget)
        response = self.client(entry).models.generate_content(
            model=model or entry.model, contents=prompt, config=config)
        return read_response(response), usage_from(response)


def _config(schema: Any, as_json: bool, web_search: bool, timeout: float | None,
            thinking_budget: int) -> types.GenerateContentConfig | None:
    """The request config; None when the call needs none.

    Measured on the live API (see ``discovery/llm_client.py``): with the search
    tool, ``response_mime_type`` alone keeps the search and gives clean JSON,
    while a ``response_schema`` silently skips the search.
    """
    if schema is not None and web_search:
        raise ValueError("a response schema switches the Google search off")
    options: dict[str, Any] = {}
    if schema is not None or as_json:
        options.update(response_mime_type="application/json", response_schema=schema)
    if web_search:
        options["tools"] = [types.Tool(google_search=types.GoogleSearch())]
    if timeout:
        options["http_options"] = types.HttpOptions(timeout=int(float(timeout) * 1000))
    if thinking_budget > 0:
        options["thinking_config"] = types.ThinkingConfig(thinking_budget=thinking_budget)
    return types.GenerateContentConfig(**options) if options else None


def read_response(response: types.GenerateContentResponse) -> str:
    """The text of an answer, after its block and finish reasons.

    Args:
        response: What ``generate_content`` returned.

    Returns:
        The answer text.

    Raises:
        LLMError: ``REFUSED`` for a blocked prompt or a safety stop,
            ``TRUNCATED`` at the output limit, ``EMPTY`` without text.
    """
    feedback = response.prompt_feedback
    if feedback is not None and feedback.block_reason:
        raise LLMError(ErrorKind.REFUSED, f"prompt blocked: {_name(feedback.block_reason)}",
                       provider=PROVIDER)
    reason = _name(response.candidates[0].finish_reason) if response.candidates else ""
    if reason in _REFUSED:
        raise LLMError(ErrorKind.REFUSED, f"finish reason {reason}", provider=PROVIDER)
    if reason == "MAX_TOKENS":
        raise LLMError(ErrorKind.TRUNCATED, "finish reason MAX_TOKENS", provider=PROVIDER)
    text = response.text
    if not text or not text.strip():
        raise LLMError(ErrorKind.EMPTY, f"no text (finish reason {reason or 'none'})",
                       provider=PROVIDER)
    return text


def usage_from(response: types.GenerateContentResponse) -> dict:
    """Token counts of an answer: ``input``, ``output``, ``thinking`` (0 when absent).

    ``searches`` counts the Google searches the model reported (grounding;
    0 without the search tool, and some models search without reporting it).
    """
    usage = response.usage_metadata
    return {
        "input": (usage.prompt_token_count or 0) if usage else 0,
        "output": (usage.candidates_token_count or 0) if usage else 0,
        "thinking": (usage.thoughts_token_count or 0) if usage else 0,
        "searches": _searches(response),
    }


def _searches(response: types.GenerateContentResponse) -> int:
    """Google searches reported in the first candidate's grounding metadata."""
    candidates = response.candidates or []
    metadata = candidates[0].grounding_metadata if candidates else None
    return len((metadata.web_search_queries or []) if metadata else [])


def _name(value: object) -> str:
    """The name of an SDK enum value, or the string itself."""
    return str(getattr(value, "name", value) or "")


# --------------------------------------------------------------------------- #
# Batch API helpers
# --------------------------------------------------------------------------- #

#: Jobs a lookup reads at most before it gives up (newest first).
MAX_LISTED_JOBS = 500


def refused_by_server(exc: BaseException) -> bool:
    """Whether the server answered a create call with a 4xx, so it created nothing.

    A 5xx or a transport failure says nothing about what happened on the
    server side: the job may exist.

    Args:
        exc: What the call raised.
    """
    return isinstance(exc, genai_errors.APIError) and 400 <= int(exc.code or 0) < 500


def find_batch_job(client: Any, display_name: str,
                   max_listed: int = MAX_LISTED_JOBS) -> tuple[Any, bool]:
    """Look for the batch job carrying *display_name*.

    Args:
        client: The ``genai.Client`` of the entry that created the job (jobs
            belong to the key's project).
        display_name: The job's unique display name.
        max_listed: Jobs read at most.

    Returns:
        ``(job or None, complete)``. ``complete`` is False when the listing
        stopped at *max_listed*, so not finding the job proves nothing.

    Raises:
        Exception: The listing failed; the caller must not conclude that the
            job does not exist.
    """
    for seen, job in enumerate(client.batches.list(config={"page_size": 100}), 1):
        if getattr(job, "display_name", None) == display_name:
            return job, True
        if seen >= max_listed:
            return None, False
    return None, True


#: Seconds a Batch API request may take: uploads and result files run to megabytes.
BATCH_TIMEOUT = 300.0


def batch_client(api_key: str, timeout: float = BATCH_TIMEOUT) -> genai.Client:
    """A ``genai.Client`` for the Batch API (files, jobs) of one key, with a timeout.

    Args:
        api_key: The key of the Gemini entry; batch jobs and files belong to
            its project.
        timeout: Seconds per request.
    """
    return genai.Client(api_key=api_key,
                        http_options=types.HttpOptions(timeout=int(timeout * 1000)))

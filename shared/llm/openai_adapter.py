"""OpenAI for the LLM client: the SDK call, its answer checks and its error classification.

One ``openai.OpenAI`` client per entry, each with the configured timeout and
``max_retries=0``, so the retry engine owns every retry. The request is a
Chat Completion without sampling settings and without ``reasoning_effort``:
the model keeps its own reasoning default (the letter text keeps thinking).

Verified in the installed SDK (openai 3.66.0):

* ``openai/_client.py`` ``_make_status_error`` builds the error class from the
  status (400, 401, 403, 404, 409, 422, 429, >=500) and passes the body's
  ``error`` object on; ``openai/_exceptions.py`` ``APIError.__init__`` reads
  its ``code`` into ``exc.code``. ``insufficient_quota`` (credit or monthly
  budget used up) and ``rate_limit_exceeded`` are values of that field sent by
  the API; the SDK itself defines neither.
* ``openai/_exceptions.py``: ``APITimeoutError`` is a subclass of
  ``APIConnectionError``, so it is checked first.
* ``openai/_base_client.py`` ``_parse_retry_after_header`` reads
  ``retry-after-ms``, then ``retry-after``; the ``x-ratelimit-reset-*``
  headers (durations such as ``6m0s``) are not read by the SDK: here they are.
* ``openai/types/shared/reasoning_effort.py``: ``reasoning_effort`` takes
  ``none``/``minimal``/``low``/``medium``/``high``/``xhigh``/``max``; it is
  not sent.
"""

from __future__ import annotations

import re
import threading
from typing import Any

import httpx2
import openai

from shared.llm.errors import ErrorKind, LLMError
from shared.llm.schema import for_provider, strip_fences

PROVIDER = "openai"

_DURATION = re.compile(r"^(?:(\d+(?:\.\d+)?)h)?(?:(\d+(?:\.\d+)?)m(?!s))?"
                       r"(?:(\d+(?:\.\d+)?)s)?(?:(\d+(?:\.\d+)?)ms)?$")
_RESET_HEADERS = ("x-ratelimit-reset-requests", "x-ratelimit-reset-tokens")


def parse_duration(text: str) -> float | None:
    """Seconds of an OpenAI reset duration (``6m0s``, ``1s``, ``20ms``), None if unreadable."""
    match = _DURATION.match((text or "").strip())
    if not text or not match or not any(match.groups()):
        return None
    hours, minutes, seconds, millis = (float(group or 0) for group in match.groups())
    return hours * 3600 + minutes * 60 + seconds + millis / 1000


def _retry_after(headers: httpx2.Headers) -> float | None:
    """The server's wait: ``retry-after-ms``, ``retry-after``, else the latest reset."""
    for name, divisor in (("retry-after-ms", 1000.0), ("retry-after", 1.0)):
        try:
            return float(headers[name]) / divisor
        except (KeyError, ValueError):
            continue
    resets = [parse_duration(headers.get(name, "")) for name in _RESET_HEADERS]
    resets = [seconds for seconds in resets if seconds is not None]
    return max(resets) if resets else None


def classify_openai(exc: BaseException) -> LLMError | None:
    """Return what an OpenAI failure means.

    Args:
        exc: What the SDK call raised.

    Returns:
        The classified error, or None when *exc* is no OpenAI failure (a bug
        of ours, which must not be retried or hidden).
    """
    if isinstance(exc, openai.APITimeoutError):
        return LLMError(ErrorKind.TIMEOUT, type(exc).__name__, provider=PROVIDER)
    if isinstance(exc, openai.APIConnectionError):
        return LLMError(ErrorKind.NOT_SENT, type(exc).__name__, provider=PROVIDER)
    if not isinstance(exc, openai.APIStatusError):
        return None
    code, status, retry_after = exc.code, exc.status_code, None
    if isinstance(exc, openai.RateLimitError):
        retry_after = _retry_after(exc.response.headers)
        if code == "insufficient_quota":
            kind, retry_after = ErrorKind.SPEND_CAP, None
        else:
            kind = (ErrorKind.RATE_MINUTE if code == "rate_limit_exceeded"
                    else ErrorKind.RATE_UNKNOWN)
    elif isinstance(exc, (openai.AuthenticationError, openai.PermissionDeniedError)):
        kind = ErrorKind.AUTH
    elif isinstance(exc, openai.NotFoundError):
        kind = ErrorKind.MODEL
    elif isinstance(exc, openai.InternalServerError) or status >= 500:
        kind = ErrorKind.SERVER
    else:
        kind = ErrorKind.BAD_REQUEST
    detail = f"{code or exc.type or ''}: {exc.message}".strip(": ")
    return LLMError(kind, detail, code=status, retry_after=retry_after, provider=PROVIDER)


class OpenAIAdapter:
    """Sends one prompt on one OpenAI entry; one SDK client per entry.

    Args:
        timeout: Seconds a request may take before it counts as ``TIMEOUT``.
        transport: An ``httpx2`` transport for every client (tests); None is
            the SDK's own.
    """

    provider = PROVIDER

    def __init__(self, timeout: float, transport: httpx2.BaseTransport | None = None) -> None:
        """Remember the timeout; clients are built on first use."""
        self._timeout = float(timeout)
        self._transport = transport
        self._clients: dict[str, openai.OpenAI] = {}
        self._lock = threading.Lock()

    def client(self, entry: Any) -> openai.OpenAI:
        """The SDK client of *entry*, built once, with the timeout and no retries."""
        with self._lock:
            client = self._clients.get(entry.id)
            if client is None:
                http = (openai.DefaultHttpxClient(transport=self._transport)
                        if self._transport is not None else None)
                client = openai.OpenAI(api_key=entry.api_key, timeout=self._timeout,
                                       max_retries=0, http_client=http)
                self._clients[entry.id] = client
            return client

    def generate(self, entry: Any, prompt: str, *, schema: Any = None,
                 as_json: bool = False) -> tuple[str, dict]:
        """Send *prompt* to the entry's model.

        Args:
            entry: The list entry to use.
            prompt: The full prompt.
            schema: The answer's schema (see :mod:`shared.llm.schema`), sent
                as a strict ``json_schema``. Implies *as_json*.
            as_json: Ask for a JSON answer. Without a schema the JSON mode is
                used only when the prompt names JSON, as OpenAI requires.

        Returns:
            The answer text and its token usage.

        Raises:
            LLMError: ``REFUSED``, ``TRUNCATED`` or ``EMPTY``; the SDK's own
                errors propagate for :func:`classify_openai`.
        """
        request: dict[str, Any] = {"model": entry.model,
                                   "messages": [{"role": "user", "content": prompt}]}
        if schema is not None:
            request["response_format"] = {"type": "json_schema", "json_schema": {
                "name": "answer", "strict": True, "schema": for_provider(schema, PROVIDER)}}
        elif as_json and "json" in prompt.lower():
            request["response_format"] = {"type": "json_object"}
        response = self.client(entry).chat.completions.create(**request)
        text = read_response(response)
        return (strip_fences(text) if schema is not None or as_json else text), usage_from(
            response)


def read_response(response: Any) -> str:
    """The text of an answer, after its refusal and finish reason.

    Raises:
        LLMError: ``REFUSED`` (refusal or content filter), ``TRUNCATED`` at the
            output limit, ``EMPTY`` without text.
    """
    if not response.choices:
        raise LLMError(ErrorKind.EMPTY, "no choices", provider=PROVIDER)
    choice = response.choices[0]
    if choice.message.refusal:
        raise LLMError(ErrorKind.REFUSED, f"refusal: {choice.message.refusal}",
                       provider=PROVIDER)
    if choice.finish_reason == "content_filter":
        raise LLMError(ErrorKind.REFUSED, "finish reason content_filter", provider=PROVIDER)
    if choice.finish_reason == "length":
        raise LLMError(ErrorKind.TRUNCATED, "finish reason length", provider=PROVIDER)
    text = choice.message.content
    if not text or not text.strip():
        raise LLMError(ErrorKind.EMPTY, f"no text (finish reason {choice.finish_reason})",
                       provider=PROVIDER)
    return text


def usage_from(response: Any) -> dict:
    """Token counts of an answer: ``input``, ``output``, ``thinking`` (reasoning)."""
    usage = response.usage
    details = getattr(usage, "completion_tokens_details", None) if usage else None
    return {
        "input": (usage.prompt_tokens or 0) if usage else 0,
        "output": (usage.completion_tokens or 0) if usage else 0,
        "thinking": (getattr(details, "reasoning_tokens", 0) or 0) if details else 0,
        "searches": 0,
    }

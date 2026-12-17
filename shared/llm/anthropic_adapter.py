"""Anthropic Claude for the LLM client: the SDK call, its answer checks and its error classification.

One ``anthropic.Anthropic`` client per entry, each with the configured timeout
and ``max_retries=0``, so the retry engine owns every retry. The request sends
no ``thinking``, no sampling settings and no prefill: Claude Haiku 5.5 thinks
by default at effort "medium" and answers those with a 400; the letter text
keeps that thinking. A JSON answer of a schema goes through
``output_config={"format": ...}``.

Errors are read from the SDK's typed classes, the body's ``error.type`` and
``error.details.error_code``, never from the message. ``OverloadedError``
(529) and ``GatewayTimeoutError`` (504) are subclasses of
``InternalServerError`` and are checked first; the spend cap
(``EnforcedSpendLimitReachedError``, a 429) before the rate limit.
"""

from __future__ import annotations

import threading
import time
from datetime import datetime
from typing import Any

import anthropic
import httpx2

from shared.llm.errors import ErrorKind, LLMError
from shared.llm.schema import for_provider, strip_fences

PROVIDER = "claude"
#: Output cap of one answer (thinking included); the SDK requires one.
MAX_TOKENS = 16000
_RESET_HEADERS = ("anthropic-ratelimit-requests-reset", "anthropic-ratelimit-tokens-reset",
                  "anthropic-ratelimit-input-tokens-reset",
                  "anthropic-ratelimit-output-tokens-reset")


def _retry_after(headers: httpx2.Headers) -> float | None:
    """The server's wait: ``retry-after``, else the latest ``anthropic-ratelimit-*-reset``."""
    try:
        return float(headers["retry-after"])
    except (KeyError, ValueError):
        pass
    now, waits = time.time(), []
    for name in _RESET_HEADERS:
        try:
            reset = datetime.fromisoformat(headers[name].replace("Z", "+00:00"))
        except (KeyError, ValueError):
            continue
        waits.append(reset.timestamp() - now)
    future = [wait for wait in waits if wait > 0]
    return max(future) if future else None


def _status_kind(exc: anthropic.APIStatusError) -> tuple[ErrorKind, bool]:
    """The kind of an error answer, and whether the server named a wait for it."""
    if (isinstance(exc, anthropic.EnforcedSpendLimitReachedError)
            or exc.error_code == "enforced_spend_limit_reached"
            or isinstance(exc, anthropic.PaymentRequiredError) or exc.type == "billing_error"):
        return ErrorKind.SPEND_CAP, False
    if isinstance(exc, anthropic.RateLimitError):
        return ErrorKind.RATE_MINUTE, True
    if isinstance(exc, (anthropic.OverloadedError, anthropic.GatewayTimeoutError,
                        anthropic.InternalServerError)) or exc.status_code >= 500:
        return ErrorKind.SERVER, False
    if isinstance(exc, (anthropic.AuthenticationError, anthropic.PermissionDeniedError)):
        return ErrorKind.AUTH, False
    if isinstance(exc, anthropic.NotFoundError):
        return ErrorKind.MODEL, False
    return ErrorKind.BAD_REQUEST, False


def classify_anthropic(exc: BaseException) -> LLMError | None:
    """Return what a Claude failure means.

    Args:
        exc: What the SDK call raised.

    Returns:
        The classified error, or None when *exc* is no Anthropic failure (a
        bug of ours, which must not be retried or hidden).
    """
    if isinstance(exc, anthropic.APITimeoutError):
        return LLMError(ErrorKind.TIMEOUT, type(exc).__name__, provider=PROVIDER)
    if isinstance(exc, anthropic.APIConnectionError):
        return LLMError(ErrorKind.NOT_SENT, type(exc).__name__, provider=PROVIDER)
    if not isinstance(exc, anthropic.APIStatusError):
        return None
    kind, timed = _status_kind(exc)
    retry_after = _retry_after(exc.response.headers) if timed else None
    detail = f"{exc.type or ''}{f' / {exc.error_code}' if exc.error_code else ''}: " \
             f"{exc.api_message or ''}".strip(": ")
    return LLMError(kind, detail, code=exc.status_code, retry_after=retry_after,
                    provider=PROVIDER)


class AnthropicAdapter:
    """Sends one prompt on one Claude entry; one SDK client per entry.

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
        self._clients: dict[str, anthropic.Anthropic] = {}
        self._lock = threading.Lock()

    def client(self, entry: Any) -> anthropic.Anthropic:
        """The SDK client of *entry*, built once, with the timeout and no retries."""
        with self._lock:
            client = self._clients.get(entry.id)
            if client is None:
                http = (anthropic.DefaultHttpxClient(transport=self._transport)
                        if self._transport is not None else None)
                client = anthropic.Anthropic(api_key=entry.api_key, timeout=self._timeout,
                                             max_retries=0, http_client=http)
                self._clients[entry.id] = client
            return client

    def generate(self, entry: Any, prompt: str, *, schema: Any = None,
                 as_json: bool = False) -> tuple[str, dict]:
        """Send *prompt* to the entry's model.

        Args:
            entry: The list entry to use.
            prompt: The full prompt.
            schema: The answer's schema (see :mod:`shared.llm.schema`), sent as
                ``output_config.format``. Implies *as_json*.
            as_json: Ask for a JSON answer: the prompt asks for it, a code
                fence around the answer is removed.

        Returns:
            The answer text and its token usage.

        Raises:
            LLMError: ``REFUSED``, ``TRUNCATED`` or ``EMPTY``; the SDK's own
                errors propagate for :func:`classify_anthropic`.
        """
        request: dict[str, Any] = {"model": entry.model, "max_tokens": MAX_TOKENS,
                                   "messages": [{"role": "user", "content": prompt}]}
        if schema is not None:
            request["output_config"] = {"format": {
                "type": "json_schema", "schema": for_provider(schema, PROVIDER)}}
        response = self.client(entry).messages.create(**request)
        text = read_response(response)
        return (strip_fences(text) if schema is not None or as_json else text), usage_from(
            response)


def read_response(response: Any) -> str:
    """The text of an answer, after its stop reason.

    Raises:
        LLMError: ``REFUSED`` on a refusal, ``TRUNCATED`` at ``max_tokens``,
            ``EMPTY`` without text.
    """
    if response.stop_reason == "refusal":
        details = getattr(response, "stop_details", None)
        category = getattr(details, "category", None) if details else None
        raise LLMError(ErrorKind.REFUSED, f"stop reason refusal ({category or 'no category'})",
                       provider=PROVIDER)
    if response.stop_reason == "max_tokens":
        raise LLMError(ErrorKind.TRUNCATED, "stop reason max_tokens", provider=PROVIDER)
    text = "".join(block.text for block in response.content if block.type == "text")
    if not text.strip():
        raise LLMError(ErrorKind.EMPTY, f"no text (stop reason {response.stop_reason})",
                       provider=PROVIDER)
    return text


def usage_from(response: Any) -> dict:
    """Token counts of an answer; Claude counts its thinking in ``output``."""
    usage = response.usage
    return {"input": usage.input_tokens or 0, "output": usage.output_tokens or 0,
            "thinking": 0, "searches": 0}

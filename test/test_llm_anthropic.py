"""Claude entries: the SDK call, its answer checks and its error classification.

Every answer and every error comes from the real ``anthropic`` SDK over an
``httpx2.MockTransport``: the SDK picks its own error class from status, body
and error code, as with the live API. Keys are synthetic; nothing is sent.
"""

from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone

import anthropic
import httpx2
import pytest

from shared.llm.anthropic_adapter import AnthropicAdapter, classify_anthropic
from shared.llm.errors import ErrorKind, LLMError
from shared.llm.failover import make_entry

ENTRY = make_entry(1, "claude", "sk-ant-synthetic-0001", "claude-haiku-5-5", "Haiku 1")


def _answer(text: str = "Hallo", *, stop: str = "end_turn", thinking: bool = True) -> dict:
    content = ([{"type": "thinking", "thinking": "", "signature": "c3ludGhldGlj"}]
               if thinking else [])
    content += [{"type": "text", "text": text}] if text is not None else []
    return {"id": "msg_synthetic", "type": "message", "role": "assistant",
            "model": "claude-haiku-5-5", "content": content, "stop_reason": stop,
            "stop_sequence": None,
            "usage": {"input_tokens": 21, "output_tokens": 9}}


class Server:
    """A fake Messages endpoint: answers with *status*, *body*, *headers*; keeps the requests."""

    def __init__(self, status: int = 200, body: dict | None = None,
                 headers: dict | None = None) -> None:
        self.status, self.body, self.headers = status, body or _answer(), headers or {}
        self.requests: list[dict] = []

    def __call__(self, request: httpx2.Request) -> httpx2.Response:
        self.requests.append(json.loads(request.content))
        return httpx2.Response(self.status, json=self.body, headers=self.headers)


def _adapter(server) -> AnthropicAdapter:
    return AnthropicAdapter(30, transport=httpx2.MockTransport(server))


def _raised(status: int, error_type: str, error_code: str | None = None,
            headers: dict | None = None) -> Exception:
    error: dict = {"type": error_type, "message": "synthetic"}
    if error_code:
        error["details"] = {"error_code": error_code}
    server = Server(status, {"type": "error", "error": error}, headers)
    with pytest.raises(anthropic.APIError) as raised:
        _adapter(server).generate(ENTRY, "Prompt")
    return raised.value


# --------------------------------------------------------------------------- #
# Answers
# --------------------------------------------------------------------------- #

def test_a_text_answer_and_its_usage():
    server = Server()
    text, usage = _adapter(server).generate(ENTRY, "Schreibe einen Satz.")
    assert text == "Hallo"
    assert usage == {"input": 21, "output": 9, "thinking": 0, "searches": 0}
    sent = server.requests[0]
    assert sent["model"] == "claude-haiku-5-5"
    assert sent["messages"] == [{"role": "user", "content": "Schreibe einen Satz."}]
    assert sent["max_tokens"] > 0
    # Haiku 5.5 refuses these (400): thinking stays at the model's default.
    assert not {"thinking", "temperature", "top_p", "top_k", "output_config"} & sent.keys()


def test_a_schema_goes_into_output_config():
    server = Server(body=_answer('{"category": "Bau"}'))
    schema = {"type": "OBJECT", "properties": {"category": {"type": "STRING"}}}
    text, _usage = _adapter(server).generate(ENTRY, "Prompt", schema=schema)
    assert text == '{"category": "Bau"}'
    fmt = server.requests[0]["output_config"]["format"]
    assert fmt["type"] == "json_schema"
    assert fmt["schema"]["additionalProperties"] is False


def test_a_json_answer_loses_its_fence():
    server = Server(body=_answer('```json\n{"a": 1}\n```'))
    text, _usage = _adapter(server).generate(ENTRY, "Antworte als JSON.", as_json=True)
    assert text == '{"a": 1}'
    assert "output_config" not in server.requests[0]


@pytest.mark.parametrize(("body", "kind"), [
    (_answer("Ich kann nicht", stop="refusal"), ErrorKind.REFUSED),
    (_answer("Hal", stop="max_tokens"), ErrorKind.TRUNCATED),
    (_answer("", stop="end_turn"), ErrorKind.EMPTY),
    (_answer(None, stop="end_turn"), ErrorKind.EMPTY),
])
def test_refusal_and_cut_off_are_checked_before_the_content(body: dict, kind: ErrorKind):
    with pytest.raises(LLMError) as raised:
        _adapter(Server(body=body)).generate(ENTRY, "Prompt")
    assert raised.value.kind is kind
    assert raised.value.provider == "claude"


def test_the_sdk_client_never_retries_and_has_the_timeout():
    client = AnthropicAdapter(42).client(ENTRY)
    assert client.max_retries == 0
    assert client.timeout == 42


# --------------------------------------------------------------------------- #
# Errors
# --------------------------------------------------------------------------- #

def test_the_monthly_spend_cap_is_not_a_rate_limit():
    exc = _raised(429, "rate_limit_error", "enforced_spend_limit_reached")
    assert isinstance(exc, anthropic.EnforcedSpendLimitReachedError)
    assert classify_anthropic(exc).kind is ErrorKind.SPEND_CAP


def test_a_billing_error_is_the_spend_cap():
    exc = _raised(402, "billing_error")
    assert classify_anthropic(exc).kind is ErrorKind.SPEND_CAP


def test_a_rate_limit_carries_retry_after():
    exc = _raised(429, "rate_limit_error", headers={"retry-after": "12"})
    error = classify_anthropic(exc)
    assert error.kind is ErrorKind.RATE_MINUTE
    assert error.retry_after == 12.0


def test_a_rate_limit_reads_the_rfc3339_reset_without_retry_after(monkeypatch):
    now = datetime(2026, 12, 9, 10, 0, 0, tzinfo=timezone.utc)
    monkeypatch.setattr("shared.llm.anthropic_adapter.time.time", lambda: now.timestamp())
    reset = (now + timedelta(seconds=30)).isoformat().replace("+00:00", "Z")
    exc = _raised(429, "rate_limit_error",
                  headers={"anthropic-ratelimit-tokens-reset": reset,
                           "anthropic-ratelimit-requests-reset": now.isoformat()})
    assert classify_anthropic(exc).retry_after == 30.0


@pytest.mark.parametrize(("status", "error_type", "kind"), [
    (529, "overloaded_error", ErrorKind.SERVER),
    (504, "timeout_error", ErrorKind.SERVER),
    (500, "api_error", ErrorKind.SERVER),
    (400, "invalid_request_error", ErrorKind.BAD_REQUEST),
    (401, "authentication_error", ErrorKind.AUTH),
    (403, "permission_error", ErrorKind.AUTH),
    (404, "not_found_error", ErrorKind.MODEL),
    (413, "request_too_large", ErrorKind.BAD_REQUEST),
])
def test_the_status_class_decides_the_rest(status: int, error_type: str, kind: ErrorKind):
    exc = _raised(status, error_type)
    error = classify_anthropic(exc)
    assert error.kind is kind
    assert error.code == status


def test_overloaded_and_gateway_timeout_are_caught_before_the_5xx_class():
    """Both are subclasses of InternalServerError; their own branch names them."""
    for status, error_type, cls in ((529, "overloaded_error", anthropic.OverloadedError),
                                    (504, "timeout_error", anthropic.GatewayTimeoutError)):
        exc = _raised(status, error_type)
        assert isinstance(exc, cls) and isinstance(exc, anthropic.InternalServerError)
        assert classify_anthropic(exc).detail.startswith(error_type)


def test_the_message_text_is_never_read():
    exc = _raised(400, "invalid_request_error")
    exc.message = "429 rate_limit_error enforced_spend_limit_reached"
    assert classify_anthropic(exc).kind is ErrorKind.BAD_REQUEST


def test_a_timeout_is_not_a_connection_error():
    def hang(_request):
        raise httpx2.ReadTimeout("synthetic")

    def refuse(_request):
        raise httpx2.ConnectError("synthetic")

    for handler, kind in ((hang, ErrorKind.TIMEOUT), (refuse, ErrorKind.NOT_SENT)):
        adapter = AnthropicAdapter(30, transport=httpx2.MockTransport(handler))
        with pytest.raises(anthropic.APIConnectionError) as raised:
            adapter.generate(ENTRY, "Prompt")
        assert classify_anthropic(raised.value).kind is kind


def test_anything_else_is_not_an_llm_error():
    assert classify_anthropic(ValueError("bug")) is None

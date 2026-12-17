"""OpenAI entries: the SDK call, its answer checks and its error classification.

Every answer and every error comes from the real ``openai`` SDK over an
``httpx2.MockTransport``: the SDK builds its own error objects from status,
headers and body, as it does with the live API. Keys are synthetic; nothing
leaves the process.
"""

from __future__ import annotations

import json

import httpx2
import openai
import pytest

from shared.llm.errors import ErrorKind, LLMError
from shared.llm.failover import make_entry
from shared.llm.openai_adapter import OpenAIAdapter, classify_openai, parse_duration

ENTRY = make_entry(1, "openai", "sk-synthetic-0001", "gpt-6-luna", "Luna 1")


def _answer(content: str | None = "Hallo", *, refusal: str | None = None,
            finish: str = "stop", reasoning: int = 7) -> dict:
    return {
        "id": "chatcmpl-synthetic", "object": "chat.completion", "created": 1,
        "model": "gpt-6-luna",
        "choices": [{"index": 0, "finish_reason": finish, "message": {
            "role": "assistant", "content": content, "refusal": refusal}}],
        "usage": {"prompt_tokens": 11, "completion_tokens": 5, "total_tokens": 16,
                  "completion_tokens_details": {"reasoning_tokens": reasoning}},
    }


class Server:
    """A fake OpenAI endpoint: answers with *status*, *body*, *headers*; keeps the requests."""

    def __init__(self, status: int = 200, body: dict | None = None,
                 headers: dict | None = None) -> None:
        self.status, self.body, self.headers = status, body or _answer(), headers or {}
        self.requests: list[dict] = []

    def __call__(self, request: httpx2.Request) -> httpx2.Response:
        self.requests.append(json.loads(request.content))
        return httpx2.Response(self.status, json=self.body, headers=self.headers)


def _adapter(server: Server) -> OpenAIAdapter:
    return OpenAIAdapter(30, transport=httpx2.MockTransport(server))


def _raised(status: int, error: dict, headers: dict | None = None) -> Exception:
    server = Server(status, {"error": error}, headers)
    with pytest.raises(openai.APIError) as raised:
        _adapter(server).generate(ENTRY, "Prompt")
    return raised.value


# --------------------------------------------------------------------------- #
# Answers
# --------------------------------------------------------------------------- #

def test_a_text_answer_and_its_usage():
    server = Server()
    text, usage = _adapter(server).generate(ENTRY, "Schreibe einen Satz.")
    assert text == "Hallo"
    assert usage == {"input": 11, "output": 5, "thinking": 7, "searches": 0}
    sent = server.requests[0]
    assert sent["model"] == "gpt-6-luna"
    assert sent["messages"] == [{"role": "user", "content": "Schreibe einen Satz."}]
    # The model's own reasoning default stays: no effort, no sampling settings.
    assert not {"reasoning_effort", "temperature", "top_p", "response_format"} & sent.keys()


def test_a_schema_is_sent_as_strict_json_schema():
    server = Server(body=_answer('{"category": "Bau"}'))
    schema = {"type": "OBJECT", "properties": {"category": {"type": "STRING"}}}
    text, _usage = _adapter(server).generate(ENTRY, "JSON bitte", schema=schema)
    assert text == '{"category": "Bau"}'
    sent = server.requests[0]["response_format"]
    assert sent["type"] == "json_schema"
    assert sent["json_schema"]["strict"] is True
    assert sent["json_schema"]["schema"]["additionalProperties"] is False


def test_json_mode_needs_the_word_json_in_the_prompt():
    """OpenAI refuses ``json_object`` mode (400) for a prompt without "JSON" in it."""
    server = Server(body=_answer('```json\n{"a": 1}\n```'))
    text, _usage = _adapter(server).generate(ENTRY, "Antworte als JSON.", as_json=True)
    assert server.requests[0]["response_format"] == {"type": "json_object"}
    assert text == '{"a": 1}'
    _adapter(server).generate(ENTRY, "Antworte als Objekt.", as_json=True)
    assert "response_format" not in server.requests[1]


@pytest.mark.parametrize(("body", "kind"), [
    (_answer(None, refusal="I can't help with that."), ErrorKind.REFUSED),
    (_answer("Hal", finish="length"), ErrorKind.TRUNCATED),
    (_answer("", finish="stop"), ErrorKind.EMPTY),
    (_answer("x", finish="content_filter"), ErrorKind.REFUSED),
    ({**_answer(), "choices": []}, ErrorKind.EMPTY),
])
def test_refusal_and_cut_off_are_checked_before_the_content(body: dict, kind: ErrorKind):
    with pytest.raises(LLMError) as raised:
        _adapter(Server(body=body)).generate(ENTRY, "Prompt")
    assert raised.value.kind is kind
    assert raised.value.provider == "openai"


def test_the_sdk_client_never_retries_and_has_the_timeout():
    client = OpenAIAdapter(42).client(ENTRY)
    assert client.max_retries == 0
    assert client.timeout == 42


# --------------------------------------------------------------------------- #
# Errors
# --------------------------------------------------------------------------- #

def test_insufficient_quota_is_the_spend_cap_not_a_rate_limit():
    error = classify_openai(_raised(429, {"type": "insufficient_quota",
                                          "code": "insufficient_quota", "message": "x"}))
    assert error.kind is ErrorKind.SPEND_CAP
    assert error.provider == "openai"


def test_rate_limit_exceeded_carries_retry_after_ms():
    exc = _raised(429, {"type": "requests", "code": "rate_limit_exceeded", "message": "x"},
                  {"retry-after-ms": "1500", "retry-after": "9"})
    error = classify_openai(exc)
    assert error.kind is ErrorKind.RATE_MINUTE
    assert error.retry_after == 1.5


def test_rate_limit_exceeded_reads_the_reset_headers_without_retry_after():
    exc = _raised(429, {"code": "rate_limit_exceeded", "message": "x"},
                  {"x-ratelimit-reset-requests": "1s", "x-ratelimit-reset-tokens": "6m0s"})
    assert classify_openai(exc).retry_after == 360.0


def test_another_429_is_an_unknown_rate_limit():
    error = classify_openai(_raised(429, {"code": None, "message": "x"}, {"retry-after": "3"}))
    assert error.kind is ErrorKind.RATE_UNKNOWN
    assert error.retry_after == 3.0


@pytest.mark.parametrize(("status", "kind"), [
    (400, ErrorKind.BAD_REQUEST), (401, ErrorKind.AUTH), (403, ErrorKind.AUTH),
    (404, ErrorKind.MODEL), (422, ErrorKind.BAD_REQUEST), (500, ErrorKind.SERVER),
    (503, ErrorKind.SERVER),
])
def test_the_status_class_decides_the_rest(status: int, kind: ErrorKind):
    error = classify_openai(_raised(status, {"code": "whatever", "message": "x"}))
    assert error.kind is kind
    assert error.code == status


def test_the_message_text_is_never_read():
    exc = _raised(400, {"code": None, "message": "429 insufficient_quota rate limit"})
    assert classify_openai(exc).kind is ErrorKind.BAD_REQUEST


def test_a_timeout_is_not_a_connection_error():
    def hang(_request):
        raise httpx2.ReadTimeout("synthetic")

    def refuse(_request):
        raise httpx2.ConnectError("synthetic")

    for handler, kind in ((hang, ErrorKind.TIMEOUT), (refuse, ErrorKind.NOT_SENT)):
        adapter = OpenAIAdapter(30, transport=httpx2.MockTransport(handler))
        with pytest.raises(openai.APIConnectionError) as raised:
            adapter.generate(ENTRY, "Prompt")
        assert classify_openai(raised.value).kind is kind


def test_anything_else_is_not_an_llm_error():
    assert classify_openai(ValueError("bug")) is None


@pytest.mark.parametrize(("text", "seconds"), [
    ("6m0s", 360.0), ("1s", 1.0), ("20ms", 0.02), ("1h2m3.5s", 3723.5), ("", None),
    ("soon", None),
])
def test_reset_durations(text: str, seconds: float | None):
    assert parse_duration(text) == seconds

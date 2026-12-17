"""What a Gemini failure means: one kind per failure, from fields, never from text.

The kinds decide everything after them (wait, next entry, pause), so the
classification is pinned on the error objects google-genai and httpx raise.
All errors are built here; no request is sent.
"""

from __future__ import annotations

import httpx
import pytest
from google.genai import errors as genai_errors

from shared.llm.errors import ErrorKind, LLMError
from shared.llm.gemini import classify_gemini

_QUOTA = "type.googleapis.com/google.rpc.QuotaFailure"
_RETRY = "type.googleapis.com/google.rpc.RetryInfo"


def _api_error(code: int, status: str, details: list | None = None,
               message: str = "synthetic") -> genai_errors.APIError:
    body = {"error": {"code": code, "status": status, "message": message,
                      "details": details or []}}
    if code >= 500:
        return genai_errors.ServerError(code, body)
    return genai_errors.ClientError(code, body)


def _quota(quota_id: str) -> dict:
    return {"@type": _QUOTA, "violations": [
        {"quotaMetric": "generativelanguage.googleapis.com/generate_content_requests",
         "quotaId": quota_id}]}


def _retry(delay: str) -> dict:
    return {"@type": _RETRY, "retryDelay": delay}


def test_a_minute_limit_carries_the_servers_wait():
    error = classify_gemini(_api_error(429, "RESOURCE_EXHAUSTED", [
        _quota("GenerateRequestsPerMinutePerProjectPerModel"), _retry("7s")]))
    assert error.kind is ErrorKind.RATE_MINUTE
    assert error.retry_after == 7.0
    assert error.code == 429


def test_a_fractional_retry_delay_is_read():
    error = classify_gemini(_api_error(429, "RESOURCE_EXHAUSTED", [
        _quota("GenerateRequestsPerMinutePerProjectPerModel"), _retry("1.5s")]))
    assert error.retry_after == 1.5


def test_a_day_limit_wins_over_the_retry_delay_next_to_it():
    """Google sends a RetryInfo with a per-day 429 too; waiting it out is useless."""
    error = classify_gemini(_api_error(429, "RESOURCE_EXHAUSTED", [
        _retry("40s"), _quota("GenerateRequestsPerDayPerProjectPerModel-FreeTier")]))
    assert error.kind is ErrorKind.QUOTA_DAY


def test_a_429_without_a_quota_failure_is_an_unknown_rate_limit():
    error = classify_gemini(_api_error(429, "RESOURCE_EXHAUSTED"))
    assert error.kind is ErrorKind.RATE_UNKNOWN
    assert error.retry_after is None


@pytest.mark.parametrize(("code", "status", "kind"), [
    (500, "INTERNAL", ErrorKind.SERVER),
    (503, "UNAVAILABLE", ErrorKind.SERVER),
    (502, "BAD_GATEWAY", ErrorKind.SERVER),
    (504, "DEADLINE_EXCEEDED", ErrorKind.TIMEOUT),
    (401, "UNAUTHENTICATED", ErrorKind.AUTH),
    (403, "PERMISSION_DENIED", ErrorKind.AUTH),
    (404, "NOT_FOUND", ErrorKind.MODEL),
    (400, "INVALID_ARGUMENT", ErrorKind.BAD_REQUEST),
    (409, "ABORTED", ErrorKind.BAD_REQUEST),
])
def test_the_status_code_decides_the_rest(code: int, status: str, kind: ErrorKind):
    error = classify_gemini(_api_error(code, status))
    assert error.kind is kind
    assert error.code == code


def test_the_message_text_is_never_read():
    """A 400 whose text names 429 and quota stays a bad request."""
    error = classify_gemini(_api_error(
        400, "INVALID_ARGUMENT", message="429 RESOURCE_EXHAUSTED PerDay quota"))
    assert error.kind is ErrorKind.BAD_REQUEST


@pytest.mark.parametrize(("exc", "kind"), [
    (httpx.ConnectError("refused"), ErrorKind.NOT_SENT),
    (httpx.ConnectTimeout("connect"), ErrorKind.NOT_SENT),
    (httpx.ReadTimeout("read"), ErrorKind.TIMEOUT),
    (httpx.WriteTimeout("write"), ErrorKind.TIMEOUT),
    (httpx.RemoteProtocolError("closed mid-answer"), ErrorKind.TIMEOUT),
])
def test_transport_errors(exc: Exception, kind: ErrorKind):
    assert classify_gemini(exc).kind is kind


def test_anything_else_is_not_an_llm_error():
    assert classify_gemini(ValueError("a bug of ours")) is None


def test_the_db_message_names_the_kind_the_code_and_the_detail():
    error = classify_gemini(_api_error(404, "NOT_FOUND", message="models/x is not found"))
    assert error.db_message.startswith("MODEL (404): ")
    assert "models/x is not found" in error.db_message


def test_the_detail_is_capped():
    error = classify_gemini(_api_error(400, "INVALID_ARGUMENT", message="x" * 1000))
    assert len(error.detail) <= 300


def test_an_llm_error_without_a_code():
    error = LLMError(ErrorKind.EMPTY, "no text")
    assert error.db_message == "EMPTY: no text"
    assert str(error) == "EMPTY: no text"

#!/usr/bin/env python3
"""Unit tests for AI-failure error classification (no network, no API keys).

Covers the chain that turns a low-level failure (HTTP 403, timeout, DNS …)
into the structured ``STATUS (code): detail`` message persisted to the DB —
the fix for opaque ``Unknown error (0)`` records.

Run:
    python -m pytest test/test_error_classification.py -v
"""

import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from shared.ki_text_failures import (  # noqa: E402
    CATALOG,
    WebsiteFetchError,
    failure_info,
)


# ---------------------------------------------------------------------------
# Catalog lookup + detail propagation
# ---------------------------------------------------------------------------

def test_website_blocked_produces_structured_db_message():
    err = WebsiteFetchError(
        "HTTP 403 (WAF/bot protection) https://vertretung.allianz.de",
        http_code=1001,
        url="https://vertretung.allianz.de",
    )
    info = failure_info(err)
    assert info.code == 1001
    assert info.status == "WEBSITE_FETCH_FAILED"
    assert info.db_message() == (
        "WEBSITE_FETCH_FAILED (1001): "
        "HTTP 403 (WAF/bot protection) https://vertretung.allianz.de"
    )


def test_website_timeout_maps_to_1005():
    err = WebsiteFetchError(
        "timeout after 10s https://firma.de", http_code=1005, url="https://firma.de"
    )
    info = failure_info(err)
    assert info.code == 1005
    assert info.status == "WEBSITE_TIMEOUT"
    assert info.db_message().startswith("WEBSITE_TIMEOUT (1005): timeout after 10s")


def test_website_connection_error_maps_to_1006():
    err = WebsiteFetchError(
        "connection failed (DNS/refused) https://firma.de",
        http_code=1006,
        url="https://firma.de",
    )
    info = failure_info(err)
    assert info.code == 1006
    assert info.status == "WEBSITE_CONNECTION_ERROR"


def test_raw_http_status_in_fetch_error_is_a_website_failure():
    # Defensive: a website's 403 is not a rejected AI key.
    err = WebsiteFetchError("HTTP 403 https://firma.de", http_code=403)
    assert failure_info(err).code == 1001


def test_an_answer_check_is_classified_by_its_status_name():
    info = failure_info(Exception("AI_JSON_PARSE_ERROR: Firma A: Expecting value"))
    assert (info.code, info.status) == (1004, "AI_JSON_PARSE_ERROR")


def test_unknown_error_keeps_exception_text():
    # The original bug: everything unknown collapsed to "Unknown error (0)".
    err = RuntimeError("weird one-off failure")
    info = failure_info(err)
    assert info.code == 0
    assert info.status == "UNCLASSIFIED"
    assert "RuntimeError" in info.db_message()
    assert "weird one-off failure" in info.db_message()
    assert "Unknown error (0)" not in info.user_message


def test_detail_is_capped_at_300_chars():
    err = WebsiteFetchError("x" * 1000, http_code=1001)
    assert len(failure_info(err).detail) == 300


def test_catalog_entries_are_not_mutated_by_detail():
    failure_info(WebsiteFetchError("HTTP 403 https://a.de", http_code=1001))
    assert CATALOG[1001].detail == ""


def test_db_message_without_detail_is_bare_status():
    assert CATALOG[1003].db_message() == "AI_EMPTY_RESPONSE (1003)"


# ---------------------------------------------------------------------------
# FetchFailure kind → catalog code mapping (GeminiService)
# ---------------------------------------------------------------------------

def test_fetch_kind_mapping_covers_all_failure_kinds():
    from workers.gemini_service import GeminiService

    mapping = GeminiService._FETCH_KIND_TO_CODE
    assert mapping["blocked"] == 1001
    assert mapping["http"] == 1001
    assert mapping["empty_body"] == 1002
    assert mapping["timeout"] == 1005
    assert mapping["connection"] == 1006
    assert mapping["ssl"] == 1006
    # Every kind emitted by shared.http_fetcher must be mapped
    for kind in ("http", "blocked", "timeout", "connection", "ssl", "empty_body", "error"):
        assert kind in mapping

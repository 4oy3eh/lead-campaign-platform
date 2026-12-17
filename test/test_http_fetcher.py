#!/usr/bin/env python3
"""Unit tests for shared.http_fetcher scheme fallback (no real network).

Run:
    python -m pytest test/test_http_fetcher.py -v
"""

import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import requests  # noqa: E402

import shared.http_fetcher as hf  # noqa: E402


class _FakeResponse:
    def __init__(self, url: str, status_code: int = 200, text: str = "<html>ok</html>"):
        self.url = url
        self.status_code = status_code
        self.text = text
        self.headers = {"Content-Type": "text/html; charset=utf-8"}
        self.encoding = "utf-8"

    def iter_content(self, chunk_size: int = 65536):
        data = self.text.encode("utf-8")
        for i in range(0, len(data), chunk_size):
            yield data[i:i + chunk_size]

    def close(self):
        pass

    def raise_for_status(self):
        if self.status_code >= 400:
            err = requests.exceptions.HTTPError(f"{self.status_code}")
            err.response = self
            raise err


class _FakeSession:
    """Session stub: behaviour per URL prefix, records all requested URLs."""

    def __init__(self, behaviour: dict):
        # behaviour: scheme-prefix → "ok" | "conn_error" | int(status)
        self._behaviour = behaviour
        self.requested: list[str] = []

    def get(self, url, **_kwargs):
        self.requested.append(url)
        for prefix, action in self._behaviour.items():
            if url.startswith(prefix):
                if action == "ok":
                    return _FakeResponse(url)
                if action == "conn_error":
                    raise requests.exceptions.ConnectionError("refused")
                return _FakeResponse(url, status_code=int(action))
        raise AssertionError(f"unexpected URL {url}")


def _patch_session(monkeypatch, behaviour) -> _FakeSession:
    session = _FakeSession(behaviour)
    monkeypatch.setattr(hf, "_get_session", lambda: session)
    return session


def test_schemeless_https_works_no_fallback(monkeypatch):
    session = _patch_session(monkeypatch, {"https://": "ok"})
    result = hf.fetch_with_redirect_info("firma.de")
    assert result is not None
    assert result.final_url == "https://firma.de"
    assert session.requested == ["https://firma.de"]


def test_schemeless_falls_back_to_http(monkeypatch):
    session = _patch_session(
        monkeypatch, {"https://": "conn_error", "http://": "ok"}
    )
    result = hf.fetch_with_redirect_info("firma.de")
    assert result is not None
    assert result.final_url == "http://firma.de"
    assert session.requested == ["https://firma.de", "http://firma.de"]


def test_schemeless_both_fail_returns_none(monkeypatch):
    session = _patch_session(
        monkeypatch, {"https://": "conn_error", "http://": "conn_error"}
    )
    assert hf.fetch_with_redirect_info("firma.de") is None
    assert session.requested == ["https://firma.de", "http://firma.de"]


def test_explicit_https_no_fallback(monkeypatch):
    session = _patch_session(monkeypatch, {"https://": "conn_error", "http://": "ok"})
    assert hf.fetch_with_redirect_info("https://firma.de") is None
    assert session.requested == ["https://firma.de"]


def test_huge_response_is_truncated_not_oom(monkeypatch):
    class _HugeResponse(_FakeResponse):
        def iter_content(self, chunk_size=65536):
            # Simulates an endless/streaming endpoint (production MemoryError
            # case) — must stop at the cap, not buffer everything.
            chunk = b"x" * chunk_size
            while True:
                yield chunk

    session = _FakeSession({})
    session.get = lambda url, **kw: _HugeResponse(url)
    monkeypatch.setattr(hf, "_get_session", lambda: session)

    result = hf.fetch_with_redirect_info("firma.de")
    assert result is not None
    assert len(result.html) <= hf._MAX_HTML_BYTES


def test_non_html_content_type_skipped(monkeypatch):
    class _PdfResponse(_FakeResponse):
        def __init__(self, url):
            super().__init__(url)
            self.headers = {"Content-Type": "application/pdf"}

    session = _FakeSession({})
    session.get = lambda url, **kw: _PdfResponse(url)
    monkeypatch.setattr(hf, "_get_session", lambda: session)
    # https fails (non-text) → http fallback also non-text → None
    assert hf.fetch_with_redirect_info("firma.de") is None


def test_encoding_sniffed_from_meta_charset(monkeypatch):
    class _Latin1Response(_FakeResponse):
        def __init__(self, url):
            super().__init__(url)
            self.encoding = None
            self.headers = {"Content-Type": "text/html"}
            self._body = (
                '<html><head><meta charset="iso-8859-1"></head>'
                "<body>Müller</body></html>"
            ).encode("iso-8859-1")

        def iter_content(self, chunk_size=65536):
            yield self._body

    session = _FakeSession({})
    session.get = lambda url, **kw: _Latin1Response(url)
    monkeypatch.setattr(hf, "_get_session", lambda: session)

    result = hf.fetch_with_redirect_info("firma.de")
    assert result is not None
    assert "Müller" in result.html


# ---------------------------------------------------------------------------
# fetch_with_diagnostics — structured failure reasons
# ---------------------------------------------------------------------------

def _patch_raising_session(monkeypatch, exc: Exception) -> None:
    session = _FakeSession({})

    def _raise(url, **_kw):
        session.requested.append(url)
        raise exc

    session.get = _raise
    monkeypatch.setattr(hf, "_get_session", lambda: session)


def test_diagnostics_success_returns_fetch_result(monkeypatch):
    _patch_session(monkeypatch, {"https://": "ok"})
    result = hf.fetch_with_diagnostics("firma.de")
    assert isinstance(result, hf.FetchResult)


def test_diagnostics_timeout_classified(monkeypatch):
    # ConnectTimeout subclasses BOTH ConnectionError and Timeout — must land
    # in 'timeout', which guards the except-clause ordering.
    _patch_raising_session(
        monkeypatch, requests.exceptions.ConnectTimeout("slow")
    )
    result = hf.fetch_with_diagnostics("https://firma.de", timeout=7)
    assert isinstance(result, hf.FetchFailure)
    assert result.kind == "timeout"
    assert "7s" in result.detail and "firma.de" in result.detail


def test_diagnostics_connection_error_classified(monkeypatch):
    _patch_raising_session(
        monkeypatch, requests.exceptions.ConnectionError("dns fail")
    )
    result = hf.fetch_with_diagnostics("https://firma.de")
    assert isinstance(result, hf.FetchFailure)
    assert result.kind == "connection"


def test_diagnostics_ssl_error_classified(monkeypatch):
    _patch_raising_session(monkeypatch, requests.exceptions.SSLError("bad cert"))
    result = hf.fetch_with_diagnostics("https://firma.de")
    assert isinstance(result, hf.FetchFailure)
    assert result.kind == "ssl"


def test_diagnostics_http_error_carries_status(monkeypatch):
    _patch_session(monkeypatch, {"https://": 404})
    result = hf.fetch_with_diagnostics("https://firma.de")
    assert isinstance(result, hf.FetchFailure)
    assert result.kind == "http"
    assert result.http_status == 404
    assert "HTTP 404" in result.detail


def test_diagnostics_persistent_403_is_blocked(monkeypatch):
    _patch_session(monkeypatch, {"https://": 403})
    monkeypatch.setattr(hf, "_fetch_impersonated", lambda url, timeout: None)
    result = hf.fetch_with_diagnostics("https://firma.de")
    assert isinstance(result, hf.FetchFailure)
    assert result.kind == "blocked"
    assert result.http_status == 403


def test_diagnostics_schemeless_prefers_failure_with_status(monkeypatch):
    # https: connection refused, http: 404 → the 404 is the actionable one
    _patch_session(monkeypatch, {"https://": "conn_error", "http://": 404})
    result = hf.fetch_with_diagnostics("firma.de")
    assert isinstance(result, hf.FetchFailure)
    assert result.http_status == 404


def test_403_retries_with_browser_headers_then_fallback_not_needed(monkeypatch):
    calls = {"n": 0}

    class _Session403Once(_FakeSession):
        def get(self, url, **kwargs):
            self.requested.append(url)
            calls["n"] += 1
            if calls["n"] == 1:
                return _FakeResponse(url, status_code=403)
            return _FakeResponse(url)

    session = _Session403Once({})
    monkeypatch.setattr(hf, "_get_session", lambda: session)
    result = hf.fetch_with_redirect_info("firma.de")
    assert result is not None
    # Same https URL twice (minimal → browser headers), no http:// downgrade
    assert session.requested == ["https://firma.de", "https://firma.de"]


# ---------------------------------------------------------------------------
# Charset handling (regression: mojibake on headers without a charset)
# ---------------------------------------------------------------------------

from shared.http_fetcher import _decode_body  # noqa: E402


def test_header_charset_is_used_when_declared() -> None:
    body = "Grüße".encode("iso-8859-1")

    assert _decode_body(body, "text/html; charset=iso-8859-1") == "Grüße"


def test_meta_charset_wins_when_the_header_declares_none() -> None:
    """The bug this guards: requests reports ISO-8859-1 for a bare text/html.

    Reading that attribute meant the page's own <meta charset="utf-8"> was
    never consulted, and every umlaut on such a site became two characters —
    through to the scraped company name. 3 of 45 live sites were affected.
    """
    body = '<meta charset="utf-8"><p>Grüße aus Köln</p>'.encode("utf-8")

    assert "Grüße aus Köln" in _decode_body(body, "text/html")


def test_quoted_header_charset_is_unwrapped() -> None:
    body = "Grüße".encode("utf-8")

    assert _decode_body(body, 'text/html; charset="utf-8"') == "Grüße"


def test_utf8_is_assumed_when_nothing_declares_a_charset() -> None:
    body = "Grüße".encode("utf-8")

    assert _decode_body(body, "text/html") == "Grüße"


def test_unknown_charset_falls_back_to_utf8_instead_of_raising() -> None:
    body = "Grüße".encode("utf-8")

    assert _decode_body(body, "text/html; charset=x-nonexistent-42") == "Grüße"


def test_undecodable_bytes_are_replaced_not_fatal() -> None:
    """A partially readable page beats no page."""
    body = b"\xff\xfe invalid \xc3\xa4"

    assert "ä" in _decode_body(body, "text/html; charset=utf-8")

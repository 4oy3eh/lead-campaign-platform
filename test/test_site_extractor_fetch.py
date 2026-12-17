#!/usr/bin/env python3
"""Unit tests for the retrieval layer.

Offline. The HTTP path is exercised by faking :mod:`shared.http_fetcher`, and
the browser path by faking Playwright itself — a real Chromium launch belongs
in a live run, not in a unit suite that has to stay fast and deterministic.

What matters here is the failure behaviour: every way a browser can be absent
or die must end in "no render", never in an exception, because this code runs
across a 1.2M-row corpus where one bad page must not stop the crawl.
"""
from __future__ import annotations

import os
import sys

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from enrichment.site_extractor import fetch as fetch_module  # noqa: E402
from enrichment.site_extractor.fetch import (  # noqa: E402
    BrowserSession,
    close_session,
    fetch_page,
    playwright_available,
    render_page,
)
from enrichment.site_extractor.models import ExtractConfig, PageFetch  # noqa: E402
from shared.http_fetcher import FetchFailure, FetchResult  # noqa: E402


@pytest.fixture(autouse=True)
def _isolated_thread_state():
    """Clear the thread-local browser between tests."""
    fetch_module._thread_local.session = None
    yield
    fetch_module._thread_local.session = None


# ---------------------------------------------------------------------------
# fetch_page — a wrapper, and nothing more
# ---------------------------------------------------------------------------

def test_successful_fetch_becomes_a_page(monkeypatch) -> None:
    monkeypatch.setattr(
        fetch_module, "fetch_with_diagnostics",
        lambda url, timeout: FetchResult(html="<p>Hallo</p>", final_url="https://x.de/"),
    )

    page = fetch_page("x.de")

    assert isinstance(page, PageFetch)
    assert page.url == "x.de"
    assert page.final_url == "https://x.de/"
    assert page.html == "<p>Hallo</p>"
    assert page.method == "http"


def test_failure_is_passed_through_with_its_reason(monkeypatch) -> None:
    """Callers need to record *why* a site could not be read."""
    monkeypatch.setattr(
        fetch_module, "fetch_with_diagnostics",
        lambda url, timeout: FetchFailure(kind="blocked", http_status=403, detail="WAF"),
    )

    result = fetch_page("x.de")

    assert isinstance(result, FetchFailure)
    assert result.kind == "blocked"
    assert result.http_status == 403


def test_the_configured_timeout_is_honoured(monkeypatch) -> None:
    seen: dict[str, int] = {}

    def capture(url, timeout):
        seen["timeout"] = timeout
        return FetchResult(html="x", final_url=url)

    monkeypatch.setattr(fetch_module, "fetch_with_diagnostics", capture)
    fetch_page("x.de", ExtractConfig(fetch_timeout=7))

    assert seen["timeout"] == 7


# ---------------------------------------------------------------------------
# render_page — every absence ends in None
# ---------------------------------------------------------------------------

def test_the_flag_gates_the_browser_entirely(monkeypatch) -> None:
    """With the flag off, availability is not even checked."""
    def fail(*_args, **_kwargs):
        raise AssertionError("availability must not be consulted")

    monkeypatch.setattr(fetch_module, "playwright_available", fail)

    assert render_page("https://x.de/", ExtractConfig(use_playwright=False)) is None


def test_a_missing_browser_yields_no_render(monkeypatch) -> None:
    monkeypatch.setattr(fetch_module, "playwright_available", lambda: False)

    assert render_page("https://x.de/", ExtractConfig(use_playwright=True)) is None


def test_the_missing_browser_notice_is_logged_once(monkeypatch, caplog) -> None:
    """One line per process, not one per page across a million companies."""
    monkeypatch.setattr(fetch_module, "playwright_available", lambda: False)
    monkeypatch.setattr(fetch_module, "_UNAVAILABLE_LOGGED", False)
    config = ExtractConfig(use_playwright=True)

    with caplog.at_level("INFO"):
        for _ in range(5):
            fetch_module._thread_local.session = None
            render_page("https://x.de/", config)

    assert sum("Chromium build is missing" in r.message for r in caplog.records) == 1


def test_render_returns_a_page_when_the_browser_works(monkeypatch) -> None:
    session = BrowserSession()
    monkeypatch.setattr(
        session, "render",
        lambda url: PageFetch(url=url, final_url=url, html="<p>ok</p>", method="playwright"),
    )
    monkeypatch.setattr(fetch_module, "_get_session", lambda: session)

    page = render_page("https://x.de/", ExtractConfig(use_playwright=True))

    assert page.method == "playwright"


# ---------------------------------------------------------------------------
# BrowserSession — failure handling
# ---------------------------------------------------------------------------

def test_a_session_that_cannot_start_renders_nothing(monkeypatch) -> None:
    session = BrowserSession()
    monkeypatch.setattr(session, "_start", lambda: False)

    assert session.render("https://x.de/") is None


def test_a_retired_session_does_not_try_again(monkeypatch) -> None:
    """Once the browser is gone, every later page would fail identically."""
    session = BrowserSession()
    session._failed = True

    def fail():
        raise AssertionError("a retired session must not start a browser")

    monkeypatch.setattr(session, "_start", fail)

    assert session.render("https://x.de/") is None


@pytest.mark.parametrize("message,retired", [
    ("Target page, context or browser has been closed", True),
    ("Browser crashed unexpectedly", True),
    ("Connection disconnected", True),
    ("Timeout 15000ms exceeded", False),
    ("net::ERR_NAME_NOT_RESOLVED", False),
])
def test_only_a_dead_browser_retires_the_session(message: str, retired: bool) -> None:
    """A navigation timeout says nothing about the browser's health.

    Retiring on one would cost every remaining company its render.
    """
    session = BrowserSession()

    session._note_failure(RuntimeError(message))

    assert session._failed is retired


def test_a_failed_render_returns_none_rather_than_raising(monkeypatch) -> None:
    class ExplodingBrowser:
        def new_context(self, **_kwargs):
            raise RuntimeError("Timeout 15000ms exceeded")

    session = BrowserSession()
    session._browser = ExplodingBrowser()
    monkeypatch.setattr(session, "_start", lambda: True)

    assert session.render("https://x.de/") is None
    assert session._failed is False


@pytest.mark.parametrize("status", [401, 403, 404, 500, 503])
def test_an_error_page_is_not_accepted_as_content(monkeypatch, status: int) -> None:
    """The HTTP path rejects non-2xx; the browser renders it happily.

    Measured on two live sites: a WAF answering the retry with 403 handed back
    a page whose only text was the words "403 Forbidden" — which the junk
    detector reads as perfectly clean, so it would have entered the corpus as
    that company's description.
    """
    class Response:
        def __init__(self, code: int) -> None:
            self.status = code

    class Page:
        url = "https://x.de/"

        def goto(self, *_args, **_kwargs):
            return Response(status)

        def wait_for_load_state(self, *_args, **_kwargs):
            return None

        def content(self):
            raise AssertionError("the body must not even be read")

    class Context:
        closed = False

        def new_page(self):
            return Page()

        def close(self):
            Context.closed = True

    class Browser:
        def new_context(self, **_kwargs):
            return Context()

    session = BrowserSession()
    session._browser = Browser()
    monkeypatch.setattr(session, "_start", lambda: True)

    assert session.render("https://x.de/") is None
    assert Context.closed is True


def test_a_2xx_render_is_accepted(monkeypatch) -> None:
    class Response:
        status = 200

    class Page:
        url = "https://x.de/"

        def goto(self, *_args, **_kwargs):
            return Response()

        def wait_for_load_state(self, *_args, **_kwargs):
            return None

        def content(self):
            return "<p>Inhalt</p>"

    class Context:
        def new_page(self):
            return Page()

        def close(self):
            return None

    class Browser:
        def new_context(self, **_kwargs):
            return Context()

    session = BrowserSession()
    session._browser = Browser()
    monkeypatch.setattr(session, "_start", lambda: True)

    assert session.render("https://x.de/").html == "<p>Inhalt</p>"


def test_the_context_is_closed_even_when_the_page_fails(monkeypatch) -> None:
    """A leaked context is a leaked renderer process per page."""
    closed: list[bool] = []

    class Context:
        def new_page(self):
            raise RuntimeError("Timeout 15000ms exceeded")

        def close(self):
            closed.append(True)

    class Browser:
        def new_context(self, **_kwargs):
            return Context()

    session = BrowserSession()
    session._browser = Browser()
    monkeypatch.setattr(session, "_start", lambda: True)
    session.render("https://x.de/")

    assert closed == [True]


def test_a_teardown_failure_is_swallowed(monkeypatch) -> None:
    class Stubborn:
        def close(self):
            raise RuntimeError("already gone")

        def stop(self):
            raise RuntimeError("already gone")

    session = BrowserSession()
    session._browser = Stubborn()
    session._playwright = Stubborn()

    session.close()  # must not raise

    assert session._browser is None
    assert session._playwright is None


def test_an_empty_render_is_not_a_page(monkeypatch) -> None:
    class Page:
        url = "https://x.de/"

        def goto(self, *_args, **_kwargs):
            return None

        def wait_for_load_state(self, *_args, **_kwargs):
            return None

        def content(self):
            return ""

    class Context:
        def new_page(self):
            return Page()

        def close(self):
            return None

    class Browser:
        def new_context(self, **_kwargs):
            return Context()

    session = BrowserSession()
    session._browser = Browser()
    monkeypatch.setattr(session, "_start", lambda: True)

    assert session.render("https://x.de/") is None


def test_a_settle_timeout_still_yields_the_dom() -> None:
    """Sites with polling widgets never go network-idle; that is not an error."""
    class Page:
        url = "https://x.de/final"

        def goto(self, *_args, **_kwargs):
            return None

        def wait_for_load_state(self, *_args, **_kwargs):
            raise RuntimeError("Timeout 3000ms exceeded")

        def content(self):
            return "<p>Inhalt</p>"

    class Context:
        def new_page(self):
            return Page()

        def close(self):
            return None

    class Browser:
        def new_context(self, **_kwargs):
            return Context()

    session = BrowserSession()
    session._browser = Browser()
    session._start = lambda: True

    page = session.render("https://x.de/")

    assert page.html == "<p>Inhalt</p>"
    assert page.final_url == "https://x.de/final"
    assert page.method == "playwright"


# ---------------------------------------------------------------------------
# close_session
# ---------------------------------------------------------------------------

def test_closing_without_a_session_is_a_no_op() -> None:
    close_session()
    close_session()

    assert getattr(fetch_module._thread_local, "session", None) is None


def test_closing_shuts_the_browser_down_and_forgets_it() -> None:
    """The driver is a live subprocess; dropping the reference does not reap it."""
    class Recorder:
        closed = False

        def close(self):
            Recorder.closed = True

        def stop(self):
            return None

    session = BrowserSession()
    session._browser = Recorder()
    fetch_module._thread_local.session = session

    close_session()

    assert Recorder.closed is True
    assert fetch_module._thread_local.session is None


# ---------------------------------------------------------------------------
# playwright_available
# ---------------------------------------------------------------------------

def test_availability_requires_the_downloaded_browser(monkeypatch) -> None:
    """The package alone is not enough — Chromium is a separate download."""
    import shared.playwright_setup as setup

    monkeypatch.setattr(setup, "is_chromium_installed", lambda: False)

    assert playwright_available() is False

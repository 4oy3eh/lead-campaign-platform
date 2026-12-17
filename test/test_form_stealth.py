"""playwright-stealth is on, set up for German pages, wherever the app opens a browser.

Its defaults claim en-US navigator languages, while every browser context of
the app uses ``locale="de-DE"``: a site could see the mismatch, or answer in
English. ``shared.playwright_setup.german_stealth()`` builds the one
configuration (``navigator.languages`` = ``de-DE``, ``de``) used by:

- the form sender (``workers/contact_form_engine.py``) and the form analyser
  (``enrichment/contact_form_analyzer.py``), on their browser context before
  the page opens, so analysis and submission see the same page; the analyser
  used to import 1.x ``stealth_sync``, which playwright-stealth 2 no longer
  has, so it ran without stealth;
- the site extractor (``enrichment/site_extractor/fetch.py``), which wraps
  the Playwright instance (a context is patched too late for the challenge it
  passes).

Without the package each goes on without stealth, with a warning. No browser
is started: stand-in browsers and a stand-in ``playwright_stealth`` module.
"""

from __future__ import annotations

import logging
import sys
import types
from unittest.mock import MagicMock

import pytest

from shared import playwright_setup
from workers.contact_form_engine import ContactFormEngine

GERMAN = ("de-DE", "de")
COMPANY = {
    "company_id": 1, "name": "Muster GmbH", "website": "https://firma.example",
    "contact_page_url": "https://firma.example/kontakt", "contact_max": "Guten Tag",
    "form_fields": {"text": {"type": "textarea", "purpose": "message"}},
}


class _Navigation(Exception):
    """Raised by the stand-in page on its first navigation."""


class StandInBrowser:
    """One context with one page; the context logs ``new_page`` into *calls*."""

    def __init__(self, calls: list[tuple]) -> None:
        self.page = MagicMock()
        self.page.goto.side_effect = _Navigation("stop at the first navigation")
        self.context = MagicMock()
        self.context.new_page.side_effect = lambda: (calls.append(("new_page",)), self.page)[1]
        self.manager = MagicMock()
        self.manager.__exit__.return_value = False
        launch = self.manager.__enter__.return_value.chromium.launch
        launch.return_value.new_context.return_value = self.context
        self.new_context = launch.return_value.new_context


@pytest.fixture()
def stealth(monkeypatch: pytest.MonkeyPatch) -> list[tuple]:
    """A stand-in ``playwright_stealth``; returns the calls made on it, in order."""
    calls: list[tuple] = []

    class Stealth:
        def __init__(self, **kwargs: object) -> None:
            calls.append(("Stealth", kwargs))

        def apply_stealth_sync(self, target: object) -> None:
            calls.append(("apply_stealth_sync", target))

        def use_sync(self, manager: object) -> object:
            calls.append(("use_sync", manager))
            return manager

    module = types.ModuleType("playwright_stealth")
    module.__dict__["Stealth"] = Stealth
    monkeypatch.setitem(sys.modules, "playwright_stealth", module)
    return calls


@pytest.fixture()
def no_stealth(monkeypatch: pytest.MonkeyPatch) -> None:
    """playwright-stealth is not installed."""
    monkeypatch.setitem(sys.modules, "playwright_stealth", None)


def _browser(monkeypatch: pytest.MonkeyPatch, calls: list[tuple]) -> StandInBrowser:
    """A stand-in ``sync_playwright`` whose page stops at its first navigation."""
    browser = StandInBrowser(calls)
    monkeypatch.setattr("playwright.sync_api.sync_playwright", lambda: browser.manager)
    monkeypatch.setattr("shared.playwright_setup.is_chromium_installed", lambda: True)
    return browser


def _submit() -> tuple[bool, str]:
    engine = ContactFormEngine(
        sender={"name": "Erika Muster"}, form_subject="", timeout=1, terminlink="",
        campaign_dates={}, db=None, profile_name=None)
    return engine.submit_form(dict(COMPANY), is_stopped=lambda: False)


def _analyse() -> str | None:
    from enrichment.contact_form_analyzer import ContactFormAnalyzer

    return ContactFormAnalyzer(llm=MagicMock())._playwright_render("https://firma.example")


# --------------------------------------------------------------------------- #
# The one configuration
# --------------------------------------------------------------------------- #

def test_the_installed_package_takes_the_german_languages() -> None:
    """The real playwright-stealth 2.x: the parameter exists and reaches its script."""
    configured = playwright_setup.german_stealth()
    assert configured is not None
    assert configured.navigator_languages_override == GERMAN
    assert '"de-DE"' in configured.script_payload


def test_without_the_package_there_is_no_stealth_and_a_warning(no_stealth, caplog) -> None:
    with caplog.at_level(logging.WARNING):
        assert playwright_setup.german_stealth() is None
    assert "playwright-stealth" in caplog.text


# --------------------------------------------------------------------------- #
# The form sender and the form analyser
# --------------------------------------------------------------------------- #

@pytest.mark.parametrize("open_page", [_submit, _analyse], ids=["sender", "analyser"])
def test_the_context_gets_german_stealth_before_the_page_opens(
    open_page, stealth, monkeypatch
) -> None:
    browser = _browser(monkeypatch, stealth)
    open_page()
    assert stealth == [("Stealth", {"navigator_languages_override": GERMAN}),
                       ("apply_stealth_sync", browser.context), ("new_page",)]
    browser.page.goto.assert_called_once()
    assert browser.new_context.call_args.kwargs["locale"] == "de-DE"


@pytest.mark.parametrize("open_page", [_submit, _analyse], ids=["sender", "analyser"])
def test_without_the_package_the_page_opens_all_the_same(open_page, no_stealth, monkeypatch):
    calls: list[tuple] = []
    browser = _browser(monkeypatch, calls)
    open_page()
    assert calls == [("new_page",)]
    browser.page.goto.assert_called_once()


def test_the_sender_reports_the_navigation_error(stealth, monkeypatch) -> None:
    _browser(monkeypatch, stealth)
    assert _submit() == (False, "Playwright error: stop at the first navigation")


# --------------------------------------------------------------------------- #
# The site extractor
# --------------------------------------------------------------------------- #

def test_the_site_extractor_wraps_playwright_with_german_stealth(stealth, monkeypatch) -> None:
    from enrichment.site_extractor import fetch

    manager = MagicMock()
    monkeypatch.setattr("playwright.sync_api.sync_playwright", lambda: manager)
    started = fetch._start_playwright()
    assert stealth == [("Stealth", {"navigator_languages_override": GERMAN}),
                       ("use_sync", manager)]
    assert started is manager.__enter__.return_value


def test_the_site_extractor_starts_plain_playwright_without_the_package(
    no_stealth, monkeypatch
) -> None:
    from enrichment.site_extractor import fetch

    manager = MagicMock()
    monkeypatch.setattr("playwright.sync_api.sync_playwright", lambda: manager)
    assert fetch._start_playwright() is manager.start.return_value

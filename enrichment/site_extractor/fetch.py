#!/usr/bin/env python3
"""Retrieval: cheap HTTP first, a real browser only when it buys something.

This is the one module in the package with side effects on the network. It has
two jobs and keeps them apart:

  * :func:`fetch_page` — a thin wrapper over :mod:`shared.http_fetcher`, which
    is deliberately left in charge. Its three-pass WAF bypass (minimal headers
    → browser headers → curl_cffi Chrome TLS impersonation), its 5 MB body cap
    and its charset handling are the reason fetching works on German SMB sites
    at all, and none of that is reimplemented here.
  * :func:`render_page` — a Chromium render for pages whose content only
    exists after JavaScript runs. Off unless ``extractor.use_playwright`` is
    enabled, and it degrades to nothing at all rather than failing the crawl
    when the browser is unavailable.

**Deciding** to escalate is not this module's job: the caller measures the
signal it got and asks for a render if it wants one.
"""
from __future__ import annotations

import logging
import threading

from enrichment.site_extractor.models import ExtractConfig, PageFetch
from shared.http_fetcher import FetchFailure, FetchResult, fetch_with_diagnostics

logger = logging.getLogger(__name__)

# Chromium is launched once per thread and reused. Relaunching per page — what
# enrichment/contact_form_analyzer.py does — costs a few hundred milliseconds
# and a process teardown every time, which at a 1.2M-row corpus is the whole
# budget. A fresh *context* per page is cheap by comparison and keeps cookies
# and storage from leaking between companies, so contexts are not pooled.
_thread_local = threading.local()

# Every render is bounded twice: once by navigation and once by the settle
# wait afterwards. A JS site that never reaches network idle must cost a fixed
# amount of time, not an unbounded one.
_NAV_TIMEOUT_MS = 15_000
_SETTLE_TIMEOUT_MS = 3_000

_UNAVAILABLE_LOGGED = False


def fetch_page(url: str, config: ExtractConfig | None = None) -> PageFetch | FetchFailure:
    """Retrieve *url* over plain HTTP.

    Args:
        url: Absolute URL, or a bare host — the fetcher prepends a scheme and
            falls back from https to http.
        config: Supplies the timeout; defaults are used when omitted.

    Returns:
        :class:`PageFetch` on success, or the fetcher's own
        :class:`~shared.http_fetcher.FetchFailure` so the caller can record
        *why* a site could not be read.
    """
    cfg = config or ExtractConfig()
    result = fetch_with_diagnostics(url, timeout=cfg.fetch_timeout)
    if isinstance(result, FetchResult):
        return PageFetch(
            url=url, final_url=result.final_url, html=result.html, method="http"
        )
    return result


def render_page(url: str, config: ExtractConfig | None = None) -> PageFetch | None:
    """Retrieve *url* through headless Chromium, or return None.

    None means "no render available or it did not work" — never an exception.
    A missing feature flag, missing browser binaries, a navigation timeout or a
    crashed browser all land here, because a crawl over a million companies
    must not stop for any of them.

    Args:
        url: Absolute URL to open.
        config: Supplies :attr:`~ExtractConfig.use_playwright`; defaults are
            used when omitted.

    Returns:
        :class:`PageFetch` with ``method='playwright'``, or None.
    """
    cfg = config or ExtractConfig()
    if not cfg.use_playwright:
        return None

    session = _get_session()
    if session is None:
        return None
    return session.render(url)


def close_session() -> None:
    """Shut down this thread's browser, if it started one.

    Must be called on the thread that used the browser, before it exits: a
    Playwright browser holds a live Node driver subprocess, and dropping the
    last Python reference does not reap it. Safe to call when no browser was
    ever started, and safe to call twice.
    """
    session = getattr(_thread_local, "session", None)
    if session is not None:
        session.close()
        _thread_local.session = None


def playwright_available() -> bool:
    """Report whether a render could be attempted at all.

    Checks the package import and the presence of a downloaded Chromium build,
    the latter via :func:`shared.playwright_setup.is_chromium_installed`, which
    the Settings tab already uses to offer the install.

    Returns:
        True when both are present.
    """
    try:
        import playwright.sync_api  # noqa: F401
    except ImportError:
        return False
    try:
        from shared.playwright_setup import is_chromium_installed
    except ImportError:
        return False
    return is_chromium_installed()


class BrowserSession:
    """One Chromium instance, owned by one thread, reused across pages.

    Playwright's sync API is not thread-safe: a browser created on one thread
    must not be driven from another. Instances are therefore held in
    thread-local storage and never shared, which is also why the class does no
    locking of its own.
    """

    def __init__(self) -> None:
        """Prepare an unstarted session. The browser launches on first use."""
        self._playwright = None
        self._browser = None
        self._failed = False

    def render(self, url: str) -> PageFetch | None:
        """Open *url*, wait for it to settle, and return its rendered HTML.

        Args:
            url: Absolute URL to open.

        Returns:
            :class:`PageFetch` on success, None on any failure. A failure that
            leaves the browser unusable disables this session permanently, so
            the next page falls back to HTTP instead of retrying a dead
            subprocess for every remaining company.
        """
        if self._failed or not self._start():
            return None

        context = None
        try:
            context = self._browser.new_context(
                viewport={"width": 1280, "height": 900},
                user_agent=(
                    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                    "AppleWebKit/537.36 (KHTML, like Gecko) "
                    "Chrome/131.0.0.0 Safari/537.36"
                ),
                locale="de-DE",
            )
            page = context.new_page()
            response = page.goto(
                url, timeout=_NAV_TIMEOUT_MS, wait_until="domcontentloaded"
            )
            # The HTTP path rejects non-2xx through raise_for_status; the
            # browser happily renders whatever the server returns, so the same
            # rule has to be applied here. Without it a WAF answering the retry
            # with 403 hands back a page whose only content is the words "403
            # Forbidden" — text the junk detector reads as perfectly clean, and
            # which then enters the corpus as that company's description.
            if response is not None and not 200 <= response.status < 300:
                logger.info(f"Rendering {url} returned HTTP {response.status}")
                return None
            # domcontentloaded fires before client-side rendering finishes;
            # networkidle usually follows within a moment. Overrunning it is
            # normal on sites with polling widgets and is not an error — the
            # DOM at that point is good enough to extract from.
            try:
                page.wait_for_load_state("networkidle", timeout=_SETTLE_TIMEOUT_MS)
            except Exception:  # noqa: BLE001 — timeout type varies by version
                logger.debug(f"{url} never went network-idle; using the DOM as-is")
            html = page.content()
            final_url = page.url
        except Exception as exc:  # noqa: BLE001 — navigation, crash, protocol
            logger.info(f"Playwright could not render {url}: {exc}")
            self._note_failure(exc)
            return None
        finally:
            if context is not None:
                try:
                    context.close()
                except Exception as exc:  # noqa: BLE001 — teardown must not raise
                    logger.debug(f"Closing the browser context failed: {exc}")

        if not html:
            return None
        return PageFetch(url=url, final_url=final_url, html=html, method="playwright")

    def close(self) -> None:
        """Stop the browser and its driver. Never raises."""
        for name, method in (("_browser", "close"), ("_playwright", "stop")):
            handle = getattr(self, name)
            if handle is None:
                continue
            try:
                getattr(handle, method)()
            except Exception as exc:  # noqa: BLE001 — teardown must not raise
                logger.debug(f"Shutting down {name} failed: {exc}")
            setattr(self, name, None)

    def _start(self) -> bool:
        """Launch Chromium if it is not running yet.

        Returns:
            True when a browser is available to drive.
        """
        if self._browser is not None:
            return True
        try:
            self._playwright = _start_playwright()
            self._browser = self._playwright.chromium.launch(
                headless=True,
                args=["--disable-blink-features=AutomationControlled", "--no-sandbox"],
            )
            logger.info("Chromium started for site extraction")
            return True
        except Exception as exc:  # noqa: BLE001 — import, download, launch
            logger.warning(f"Chromium unavailable, continuing HTTP-only: {exc}")
            self._failed = True
            self.close()
            return False

    def _note_failure(self, exc: Exception) -> None:
        """Disable the session when the browser itself is gone.

        A navigation timeout says nothing about the browser and must not cost
        the remaining pages their renders. A closed or crashed browser means
        every later call would fail the same way, so the session is retired.

        Args:
            exc: The exception raised by the failed render.
        """
        message = str(exc).lower()
        if "closed" in message or "crash" in message or "disconnected" in message:
            logger.warning("Chromium died; falling back to HTTP for this thread")
            self._failed = True
            self.close()



def _start_playwright():
    """Start Playwright, with automation fingerprints masked when possible.

    Worth doing, measured: a Cloudflare browser challenge that a plain headless
    Playwright could not get past — it kept returning a "Client Challenge"
    interstitial — is cleared when stealth wraps the Playwright instance. It
    has to wrap the *instance*: patching a context after it exists arrives too
    late to matter, as the same site still came back blocked that way. Stealth
    is not a universal key either — a site answering 403 at the server does so
    regardless, because that block never depended on the browser.

    ``shared.playwright_setup.german_stealth()`` is the configuration the
    form analyser and sender use too: navigator languages ``de-DE``, ``de``,
    like the contexts' locale (stealth's default is en-US). A missing or
    changed package degrades to a plain instance rather than failing.

    Returns:
        A started Playwright instance, stealthy if the package allowed it.
    """
    from playwright.sync_api import sync_playwright

    from shared.playwright_setup import german_stealth

    try:
        stealth = german_stealth()
        if stealth is None:
            return sync_playwright().start()
        return stealth.use_sync(sync_playwright()).__enter__()
    except Exception as exc:  # noqa: BLE001 — optional hardening, never fatal
        logger.info(f"Continuing without stealth patches: {exc}")
        return sync_playwright().start()


def _get_session() -> BrowserSession | None:
    """Return this thread's browser session, starting one if needed.

    Returns:
        A :class:`BrowserSession`, or None when Playwright cannot be used at
        all — logged once per process rather than once per page.
    """
    global _UNAVAILABLE_LOGGED

    session = getattr(_thread_local, "session", None)
    if session is not None:
        return None if session._failed else session

    if not playwright_available():
        if not _UNAVAILABLE_LOGGED:
            _UNAVAILABLE_LOGGED = True
            logger.info(
                "Playwright or its Chromium build is missing; JavaScript-only "
                "pages will be skipped. Install it from the Settings tab."
            )
        return None

    session = BrowserSession()
    _thread_local.session = session
    return session

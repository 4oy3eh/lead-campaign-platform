#!/usr/bin/env python3
"""RedirectCache — per-run dedup of websites reached via HTTP redirect.

Shared by the interactive (:mod:`workers.unified_enrichment_worker`) and night
batch (:mod:`workers.batch_enrichment_worker`) enrichers. Pure logic: only
``threading`` and ``urllib`` — no Qt, no DB, no network.
"""
from __future__ import annotations

import threading


class RedirectCache:
    """Per-run cache that prevents reprocessing the same website reached via redirect.

    Problem: company A has website "old-brand.de" and company B has website
    "new-brand.de", but "old-brand.de" HTTP-redirects to "new-brand.de".
    Without this cache both would trigger 3 Gemini calls each for the same content.

    Solution: after fetching company A we record the *final* (post-redirect) domain
    as the cache key along with the enrichment result.  When company B is fetched
    its final domain matches the cached key — we copy the result directly without
    any API calls and log it as a redirect duplicate.

    The cache is instantiated once per enrichment run and discarded afterwards;
    it is never persisted.

    Thread-safe: lookup/store are guarded by a lock because companies are
    analysed concurrently by a thread pool. For parallel runs use
    :py:meth:`lookup_or_claim` — a plain lookup→analyse→store sequence is racy:
    two companies redirecting to the same domain and in flight simultaneously
    would both miss the cache and both burn the full set of Gemini calls.
    """

    @staticmethod
    def _domain(url: str) -> str:
        """Return lowercase domain without ``www.`` prefix."""
        from urllib.parse import urlparse
        host = urlparse(url if "://" in url else "https://" + url).netloc.lower()
        return host.removeprefix("www.")

    def __init__(self) -> None:
        self._store: dict[str, dict] = {}
        self._inflight: dict[str, threading.Event] = {}
        self._lock = threading.Lock()

    def lookup(self, final_url: str) -> dict | None:
        """Return the cached enrichment result for *final_url*'s domain, or None."""
        with self._lock:
            return self._store.get(self._domain(final_url))

    def lookup_or_claim(
        self,
        final_url: str,
        should_abort=None,
    ) -> tuple[dict | None, bool]:
        """Atomically look up a domain or claim it for analysis.

        When another pool thread is already analysing the same domain, blocks
        until that analysis finishes (its result is then returned) or
        *should_abort* fires.

        Args:
            final_url: Post-redirect URL whose domain keys the cache.
            should_abort: Optional zero-arg callable checked twice per second
                while waiting; True aborts the wait.

        Returns:
            ``(result, owns)`` — exactly one of:
            ``(dict, False)``: cached result available, use it;
            ``(None, True)``: caller claimed the domain and MUST later call
            :py:meth:`store` (success) or :py:meth:`release` (failure);
            ``(None, False)``: aborted while waiting.
        """
        domain = self._domain(final_url)
        while True:
            with self._lock:
                if domain in self._store:
                    return self._store[domain], False
                event = self._inflight.get(domain)
                if event is None:
                    self._inflight[domain] = threading.Event()
                    return None, True
            # Another thread is analysing this domain — wait for its result,
            # then re-check (the owner may have released without storing).
            while not event.wait(0.5):
                if should_abort is not None and should_abort():
                    return None, False

    def store(self, final_url: str, result: dict) -> None:
        """Cache *result* under the normalised domain and wake any waiters."""
        domain = self._domain(final_url)
        with self._lock:
            self._store[domain] = result
            event = self._inflight.pop(domain, None)
        if event is not None:
            event.set()

    def release(self, final_url: str) -> None:
        """Drop a claim without storing a result (analysis failed).

        Wakes waiting threads so they can run their own analysis instead of
        inheriting a partial/failed result.
        """
        with self._lock:
            event = self._inflight.pop(self._domain(final_url), None)
        if event is not None:
            event.set()

    def register_if_absent(self, final_url: str, value: dict) -> dict | None:
        """Atomic check-and-set: store *value* unless the domain is already known.

        Used by the batch submit worker where the placeholder is available
        immediately (no analysis window between lookup and store).

        Returns:
            The existing entry when the domain was already registered
            (caller is a duplicate), or None when *value* was stored.
        """
        with self._lock:
            domain = self._domain(final_url)
            existing = self._store.get(domain)
            if existing is not None:
                return existing
            self._store[domain] = value
            return None

    def is_cross_domain_redirect(self, original_url: str, final_url: str) -> bool:
        """Return True when fetch crossed a domain boundary (real redirect)."""
        return self._domain(original_url) != self._domain(final_url)

    def final_domain(self, url: str) -> str:
        """Public accessor for the normalised domain (used in log messages)."""
        return self._domain(url)

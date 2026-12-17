"""The Gemini entries of the AI list, for the WZ analysis.

The WZ analysis runs on Google Gemini only (Batch API and embeddings), on
the Gemini entries of the process-wide LLM client in list order. A batch job
and its input file belong to the project of the key that created them, so
every job records the fingerprint of that key (``wz_batch_jobs.key_fp``) and
is polled, collected and cancelled with that entry. A job recorded before
fingerprints has none: the entries are asked in list order.

:meth:`GeminiKeys.run` sends one call through the retry engine of
:mod:`shared.llm.retry`: a minute limit waits the server's ``retryDelay``
(or the next entry takes over at once), a daily quota takes the entry out
until midnight Pacific time, Stop ends every wait.
"""

from __future__ import annotations

import threading
import time
from collections.abc import Callable
from typing import Any, TypeVar

from shared.app_config import AppConfig
from shared.i18n import tr
from shared.i18n_keys import K
from shared.llm.client import make_llm
from shared.llm.failover import FailoverList, ListEntry, key_fingerprint, make_entry
from shared.llm.gate import Gate
from shared.llm.gemini import batch_client, classify_gemini
from shared.llm.retry import run

ResultT = TypeVar("ResultT")

#: Only these entries can answer the WZ analysis.
PROVIDERS = frozenset({"gemini"})


class NoGeminiEntry(RuntimeError):
    """The AI list has no Google Gemini entry; the message says so."""


class GeminiKeys:
    """The Gemini entries and one Batch API client per key.

    Args:
        entries: The failover list (its Gemini entries are used, in order).
        timeout: Seconds per request of a Batch API client.
        clients: Prebuilt clients by entry id (an injected client); others
            are built on first use.
        clock: Epoch seconds, for the stall clock and the gate.
        sleep: Sleeps the given seconds, for the gate.
    """

    def __init__(self, entries: FailoverList, *, timeout: float = 120.0,
                 clients: dict[str, Any] | None = None,
                 clock: Callable[[], float] = time.time,
                 sleep: Callable[[float], None] = time.sleep) -> None:
        """Hold the list; clients are built on first use."""
        self.failover = entries
        self._timeout = timeout
        self._clients = dict(clients or {})
        self._clock, self._sleep = clock, sleep
        self._lock = threading.Lock()

    @classmethod
    def from_settings(cls, settings: AppConfig, timeout: float = 120.0) -> GeminiKeys:
        """The Gemini entries of the app's AI list.

        Args:
            settings: The app's settings.
            timeout: Seconds per Batch API request.

        Raises:
            NoGeminiEntry: The list has no Gemini entry.
        """
        entries = make_llm(settings).entries
        if entries.first(PROVIDERS) is None:
            raise NoGeminiEntry(tr(K.common.ai_needs_gemini_entry,
                                   task=tr(K.common.ai_task_wz)))
        entries.reprobe()  # a key or model fixed since the last run is tried again
        return cls(entries, timeout=timeout)

    @classmethod
    def injected(cls, client: Any) -> GeminiKeys:
        """One entry whose client is *client* (a test's fake, a caller's own client)."""
        entry = make_entry(1, "gemini", "injected-client", "", "injected")
        return cls(FailoverList([entry]), clients={entry.id: client})

    def entries(self) -> list[ListEntry]:
        """The Gemini entries in list order."""
        return [entry for entry in self.failover.entries if entry.provider in PROVIDERS]

    def client(self, entry: ListEntry) -> Any:
        """The Batch API client of *entry*, built once with the timeout."""
        with self._lock:
            client = self._clients.get(entry.id)
            if client is None:
                client = batch_client(entry.api_key, self._timeout)
                self._clients[entry.id] = client
            return client

    def first_client(self) -> Any:
        """The client of Gemini entry 1, for calls that belong to no job.

        Raises:
            NoGeminiEntry: The list has no Gemini entry.
        """
        entries = self.entries()
        if not entries:
            raise NoGeminiEntry(tr(K.common.ai_needs_gemini_entry,
                                   task=tr(K.common.ai_task_wz)))
        return self.client(entries[0])

    def clients_for(self, key_fp: str | None) -> list[tuple[str, Any]]:
        """The clients that may own a job, with their key fingerprints.

        Args:
            key_fp: The job's ``key_fp``; None for a job recorded before it.

        Returns:
            The client of the entry with that key (none when the key left the
            list); for a job without one every Gemini entry in list order.
        """
        candidates = [(key_fingerprint(entry.api_key), entry) for entry in self.entries()]
        if key_fp:
            candidates = [(fp, entry) for fp, entry in candidates if fp == key_fp]
        return [(fp, self.client(entry)) for fp, entry in candidates]

    def run(self, call: Callable[[ListEntry], ResultT],
            stop_event: threading.Event | None = None) -> ResultT:
        """Run *call* on the first usable Gemini entry, retrying as the error kinds say.

        Args:
            call: Sends the request with the given entry.
            stop_event: Stop of the run; set, it ends every wait.

        Returns:
            What *call* returned.

        Raises:
            LLMError: Stop (``STOPPED``), ten minutes of only limits or
                outages (``STALLED``), or this request failed.
            AllEntriesOut: Every Gemini entry is out (daily quota, key, model).
            Exception: What *call* raised that is no Gemini failure.
        """
        stopped = stop_event.is_set if stop_event is not None else (lambda: False)
        gate = Gate(stopped, clock=self._clock, sleep=self._sleep)
        return run(call, classify_gemini, self.failover, gate, providers=PROVIDERS,
                   clock=self._clock)


def as_keys(client: Any) -> GeminiKeys:
    """*client* itself when it is a :class:`GeminiKeys`, else one injected entry."""
    return client if isinstance(client, GeminiKeys) else GeminiKeys.injected(client)


def own_keys(client: Any) -> GeminiKeys | None:
    """*client* when it is a :class:`GeminiKeys`, else None.

    A caller's own client (a test's fake, a command-line client) leaves the
    embeddings on the embedder's client, which may be another one.
    """
    return client if isinstance(client, GeminiKeys) else None


def entry_one(client: Any) -> Any:
    """The client of Gemini entry 1 when *client* is a :class:`GeminiKeys`, else *client*.

    For the calls that belong to no job: the interactive judge (command line)
    and an embedder's default client.
    """
    return client.first_client() if isinstance(client, GeminiKeys) else client


def fingerprint(entry: ListEntry) -> str:
    """The ``key_fp`` a job created with *entry* records."""
    return key_fingerprint(entry.api_key)

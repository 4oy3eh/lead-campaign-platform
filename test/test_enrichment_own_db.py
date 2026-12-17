"""``EnrichmentWorker`` runs on a DB connection of its own thread.

It used to run every repository call of the AI Enricher on the GUI thread's
connection. ``run()`` now opens its own (``WorkerBase.open_own_db``) and closes
it at the end; without one the run does not start (its log says why) and touches
neither the database nor the AI.
"""

from __future__ import annotations

from types import SimpleNamespace

import pytest

from shared.i18n import tr
from shared.i18n_keys import K
from workers.enrichment_worker import EnrichmentConfig, EnrichmentMode, EnrichmentWorker
from workers.worker_base import OwnConnectionError, WorkerBase


class Untouchable:
    """Fails the test on any attribute access: the shared DB, or the AI."""

    def __init__(self, what: str) -> None:
        """Name the object for the failure message.

        Args:
            what: What this stands in for.
        """
        self.__dict__["_what"] = what

    def __getattr__(self, name: str) -> object:
        """Fail on every attribute.

        Args:
            name: The attribute asked for.
        """
        pytest.fail(f"{self._what} was used: .{name}")


class OwnDB:
    """The worker thread's own manager: one validator read, recorded."""

    def __init__(self, fail_with: Exception | None = None) -> None:
        """Serve an empty company list, or raise *fail_with* on the read.

        Args:
            fail_with: The exception the read raises, if any.
        """
        self.reads = 0
        self.disconnected = False
        self._fail_with = fail_with
        self.enrichment = SimpleNamespace(
            get_companies_for_enrichment_validation=self._read
        )

    def _read(self, **_filters: object) -> list[dict]:
        self.reads += 1
        if self._fail_with is not None:
            raise self._fail_with
        return []

    def disconnect(self) -> None:
        """Remember the close."""
        self.disconnected = True


def _run(shared: object, llm: object = None) -> SimpleNamespace:
    """Run a validator task synchronously; collect the log and the final stats."""
    worker = EnrichmentWorker(
        EnrichmentConfig(mode=EnrichmentMode.VALIDATORS, enabled_validators=[], llm=llm),
        shared,
    )
    seen = SimpleNamespace(log=[], stats=[])
    worker.log_line.connect(seen.log.append)
    worker.finished_stats.connect(seen.stats.append)
    worker.run()
    return seen


def _opens(monkeypatch: pytest.MonkeyPatch, shared: object, own: object) -> None:
    """``open_own_db(shared)`` returns *own*; any other argument fails."""

    def open_own(db: object) -> object:
        assert db is shared
        return own

    monkeypatch.setattr(WorkerBase, "open_own_db", staticmethod(open_own))


def test_the_run_reads_on_its_own_connection_and_closes_it(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    shared, own = Untouchable("the shared connection"), OwnDB()
    _opens(monkeypatch, shared, own)

    seen = _run(shared)

    assert own.reads == 1
    assert own.disconnected
    assert all("error" not in stats for stats in seen.stats)


def test_the_connection_is_closed_when_the_task_crashes(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    shared, own = Untouchable("the shared connection"), OwnDB(RuntimeError("boom"))
    _opens(monkeypatch, shared, own)

    seen = _run(shared)

    assert own.disconnected
    assert seen.stats == [{"error": "boom"}]


def test_no_own_connection_means_not_started_and_nothing_touched(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """No fallback: the not-started text in the log, the run ends, no DB and no AI call."""

    def refuse(_db: object) -> object:
        raise OwnConnectionError("connection refused")

    monkeypatch.setattr(WorkerBase, "open_own_db", staticmethod(refuse))

    seen = _run(Untouchable("the shared connection"), llm=Untouchable("the AI"))

    text = tr(K.enrichment.not_started_no_own_db, error="connection refused")
    assert seen.log == [text]
    assert seen.stats == [{"error": text}]


def test_the_not_started_text_word_for_word() -> None:
    """The German wording, word for word."""
    from shared.i18n import get_i18n

    i18n = get_i18n()
    language = i18n.get_language()
    try:
        i18n.set_language("de")
        assert tr(K.enrichment.not_started_no_own_db, error="X") == (
            "Anreicherung nicht gestartet: Es konnte keine eigene "
            "Datenbankverbindung geöffnet werden (X). Es wurde nichts geändert."
        )
    finally:
        i18n.set_language(language)

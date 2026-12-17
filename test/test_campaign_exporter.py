"""Tests for CampaignExportWorker and the reader the scheduled tab hands it.

The worker fetches through the callable it is given; the controller's reader
reads on a connection of the export thread's own and never falls back to the
GUI thread's.

The worker takes ``fetch_companies`` instead of a controller, so a plain function stands in for the controller here. ``run()`` is
called directly on the test thread: the constructor needs no QApplication and
the signals reach the connected slots directly.
"""

import threading
from collections.abc import Callable
from pathlib import Path
from types import SimpleNamespace

import pytest

from controllers.scheduled_campaign_controller import (
    ScheduledCampaignController,
    read_companies_detail,
)
from test.repo_helpers import PROFILE_A, add_company
from workers.campaign_exporter import CampaignExportWorker
from workers.worker_base import OwnConnectionError, WorkerBase


def _run_worker(
    fetch_companies: Callable[[int], list[dict]], filepath: Path
) -> tuple[list[int], list[str]]:
    """Run the worker synchronously and collect what it emits.

    Args:
        fetch_companies: The callable handed to the worker.
        filepath: Destination CSV path.

    Returns:
        The row counts emitted by ``export_finished`` and the messages
        emitted by ``error``.
    """
    finished: list[int] = []
    errors: list[str] = []
    worker = CampaignExportWorker(fetch_companies, 7, str(filepath))
    worker.export_finished.connect(finished.append)
    worker.error.connect(errors.append)
    worker.run()
    return finished, errors


def test_fetches_the_campaign_and_writes_the_csv(tmp_path: Path) -> None:
    """The callable gets the campaign ID; its rows end up in the CSV."""
    asked: list[int] = []

    def fetch(campaign_id: int) -> list[dict]:
        asked.append(campaign_id)
        return [{"name": "Muster GmbH", "email": "info@example.test"}]

    target = tmp_path / "export.csv"
    finished, errors = _run_worker(fetch, target)

    assert asked == [7]
    assert finished == [1]
    assert errors == []
    lines = target.read_text(encoding="utf-8-sig").splitlines()
    assert lines[0].startswith("Firmenname;")
    assert lines[1].startswith("Muster GmbH;")
    assert "info@example.test" in lines[1]


def test_a_failing_fetch_emits_error(tmp_path: Path) -> None:
    """An exception from the callable becomes the ``error`` signal."""

    def fetch(campaign_id: int) -> list[dict]:
        raise RuntimeError("database gone")

    target = tmp_path / "export.csv"
    finished, errors = _run_worker(fetch, target)

    assert finished == []
    assert errors == ["database gone"]
    assert not target.exists()


# --------------------------------------------------------------------------- #
# The reader the tab hands the worker: its own connection, never the shared one
# --------------------------------------------------------------------------- #


class _Untouchable:
    """The GUI thread's manager: any use from the export fails the test."""

    def __getattr__(self, name: str) -> object:
        """Fail on every attribute.

        Args:
            name: The attribute asked for.
        """
        pytest.fail(f"the shared connection was used: .{name}")


class _OwnDB:
    """The export thread's own manager; records its reads and its close."""

    def __init__(self, rows: list[dict]) -> None:
        """Serve *rows* for every campaign.

        Args:
            rows: The company detail rows to return.
        """
        self.asked: list[int] = []
        self.disconnected = False
        self.scheduled = SimpleNamespace(
            get_scheduled_campaign_companies_detail=self._detail
        )
        self._rows = rows

    def _detail(self, campaign_id: int) -> list[dict]:
        self.asked.append(campaign_id)
        return self._rows

    def disconnect(self) -> None:
        """Remember the close."""
        self.disconnected = True


def test_the_reader_uses_its_own_connection_and_closes_it(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    shared, own = _Untouchable(), _OwnDB([{"name": "Muster GmbH"}])
    monkeypatch.setattr(WorkerBase, "open_own_db",
                        staticmethod(lambda db: own if db is shared else None))

    reader = ScheduledCampaignController(shared).companies_detail_reader()

    assert reader(7) == [{"name": "Muster GmbH"}]
    assert own.asked == [7]
    assert own.disconnected


def test_the_reader_closes_its_connection_when_the_read_fails(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    own = _OwnDB([])

    def broken(_campaign_id: int) -> list[dict]:
        raise RuntimeError("relation does not exist")

    own.scheduled.get_scheduled_campaign_companies_detail = broken
    monkeypatch.setattr(WorkerBase, "open_own_db", staticmethod(lambda _db: own))

    with pytest.raises(RuntimeError):
        read_companies_detail(_Untouchable(), 7)
    assert own.disconnected


def test_the_reader_follows_a_reconnect(monkeypatch: pytest.MonkeyPatch) -> None:
    """A reader taken after ``set_db`` mirrors the new database."""
    old, new = _Untouchable(), _Untouchable()
    opened: list[object] = []

    def open_own(db: object) -> _OwnDB:
        opened.append(db)
        return _OwnDB([])

    monkeypatch.setattr(WorkerBase, "open_own_db", staticmethod(open_own))
    controller = ScheduledCampaignController(old)
    controller.set_db(new)
    controller.companies_detail_reader()(7)
    assert opened == [new]


def test_no_own_connection_fails_the_export_and_names_the_reason(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    """No fallback: the existing "export failed" dialog gets the server's reason."""

    def refuse(_db: object) -> object:
        raise OwnConnectionError("connection refused")

    monkeypatch.setattr(WorkerBase, "open_own_db", staticmethod(refuse))
    reader = ScheduledCampaignController(_Untouchable()).companies_detail_reader()

    target = tmp_path / "export.csv"
    finished, errors = _run_worker(reader, target)

    assert finished == []
    assert errors == ["connection refused"]
    assert not target.exists()


def test_a_campaign_exports_from_a_worker_thread(pg_core_db: object, tmp_path: Path) -> None:
    """Real PostgreSQL: the export thread reads on a connection of its own."""
    pg_core_db.profile_tables.ensure_profile_tables(PROFILE_A)
    for name in ("Muster GmbH", "Beispiel AG"):
        add_company(pg_core_db, name, email=f"info@{name.split()[0].lower()}.example.de")
    campaign_id = pg_core_db.scheduled.create_scheduled_campaign(
        PROFILE_A, "Firma A", "Dezember", "2026-12-10", "08:00", "16:00", is_test=True,
    )
    pg_core_db.scheduled.add_companies_to_scheduled_campaign(campaign_id, [1, 2])
    reader = ScheduledCampaignController(pg_core_db).companies_detail_reader()
    target = tmp_path / "export.csv"
    worker = CampaignExportWorker(reader, campaign_id, str(target))

    thread = threading.Thread(target=worker.run)
    thread.start()
    thread.join(timeout=30)

    lines = target.read_text(encoding="utf-8-sig").splitlines()
    assert [line.split(";")[0] for line in lines[1:]] == ["Beispiel AG", "Muster GmbH"]
    assert pg_core_db.is_connected()

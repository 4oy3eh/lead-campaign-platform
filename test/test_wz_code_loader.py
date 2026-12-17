"""The WZ code loader can be cancelled, so closing the app never kills a running QThread.

No database: the dedicated connection is a fake whose read blocks until the
query is cancelled (``conn.cancel()``, as psycopg2 offers) or the loader asks
to stop between chunks.
"""
from __future__ import annotations

import os
import sys
import threading
import time

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import pytest  # noqa: E402
from PyQt6.QtWidgets import QApplication  # noqa: E402

_app = QApplication.instance() or QApplication(sys.argv)

from database.wz.code_store import WZLoadCancelled, load_or_build_wz_store  # noqa: E402
from workers.wz_code_loader import WZCodeLoader  # noqa: E402


@pytest.fixture(autouse=True)
def _fakes_are_their_own_store(monkeypatch):
    """The fake databases here implement the ``WzStore`` methods themselves."""
    from database.wz import code_store

    for module in (code_store,):
        monkeypatch.setattr(module, "WzStore", lambda db: db)


class FakeConn:
    def __init__(self) -> None:
        self.cancelled = threading.Event()

    def cancel(self) -> None:
        self.cancelled.set()


class BlockingDB:
    """A dedicated connection whose code read runs until it is cancelled."""

    def __init__(self, stop_between_chunks: bool = False) -> None:
        self.conn = FakeConn()
        self.reading = threading.Event()
        self.stop_between_chunks = stop_between_chunks
        self.disconnected = False

    def get_wz_fingerprint(self):
        return None

    def load_wz_code_store(self, should_stop=None):
        self.reading.set()
        deadline = time.time() + 20
        while time.time() < deadline:
            if self.conn.cancelled.is_set() and not self.stop_between_chunks:
                raise RuntimeError("canceling statement due to user request")
            if self.stop_between_chunks and should_stop is not None and should_stop():
                raise WZLoadCancelled()
            time.sleep(0.01)
        pytest.fail("the read was never cancelled")

    def disconnect(self) -> None:
        self.disconnected = True


def _loader(monkeypatch, tmp_path, fake):
    from workers.worker_base import WorkerBase

    monkeypatch.setattr(WorkerBase, "open_dedicated_db", staticmethod(lambda _db: (fake, fake)))
    loader = WZCodeLoader(lambda: fake, tmp_path, lambda: None)
    events = []
    loader.loaded.connect(lambda result: events.append(("loaded", result)))
    loader.failed.connect(lambda message: events.append(("failed", message)))
    return loader, events


@pytest.mark.parametrize("between_chunks", [False, True])
def test_cancel_stops_a_running_load_and_the_thread_ends(monkeypatch, tmp_path,
                                                         between_chunks):
    fake = BlockingDB(stop_between_chunks=between_chunks)
    loader, events = _loader(monkeypatch, tmp_path, fake)
    loader.start()
    assert fake.reading.wait(5) and loader.is_loading()

    started = time.time()
    loader.cancel()
    assert loader.wait(None)
    assert time.time() - started < 5
    assert fake.conn.cancelled.is_set() and fake.disconnected
    _app.processEvents()
    assert events == []  # a cancelled load reports nothing, not even a failure


def test_no_load_starts_after_cancel(monkeypatch, tmp_path):
    fake = BlockingDB()
    loader, _events = _loader(monkeypatch, tmp_path, fake)
    loader.cancel()
    loader.start()
    assert not loader.is_loading() and not fake.reading.is_set()


def test_the_store_loader_checks_for_a_stop_before_reading(tmp_path):
    fake = BlockingDB()
    with pytest.raises(WZLoadCancelled):
        load_or_build_wz_store(fake, tmp_path, should_stop=lambda: True)
    assert not fake.reading.is_set()


def test_the_main_window_cancels_and_waits_on_close():
    import inspect

    from ui import main_window

    source = inspect.getsource(main_window.MainWindow.closeEvent)
    assert "self._wz_loader.cancel()" in source and "self._wz_loader.wait(None)" in source

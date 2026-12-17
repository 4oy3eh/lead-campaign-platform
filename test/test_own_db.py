"""``WorkerBase.open_own_db``: a thread's own connection, never the shared one.

A psycopg2 connection must not cross threads. ``open_dedicated_db`` returns a
manager without a connection when the server refuses (and the shared one for a
stand-in without settings); ``open_own_db`` raises ``OwnConnectionError``
instead, and its callers (``read_service``, the stats job) stop before any query.
"""

from __future__ import annotations

from collections.abc import Callable, Iterator
from types import SimpleNamespace

import pytest

from controllers import wz_service_controller
from controllers.wz_service_controller import read_service
from workers.worker_base import OwnConnectionError, WorkerBase


class Untouchable:
    """A shared manager that fails the test on any attribute access."""

    def __getattr__(self, name: str) -> object:
        """Fail on every attribute.

        Args:
            name: The attribute asked for.
        """
        pytest.fail(f"the shared connection was used: .{name}")


class FakeOwn:
    """The thread's own manager; records that it was closed."""

    def __init__(self) -> None:
        """Start connected."""
        self.disconnected = False

    def disconnect(self) -> None:
        """Remember the close."""
        self.disconnected = True


# --------------------------------------------------------------------------- #
# The helper
# --------------------------------------------------------------------------- #


def test_a_manager_without_settings_raises() -> None:
    """A stand-in without ``config`` is no longer used as it is."""
    with pytest.raises(OwnConnectionError):
        WorkerBase.open_own_db(SimpleNamespace())


def test_none_raises() -> None:
    """No app database at all: nothing to mirror."""
    with pytest.raises(OwnConnectionError):
        WorkerBase.open_own_db(None)


def test_a_refused_connection_raises_with_the_server_message(pg_server: dict) -> None:
    """The reason reaches the caller, so a log line can show it."""
    shared = SimpleNamespace(config={**pg_server, "port": 1, "dbname": "nowhere",
                                     "connect_timeout": 3})
    with pytest.raises(OwnConnectionError) as caught:
        WorkerBase.open_own_db(shared)
    assert "port 1" in str(caught.value)
    assert "\n" not in str(caught.value)


def test_a_multi_line_server_message_becomes_one_line(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """psycopg2 reports one line per address tried; ``{error}`` stays on one line."""
    import psycopg2

    from database.connection import Database

    def refuse(**_params: object) -> None:
        raise psycopg2.OperationalError(
            'connection to server at "127.0.0.1", port 1 failed: Connection refused\n'
            "\tIs the server running on that host?\n"
            'connection to server at "::1", port 1 failed: Connection refused\n'
        )

    monkeypatch.setattr(psycopg2, "connect", refuse)
    db = Database({"host": "localhost", "port": 1})

    assert db.connect(quiet=True) is False
    assert db.last_error == (
        'connection to server at "127.0.0.1", port 1 failed: Connection refused '
        "Is the server running on that host? "
        'connection to server at "::1", port 1 failed: Connection refused'
    )


def test_it_opens_a_new_connection_with_the_same_settings(pg_app_db: object) -> None:
    """A second manager, connected, on the shared one's settings."""
    own = WorkerBase.open_own_db(pg_app_db)
    try:
        assert own is not pg_app_db
        assert own.conn is not pg_app_db.conn
        assert own.config == pg_app_db.config
        assert own.read("SELECT 1") == [(1,)]
    finally:
        own.disconnect()
    assert pg_app_db.is_connected()


# --------------------------------------------------------------------------- #
# read_service
# --------------------------------------------------------------------------- #


def _store_reading(monkeypatch: pytest.MonkeyPatch, row: Callable[[], dict]) -> list:
    """Make ``WzStore(db).get_wz_service()`` return *row()*; record the db."""
    seen: list = []

    def store(db: object) -> SimpleNamespace:
        seen.append(db)
        return SimpleNamespace(get_wz_service=row)

    monkeypatch.setattr(wz_service_controller, "WzStore", store)
    return seen


def test_read_service_reads_on_its_own_connection_and_closes_it(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    shared, own = Untouchable(), FakeOwn()
    monkeypatch.setattr(WorkerBase, "open_own_db",
                        staticmethod(lambda db: own if db is shared else None))
    seen = _store_reading(monkeypatch, lambda: {"state": "idle"})

    assert read_service(shared) == {"state": "idle"}
    assert seen == [own]
    assert own.disconnected


def test_read_service_reads_nothing_without_its_own_connection(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def refuse(_db: object) -> object:
        raise OwnConnectionError("refused")

    monkeypatch.setattr(WorkerBase, "open_own_db", staticmethod(refuse))
    seen = _store_reading(monkeypatch, lambda: pytest.fail("read without a connection"))

    assert read_service(Untouchable()) is None
    assert seen == []


def test_read_service_closes_its_connection_when_the_read_fails(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    own = FakeOwn()
    monkeypatch.setattr(WorkerBase, "open_own_db", staticmethod(lambda _db: own))

    def broken() -> dict:
        raise RuntimeError("relation does not exist")

    _store_reading(monkeypatch, broken)
    assert read_service(Untouchable()) is None
    assert own.disconnected


# --------------------------------------------------------------------------- #
# The fallback reasons are translated
# --------------------------------------------------------------------------- #


@pytest.fixture()
def german() -> Iterator[None]:
    """Switch the UI language to German for one test."""
    from shared.i18n import get_i18n

    i18n = get_i18n()
    language = i18n.get_language()
    i18n.set_language("de")
    try:
        yield
    finally:
        i18n.set_language(language)


def test_no_settings_is_said_in_the_ui_language(german: None) -> None:
    with pytest.raises(OwnConnectionError) as caught:
        WorkerBase.open_own_db(SimpleNamespace())
    assert str(caught.value) == "keine Datenbank-Einstellungen vorhanden"


def test_a_refusal_without_a_reason_is_said_in_the_ui_language(
    german: None, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from database.connection import Database

    monkeypatch.setattr(Database, "connect", lambda self, quiet=False: False)
    with pytest.raises(OwnConnectionError) as caught:
        WorkerBase.open_own_db(SimpleNamespace(config={"host": "localhost"}))
    assert str(caught.value) == "Verbindung abgelehnt"

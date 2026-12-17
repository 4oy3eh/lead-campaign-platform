"""Settings "Save and reconnect" (``MainWindow.on_database_reconnect``).

Against the PostgreSQL test server (conftest fixtures only): the database the
app is pointed at is migrated before the main connection opens, exactly as
on start (``database.migrate.connect_migrated``). An unreachable server and
an upgrade blocked by an older app on another PC, and one that waited too
long for another PC's migration each get their own dialog.
"""

from __future__ import annotations

from collections.abc import Callable, Iterator
from unittest.mock import MagicMock

import psycopg2
import pytest
from alembic.script import ScriptDirectory

from database import migrate
from test.revision_ddl import baseline_revision
from ui import main_window
from ui.main_window import MainWindow

BASELINE_SQL = baseline_revision().BASELINE_SQL


@pytest.fixture()
def host(monkeypatch: pytest.MonkeyPatch) -> Iterator[MagicMock]:
    """A stand-in MainWindow; its new connection is closed afterwards."""
    window = MagicMock()
    monkeypatch.setattr(main_window, "QMessageBox", MagicMock())
    try:
        yield window
    finally:
        if not isinstance(window.db, MagicMock):
            window.db.disconnect()


def _settings(params: dict) -> dict:
    """The dict the Settings tab hands over for *params*."""
    return {key: params[key] for key in ("host", "port", "user", "password")} | {
        "database": params["dbname"]
    }


def _version(params: dict) -> list[tuple]:
    """The Alembic stamp of the database, or [] without one."""
    conn = psycopg2.connect(**params)
    try:
        with conn.cursor() as cur:
            cur.execute("SELECT to_regclass('alembic_version') IS NOT NULL")
            if not cur.fetchone()[0]:
                return []
            cur.execute("SELECT version_num FROM alembic_version")
            return cur.fetchall()
    finally:
        conn.close()


def test_reconnect_migrates_an_empty_database(host, pg_database: Callable[[], dict]):
    params = pg_database()
    head = ScriptDirectory.from_config(
        migrate._alembic_config(migrate.MIGRATIONS_DIR)
    ).get_current_head()

    MainWindow.on_database_reconnect(host, _settings(params))

    main_window.QMessageBox.critical.assert_not_called()
    assert host.db.is_connected()
    assert _version(params) == [(head,)]
    assert host.db.read("SELECT to_regclass('companies') IS NOT NULL") == [(True,)]
    # The sent history of the new database comes with the full engine load,
    # not from a separate read on the GUI thread.
    host._propagate_db_to_filters.assert_called_once()
    host._sent_history.request.assert_not_called()


def test_reconnect_hands_the_new_database_to_the_db_tools_window(
    host, pg_database: Callable[[], dict]
):
    """The open DB Tools window (AI Enricher) must not keep the closed connection."""
    window = host._enrichment_window

    MainWindow.on_database_reconnect(host, _settings(pg_database()))

    window.set_db.assert_called_once_with(host.db)
    assert host.db.is_connected()


def test_reconnect_without_a_db_tools_window(host, pg_database: Callable[[], dict]):
    host._enrichment_window = None

    MainWindow.on_database_reconnect(host, _settings(pg_database()))

    main_window.QMessageBox.critical.assert_not_called()
    assert host.db.is_connected()


def test_reconnect_to_an_unreachable_server_says_so(host, pg_server: dict):
    settings = {"host": "127.0.0.1", "port": 1, "database": "nowhere",
                "user": pg_server["user"], "password": pg_server["password"]}

    MainWindow.on_database_reconnect(host, settings)

    main_window.QMessageBox.critical.assert_called_once()
    assert isinstance(host.db, MagicMock), "no new connection was installed"
    host.i18n.t.assert_any_call(main_window.K.settings.postgres_failed)


def test_reconnect_blocked_by_an_older_app_says_the_database_is_busy(
    host, pg_database: Callable[[], dict]
):
    params = pg_database()
    # An older database that no app version with Alembic has seen yet.
    _execute(params, BASELINE_SQL.read_text(encoding="utf-8"),
             "ALTER TABLE companies DROP COLUMN unified_checked_at")
    reader = psycopg2.connect(**params)
    try:
        with reader.cursor() as cur:
            cur.execute("SELECT count(*) FROM companies")  # an older app's idle read
        MainWindow.on_database_reconnect(host, _settings(params))
    finally:
        reader.rollback()
        reader.close()

    main_window.QMessageBox.critical.assert_called_once()
    assert isinstance(host.db, MagicMock), "no new connection was installed"
    host.i18n.t.assert_any_call(main_window.K.startup.db_busy)



def test_reconnect_while_another_pc_migrates_says_wait(
    host, pg_database: Callable[[], dict], monkeypatch: pytest.MonkeyPatch
):
    monkeypatch.setattr(migrate, "MIGRATION_LOCK_WAIT", "300ms")
    params = pg_database()
    holder = psycopg2.connect(**params)
    try:
        with holder.cursor() as cur:
            cur.execute("SELECT pg_advisory_xact_lock(%s)", (migrate.MIGRATION_LOCK,))
        MainWindow.on_database_reconnect(host, _settings(params))
    finally:
        holder.rollback()
        holder.close()

    main_window.QMessageBox.critical.assert_called_once()
    assert isinstance(host.db, MagicMock), "no new connection was installed"
    host.i18n.t.assert_any_call(main_window.K.startup.db_migrating)


def _execute(params: dict, *statements: str) -> None:
    """Run statements in one committed transaction."""
    conn = psycopg2.connect(**params)
    try:
        with conn.cursor() as cur:
            for statement in statements:
                cur.execute(statement)
        conn.commit()
    finally:
        conn.close()

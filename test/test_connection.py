"""database/connection.py: Database, its transaction and read helpers.

Against the PostgreSQL test server (conftest fixtures only):

1. ``transaction()`` commits a finished block and rolls back on an
   exception and on a ``BaseException`` (KeyboardInterrupt), which is
   re-raised; the connection is idle afterwards either way.
2. A lock wait past ``lock_timeout`` raises ``DatabaseBusyError`` and
   writes nothing; without ``lock_timeout`` a lock error (``NOWAIT``) stays
   the caller's psycopg2 error. ``advisory_lock`` serialises blocks across
   connections.
3. ``read()`` returns tuples or dicts and ends a failed read's transaction.
4. ``render_sql()`` quotes parameters without running the statement and
   needs a UTF8 connection; an unknown name is an ``AttributeError``.
5. ``connection`` is the open connection; without one (before ``connect()``,
   after ``disconnect()``) it raises ``NotConnectedError``, and so does every
   helper and repository call that needs it. Before the accessor that was an
   ``AttributeError`` on None; both are caught by the callers' ``except
   Exception``.
"""

from __future__ import annotations

import threading
from collections.abc import Callable, Iterator

import psycopg2
import psycopg2.extensions
import pytest

from database.connection import Database, DatabaseBusyError, NotConnectedError

IDLE = psycopg2.extensions.TRANSACTION_STATUS_IDLE


class _Interrupt(BaseException):
    """Stands in for KeyboardInterrupt without stopping pytest."""


@pytest.fixture()
def db(pg_database: Callable[[], dict]) -> Iterator[Database]:
    """A connected Database on a throwaway database with one table."""
    database = Database(pg_database())
    assert database.connect(quiet=True)
    with database.conn.cursor() as cur:
        cur.execute("CREATE TABLE items (id INT PRIMARY KEY, name TEXT)")
    database.conn.commit()
    try:
        yield database
    finally:
        database.disconnect()


def _names(db: Database) -> list[str]:
    """Names in ``items`` as another session sees them (committed only)."""
    conn = psycopg2.connect(**db.config)
    try:
        with conn.cursor() as cur:
            cur.execute("SELECT name FROM items ORDER BY id")
            return [row[0] for row in cur.fetchall()]
    finally:
        conn.close()


def test_transaction_commits_a_finished_block(db):
    with db.transaction() as cur:
        cur.execute("INSERT INTO items VALUES (1, 'kept')")
    assert _names(db) == ["kept"]
    assert db.conn.get_transaction_status() == IDLE


def test_transaction_rolls_back_on_an_exception(db):
    with pytest.raises(ValueError):
        with db.transaction() as cur:
            cur.execute("INSERT INTO items VALUES (1, 'lost')")
            raise ValueError("boom")
    assert _names(db) == []
    assert db.conn.get_transaction_status() == IDLE


def test_transaction_rolls_back_on_keyboard_interrupt(db):
    with pytest.raises(_Interrupt):
        with db.transaction() as cur:
            cur.execute("INSERT INTO items VALUES (1, 'lost')")
            raise _Interrupt()
    assert db.conn.get_transaction_status() == IDLE
    # The next commit on the connection must not persist the half-written row.
    with db.transaction() as cur:
        cur.execute("INSERT INTO items VALUES (2, 'later')")
    assert _names(db) == ["later"]


def test_a_lock_timeout_is_a_busy_error(db):
    with db.transaction() as cur:
        cur.execute("INSERT INTO items VALUES (1, 'held')")
    holder = psycopg2.connect(**db.config)
    try:
        with holder.cursor() as cur:
            cur.execute("UPDATE items SET name = 'holder' WHERE id = 1")
        with pytest.raises(DatabaseBusyError) as caught:
            with db.transaction(lock_timeout="200ms", idle_timeout="10s") as cur:
                cur.execute("UPDATE items SET name = 'mine' WHERE id = 1")
        assert caught.value.__cause__.pgcode == "55P03"
        assert db.conn.get_transaction_status() == IDLE
    finally:
        holder.rollback()
        holder.close()
    assert _names(db) == ["held"]


def test_a_nowait_without_lock_timeout_stays_a_psycopg2_error(db):
    with db.transaction() as cur:
        cur.execute("INSERT INTO items VALUES (1, 'held')")
    holder = psycopg2.connect(**db.config)
    try:
        with holder.cursor() as cur:
            cur.execute("UPDATE items SET name = 'holder' WHERE id = 1")
        # 55P03 here comes from NOWAIT, not from a lock_timeout of the block:
        # the caller gets its own psycopg2 error, unchanged.
        with pytest.raises(psycopg2.errors.LockNotAvailable):
            with db.transaction() as cur:
                cur.execute("SELECT 1 FROM items WHERE id = 1 FOR UPDATE NOWAIT")
        assert db.conn.get_transaction_status() == IDLE
    finally:
        holder.rollback()
        holder.close()


def test_advisory_lock_serialises_blocks_across_connections(db):
    key = 0x54455354
    holder = psycopg2.connect(**db.config)
    done = threading.Event()

    def _write() -> None:
        with db.transaction(advisory_lock=key) as cur:
            cur.execute("INSERT INTO items VALUES (1, 'after')")
        done.set()

    try:
        with holder.cursor() as cur:
            cur.execute("SELECT pg_advisory_xact_lock(%s)", (key,))
        writer = threading.Thread(target=_write)
        writer.start()
        assert not done.wait(1.0), "the block ran while another session held the lock"
    finally:
        holder.rollback()
        holder.close()
    writer.join(timeout=10)
    assert done.is_set()
    assert _names(db) == ["after"]


def test_read_returns_tuples_or_dicts(db):
    with db.transaction() as cur:
        cur.execute("INSERT INTO items VALUES (1, 'a'), (2, 'b')")
    assert db.read("SELECT id, name FROM items ORDER BY id") == [(1, "a"), (2, "b")]
    rows = db.read("SELECT id, name FROM items WHERE id = %s", (2,), dict_rows=True)
    assert rows == [{"id": 2, "name": "b"}]


def test_a_failed_read_ends_its_transaction(db):
    with pytest.raises(psycopg2.Error):
        db.read("SELECT missing_column FROM items")
    assert db.conn.get_transaction_status() == IDLE
    assert db.read("SELECT count(*) FROM items") == [(0,)]


def test_render_sql_quotes_without_running(db):
    db.conn.set_client_encoding("UTF8")
    rendered = db.render_sql("SELECT %s, %s", ("O'Brien GmbH", 3))
    assert rendered == "SELECT 'O''Brien GmbH', 3"
    assert db.read("SELECT count(*) FROM items") == [(0,)]  # nothing ran
    db.conn.set_client_encoding("LATIN1")
    with pytest.raises(ValueError, match="UTF8"):
        db.render_sql("SELECT %s", ("x",))


def test_an_unknown_attribute_is_an_attribute_error():
    database = Database({})
    assert not hasattr(database, "no_such_method")
    assert not hasattr(database, "store_wz_results")  # WZ is WzStore(db)


def test_connection_is_the_open_connection(db):
    assert db.connection is db.conn


@pytest.mark.parametrize(
    "call",
    [
        lambda database: database.connection,
        lambda database: database.read("SELECT 1"),
        lambda database: database.render_sql("SELECT %s", (1,)),
        lambda database: database.enrichment.set_company_junk_website(1),
        lambda database: database.stats.get_stat_today("sent"),
    ],
    ids=["connection", "read", "render_sql", "repository write", "repository read"],
)
def test_without_a_connection_a_call_raises_not_connected(call):
    database = Database({})
    with pytest.raises(NotConnectedError, match="not connected"):
        call(database)


def test_after_disconnect_the_connection_is_gone(db):
    db.disconnect()
    assert db.conn is None
    assert not db.test_connection()  # logged, not raised, as before
    with pytest.raises(NotConnectedError):
        db.connection

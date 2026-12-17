"""The PostgreSQL connection every repository works through.

``Database`` owns one psycopg2 connection (one per thread: a worker builds
its own ``Database``), the lock that serialises the threads sharing it, and
two scoped helpers: :meth:`Database.transaction` for writes and
:meth:`Database.read` for reads. Repositories never cache the connection;
they go through ``db.connection`` (or check ``db.conn`` for None first)
every time, because a reconnect replaces it in place.
"""

from __future__ import annotations

import logging
import threading
from collections.abc import Generator
from contextlib import contextmanager
from functools import cached_property

import psycopg2
from psycopg2.extensions import connection as Connection
from psycopg2.extensions import cursor as Cursor
from psycopg2.extras import RealDictCursor

from database.profile_tables import ProfileTables
from database.repositories.companies import CompaniesRepository
from database.repositories.discovery import DiscoveryRepository
from database.repositories.enrichment import EnrichmentRepository
from database.repositories.filter_data import FilterDataRepository
from database.repositories.followups import FollowupsRepository
from database.repositories.forms import FormsRepository
from database.repositories.scheduled import ScheduledRepository
from database.repositories.sending import SendingRepository
from database.repositories.sent_log import SentLogRepository
from database.repositories.site_crawl import SiteCrawlRepository
from database.repositories.stats import StatsRepository

logger = logging.getLogger(__name__)

#: SQLSTATE of a lock wait that ran out (``lock_timeout``).
LOCK_NOT_AVAILABLE = "55P03"


class DatabaseBusyError(RuntimeError):
    """A write timed out waiting for a lock another session holds.

    Nothing was written and the operation can simply be retried.
    """


class NotConnectedError(RuntimeError):
    """A query was attempted while the :class:`Database` has no connection.

    Raised by :attr:`Database.connection` before :meth:`Database.connect`
    and after :meth:`Database.disconnect`.
    """


class Database:
    """One PostgreSQL connection with its lock and transaction helpers.

    Attributes:
        config: psycopg2 keyword arguments.
        conn: The open connection, or None before :meth:`connect` and after
            :meth:`disconnect`. Code that only runs with a connection reads
            :attr:`connection` instead.
        write_lock: Serialises the threads that share this connection
            (psycopg2 connections are not thread-safe).
        last_error: Why the last :meth:`connect` failed, on one line; empty
            after a successful one.
    """

    def __init__(self, db_config: dict) -> None:
        """Remember the settings; nothing is opened yet.

        Args:
            db_config: psycopg2 keyword arguments (host, port, database or
                dbname, user, password, ...).
        """
        self.config = db_config
        self.conn: Connection | None = None
        self.write_lock = threading.RLock()
        self.last_error = ""
        # Short-lived worker connections open and close every few seconds;
        # logging them at INFO floods the console.
        self._log_level = logging.INFO

    @cached_property
    def profile_tables(self) -> ProfileTables:
        """Per-profile table listing and DDL (``database/profile_tables.py``)."""
        return ProfileTables(self)

    @cached_property
    def sent_log(self) -> SentLogRepository:
        """The ``sent_log`` index: backfill, probe and mirror helpers."""
        return SentLogRepository(self)

    @cached_property
    def companies(self) -> CompaniesRepository:
        """Company rows: lookups, OSM and e-mail lead imports, single-field writes."""
        return CompaniesRepository(self)

    @cached_property
    def enrichment(self) -> EnrichmentRepository:
        """Validator and enricher inputs, and their writes back to companies."""
        return EnrichmentRepository(self)

    @cached_property
    def filter_data(self) -> FilterDataRepository:
        """Bulk loads for the campaign filter engine: companies, sent history."""
        return FilterDataRepository(self)

    @cached_property
    def discovery(self) -> DiscoveryRepository:
        """AI market research: runs, candidates, the companies they created."""
        return DiscoveryRepository(self)

    @cached_property
    def site_crawl(self) -> SiteCrawlRepository:
        """The crawl cache: one compact document per crawled website."""
        return SiteCrawlRepository(self)

    @cached_property
    def stats(self) -> StatsRepository:
        """Dashboard and overview statistics, daily app counters."""
        return StatsRepository(self)

    @cached_property
    def sending(self) -> SendingRepository:
        """Sent-email records: first email, followup, status, pending rows."""
        return SendingRepository(self)

    @cached_property
    def forms(self) -> FormsRepository:
        """Contact forms: analysis results, sender selection, send records."""
        return FormsRepository(self)

    @cached_property
    def scheduled(self) -> ScheduledRepository:
        """Scheduled campaigns and the companies reserved under them."""
        return ScheduledRepository(self)

    @cached_property
    def followups(self) -> FollowupsRepository:
        """Follow-up candidates and the scheduled follow-up runs."""
        return FollowupsRepository(self)

    @property
    def connection(self) -> Connection:
        """The connection, for code that only runs while connected.

        Raises:
            NotConnectedError: :attr:`conn` is None (never connected, or
                disconnected).
        """
        conn = self.conn
        if conn is None:
            raise NotConnectedError("the database is not connected")
        return conn

    def connect(self, quiet: bool = False) -> bool:
        """Open the connection (autocommit off).

        Args:
            quiet: Log at DEBUG instead of INFO, for short-lived worker
                connections.

        Returns:
            True when connected; False (logged, reason in ``last_error``)
            when the server refused.
        """
        try:
            self.conn = psycopg2.connect(**self.config)
            self.conn.autocommit = False
            self.last_error = ""
            self._log_level = logging.DEBUG if quiet else logging.INFO
            logger.log(self._log_level, "✅ Database connected")
            return True
        except Exception as exc:
            # psycopg2 reports one line per address tried; a log line or
            # dialog shows the reason on one line.
            self.last_error = " ".join(
                line.strip() for line in str(exc).splitlines() if line.strip()
            )
            logger.error(f"❌ Database connection failed: {exc}")
            return False

    def is_connected(self) -> bool:
        """Return True if there is an active database connection."""
        return self.conn is not None and self.conn.closed == 0

    @staticmethod
    def probe(db_config: dict) -> tuple[bool, str]:
        """Open a temporary connection to verify the PostgreSQL credentials.

        Does not modify the manager's state — only used for pre-flight checks.

        Args:
            db_config: Dict with keys host, port, database, user, password.

        Returns:
            Tuple of (success, error_message). error_message is empty on success.
        """
        try:
            conn = psycopg2.connect(**db_config)
            conn.cursor().execute("SELECT 1")
            conn.close()
            return True, ""
        except Exception as exc:
            return False, str(exc)

    def disconnect(self):
        """Disconnect from database"""
        if self.conn:
            try:
                self.conn.close()
            except Exception:
                pass
            finally:
                self.conn = None
            logger.log(self._log_level, "Database disconnected")

    def test_connection(self) -> bool:
        """Test database connection"""
        try:
            cursor = self.connection.cursor()
            cursor.execute("SELECT 1")
            cursor.fetchone()
            cursor.close()
            return True
        except Exception as e:
            logger.error(f"Connection test failed: {e}")
            return False

    def render_sql(self, template: str, params: tuple | list) -> str:
        """Return a statement with its parameters quoted, without running it.

        psycopg2 does the quoting (``cursor.mogrify``), so SQL written to a
        file for another database never builds a literal by hand.

        Args:
            template: Statement with ``%s`` placeholders.
            params: Values for the placeholders.

        Returns:
            The statement text.

        Raises:
            ValueError: The connection's client encoding is not UTF8; the
                text would not survive in a UTF-8 file.
        """
        encoding = self.connection.encoding
        if encoding != "UTF8":
            raise ValueError(f"render_sql needs a UTF8 connection, not {encoding}")
        with self.write_lock:
            cursor = self.connection.cursor()
            try:
                rendered = cursor.mogrify(template, params)
            finally:
                cursor.close()
        return rendered.decode("utf-8")

    def _rollback(self) -> None:
        """Roll back the open transaction; a failure there is logged, not raised.

        Called while another exception is already on its way up, which must
        stay the one the caller sees.
        """
        try:
            self.connection.rollback()
        except psycopg2.Error:
            logger.exception("Rollback failed")

    @contextmanager
    def transaction(
        self,
        lock_timeout: str | None = None,
        idle_timeout: str | None = None,
        advisory_lock: int | None = None,
    ) -> Generator[Cursor, None, None]:
        """One write transaction on this connection, under the write lock.

        Commits when the block finishes and rolls back on anything else, even
        a ``BaseException`` such as KeyboardInterrupt, which is re-raised: a
        transaction left open would be committed by the next unrelated commit
        on the connection.

        Args:
            lock_timeout: Bound on every lock wait, e.g. ``"30s"``; a wait
                that runs out raises :class:`DatabaseBusyError`. Without it a
                lock error (e.g. from ``NOWAIT``) is re-raised unchanged.
            idle_timeout: ``idle_in_transaction_session_timeout``: the server
                ends the session if the client stalls inside the block.
            advisory_lock: Key of a transaction-scoped advisory lock to take
                first, serialising this block across connections and PCs.

        Yields:
            A cursor; closed afterwards.

        Raises:
            DatabaseBusyError: A lock wait ran past *lock_timeout*; nothing
                was written.
        """
        with self.write_lock:
            cursor = self.connection.cursor()
            try:
                if lock_timeout is not None:
                    cursor.execute("SET LOCAL lock_timeout = %s", (lock_timeout,))
                if idle_timeout is not None:
                    cursor.execute(
                        "SET LOCAL idle_in_transaction_session_timeout = %s", (idle_timeout,)
                    )
                if advisory_lock is not None:
                    cursor.execute("SELECT pg_advisory_xact_lock(%s)", (advisory_lock,))
                yield cursor
                self.connection.commit()
            except BaseException as exc:
                self._rollback()
                # Only a wait this block bounded is "busy"; a 55P03 from the
                # caller's own NOWAIT stays the caller's psycopg2 error.
                if lock_timeout is not None and getattr(exc, "pgcode", None) == LOCK_NOT_AVAILABLE:
                    raise DatabaseBusyError(
                        f"waited {lock_timeout} for a lock another session holds; "
                        "nothing was written, retry"
                    ) from exc
                raise
            finally:
                cursor.close()

    def read(self, sql: str, params: tuple = (), dict_rows: bool = False) -> list:
        """Run one read under the write lock; roll back and re-raise on error.

        The lock keeps the read from interleaving with another thread's write
        transaction on the same connection. Like every read here it leaves
        its transaction open (no commit).

        Args:
            sql: Statement with ``%s`` placeholders (always formatted, so a
                literal ``%`` must be written ``%%``).
            params: Bind parameters, possibly empty.
            dict_rows: Return dicts instead of tuples.

        Returns:
            All rows.
        """
        with self.write_lock:
            factory = RealDictCursor if dict_rows else None
            cursor = self.connection.cursor(cursor_factory=factory)
            try:
                cursor.execute(sql, params)
                rows = cursor.fetchall()
            except BaseException:
                self._rollback()
                raise
            finally:
                cursor.close()
        return [dict(row) for row in rows] if dict_rows else list(rows)

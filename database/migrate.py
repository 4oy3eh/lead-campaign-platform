"""Bring a database to the newest schema revision (Alembic, ``migrations/``).

The app opens every main connection through :func:`connect_migrated` (on
start and on the Settings tab's "Save and reconnect"): it runs
:func:`upgrade` on its own short-lived connection before the main connection
exists, since that one idles inside a transaction and would block the DDL.
Several PCs share one server, so every upgrade runs
under a transaction-scoped advisory lock; a second PC starting at the same
time waits (at most :data:`MIGRATION_LOCK_WAIT`) and then finds nothing left
to do. A database stamped with a
revision this build does not know (a newer app version migrated it) is left
alone with a warning.

Revisions are hand-written SQL; SQLAlchemy is only the engine Alembic needs
and is never used by the rest of the app.
"""

from __future__ import annotations

import logging
from pathlib import Path

import psycopg2
from alembic import command
from alembic.config import Config
from alembic.runtime.migration import MigrationContext
from alembic.script import ScriptDirectory
from sqlalchemy import create_engine
from sqlalchemy.engine import Connection
from sqlalchemy.exc import DBAPIError
from sqlalchemy.pool import NullPool

from database.connection import LOCK_NOT_AVAILABLE, Database, DatabaseBusyError

logger = logging.getLogger(__name__)

#: ``migrations/`` in a source checkout. The app passes the path resolved
#: through ``shared.paths.get_resource_path`` so a frozen build finds it.
MIGRATIONS_DIR = Path(__file__).resolve().parent.parent / "migrations"

#: Key of the advisory lock every upgrade holds; 0x4C43504D spells "LCPM".
MIGRATION_LOCK = 0x4C43504D

#: How long an upgrade waits for :data:`MIGRATION_LOCK` while another PC
#: migrates (a big index build can take a while) before giving up.
MIGRATION_LOCK_WAIT = "60s"

#: Seconds a new connection may take before the server counts as
#: unreachable (``connect_timeout``), unless the caller's settings set one.
CONNECT_TIMEOUT = 10


class DatabaseUnavailableError(RuntimeError):
    """The server cannot be reached or refused the credentials."""


class MigrationInProgressError(DatabaseBusyError):
    """Another PC held the migration lock past :data:`MIGRATION_LOCK_WAIT`.

    Nothing was changed; starting again once that PC is done works.
    """


def _with_connect_timeout(db_config: dict) -> dict:
    """Return *db_config* with :data:`CONNECT_TIMEOUT` unless it sets its own.

    Args:
        db_config: psycopg2 keyword arguments.

    Returns:
        A new dict; *db_config* is not changed.
    """
    return {"connect_timeout": CONNECT_TIMEOUT, **db_config}


def _alembic_config(script_location: Path) -> Config:
    """Return an Alembic config for *script_location*, without an ini file.

    Args:
        script_location: The ``migrations/`` directory (env.py, versions/).

    Returns:
        The config.
    """
    config = Config()
    config.set_main_option("script_location", str(script_location))
    return config


def _current_revision(connection: Connection) -> str | None:
    """Return the revision the database is stamped with.

    Args:
        connection: Connection inside the upgrade transaction.

    Returns:
        The revision id, or None for a database Alembic never touched.
    """
    return MigrationContext.configure(connection).get_current_revision()


def upgrade(db_config: dict, script_location: Path = MIGRATIONS_DIR) -> str | None:
    """Upgrade the database to the newest revision.

    Everything runs in one transaction under :data:`MIGRATION_LOCK`: a failed
    revision leaves the database exactly as it was. Every wait is bounded:
    the connection by :data:`CONNECT_TIMEOUT`, the migration lock by
    :data:`MIGRATION_LOCK_WAIT`, each revision by its own ``lock_timeout``.

    Args:
        db_config: psycopg2 keyword arguments (host, port, database or dbname,
            user, password, ...).
        script_location: The ``migrations/`` directory.

    Returns:
        The revision the database is at afterwards. For a database stamped
        with a revision this build does not know, that revision, unchanged.

    Raises:
        MigrationInProgressError: Another PC kept migrating past
            :data:`MIGRATION_LOCK_WAIT`; nothing was changed.
        DatabaseBusyError: A revision ran out of its lock wait (another
            session, e.g. an older app on another PC, uses a table it must
            change); nothing was changed, the stamp included.
        psycopg2.Error: The server is unreachable or a revision failed.
        sqlalchemy.exc.DBAPIError: The same, wrapped by SQLAlchemy.
    """
    config = _alembic_config(script_location)
    known = {script.revision for script in ScriptDirectory.from_config(config).walk_revisions()}
    params = _with_connect_timeout(db_config)
    engine = create_engine(
        "postgresql+psycopg2://",
        creator=lambda: psycopg2.connect(**params),
        poolclass=NullPool,
    )
    try:
        with engine.begin() as connection:
            _take_migration_lock(connection)
            current, after = _upgrade_locked(connection, config, known)
        if after != current:
            logger.info("Database schema upgraded: %s -> %s", current or "(none)", after)
        return after
    except (psycopg2.Error, DBAPIError) as exc:
        if _lock_not_available(exc):
            raise DatabaseBusyError(
                "a table the schema upgrade must change is in use by another session "
                "(an older app version?); nothing was changed, start again once it is closed"
            ) from exc
        raise
    finally:
        engine.dispose()


def _take_migration_lock(connection: Connection) -> None:
    """Take :data:`MIGRATION_LOCK`, waiting at most :data:`MIGRATION_LOCK_WAIT`.

    The wait bound applies to this statement only: the revisions run with
    the server's default again and set their own ``lock_timeout``.

    Args:
        connection: Connection inside the upgrade transaction.

    Raises:
        MigrationInProgressError: Another session held the lock that long.
    """
    connection.exec_driver_sql("SET LOCAL lock_timeout = %s", (MIGRATION_LOCK_WAIT,))
    try:
        connection.exec_driver_sql("SELECT pg_advisory_xact_lock(%s)", (MIGRATION_LOCK,))
    except DBAPIError as exc:
        if _lock_not_available(exc):
            raise MigrationInProgressError(
                f"another PC has been updating the database schema for over "
                f"{MIGRATION_LOCK_WAIT}; nothing was changed, start again once it is done"
            ) from exc
        raise
    connection.exec_driver_sql("SET LOCAL lock_timeout = DEFAULT")


def _upgrade_locked(
    connection: Connection, config: Config, known: set[str]
) -> tuple[str | None, str | None]:
    """Run the pending revisions; the caller holds the migration lock.

    Args:
        connection: Connection inside the upgrade transaction.
        config: The Alembic config.
        known: Every revision id of this build.

    Returns:
        ``(revision before, revision after)``; both the same for a database
        at a revision this build does not know, which is left alone.
    """
    current = _current_revision(connection)
    if current is not None and current not in known:
        logger.warning(
            "Database schema is at revision %s, which this app version does not "
            "know (a newer version migrated it); leaving the schema unchanged",
            current,
        )
        return current, current
    config.attributes["connection"] = connection
    command.upgrade(config, "head")
    return current, _current_revision(connection)


def _lock_not_available(exc: BaseException) -> bool:
    """Whether *exc* is a lock wait that ran out (SQLSTATE 55P03).

    Args:
        exc: A psycopg2 error, or one SQLAlchemy wrapped (``.orig``).

    Returns:
        True for "canceling statement due to lock timeout" and its kin.
    """
    code = getattr(exc, "pgcode", None) or getattr(getattr(exc, "orig", None), "pgcode", None)
    return code == LOCK_NOT_AVAILABLE


def connect_migrated(
    db_config: dict, script_location: Path = MIGRATIONS_DIR
) -> Database:
    """Check the server, upgrade the schema, then open the main connection.

    The one way the app opens its main connection, so a database it is
    pointed at (on start or from the Settings tab) is always migrated first.
    Every connection gets :data:`CONNECT_TIMEOUT` unless *db_config* sets
    ``connect_timeout``, so an unreachable server fails within seconds. The
    main connection then runs the startup heal (``sent_log.ensure_sent_log``,
    which backfills rows written by older app versions); worker connections
    never do.

    Args:
        db_config: psycopg2 keyword arguments (host, port, database or dbname,
            user, password, ...).
        script_location: The ``migrations/`` directory.

    Returns:
        The connected ``Database``.

    Raises:
        DatabaseUnavailableError: The server cannot be reached or refused
            the credentials (the reason is the message).
        MigrationInProgressError: Another PC is still migrating; see
            :func:`upgrade`.
        DatabaseBusyError: The upgrade ran out of a lock wait; see
            :func:`upgrade`.
        psycopg2.Error: A revision failed.
        sqlalchemy.exc.DBAPIError: The same, wrapped by SQLAlchemy.
    """
    params = _with_connect_timeout(db_config)
    reachable, reason = Database.probe(params)
    if not reachable:
        raise DatabaseUnavailableError(reason)
    upgrade(params, script_location)
    # The workers' own connections copy these settings, timeout included.
    db = Database(params)
    if not db.connect():
        raise DatabaseUnavailableError("the connection failed after the schema upgrade")
    db.sent_log.ensure_sent_log()
    return db

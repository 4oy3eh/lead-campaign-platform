"""Alembic environment: runs the revisions on a connection handed in.

``database.migrate.upgrade`` opens the connection, takes the migration lock
and passes the connection in ``config.attributes["connection"]``. Without
one this file refuses to run, so the ``alembic`` command line can create
revision files (``alembic revision``) but can never reach a database by
itself: no URL, no config.json, no production server by accident.
"""

from __future__ import annotations

from alembic import context


def run_migrations() -> None:
    """Run the pending revisions inside the caller's transaction.

    Raises:
        RuntimeError: No connection was handed in (the command line, or
            offline ``--sql`` mode).
    """
    connection = context.config.attributes.get("connection")
    if connection is None or context.is_offline_mode():
        raise RuntimeError(
            "Migrations run only through database.migrate.upgrade(db_config); "
            "the alembic command line is for `alembic revision` only."
        )
    context.configure(connection=connection, target_metadata=None)
    with context.begin_transaction():
        context.run_migrations()


run_migrations()

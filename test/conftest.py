"""Shared pytest fixtures."""

from __future__ import annotations

import json
import os
import sys
import uuid
from collections.abc import Callable, Iterator

import pytest

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

from config_manager import ConfigManager  # noqa: E402
from shared import mail_domain, ses_sender  # noqa: E402
from shared.llm import client as llm_client  # noqa: E402
from test import profile_guard  # noqa: E402 - imported after the sys.path insert, like the above

#: The PostgreSQL test server: ``LCP_TEST_PG_*`` or the compose server
#: (``mise run db-up``). Tests never read config.json, so they cannot reach a
#: real database by accident.
_PG_DEFAULTS = {
    "host": "127.0.0.1",
    "port": "55432",
    "user": "postgres",
    "password": "",
}

# Set to "1" where the whole environment must be present (CI). Every skip in
# this suite means something is missing (PostgreSQL, Qt libraries, psql, an
# optional package), so in strict mode a skip is a failure: the gate cannot
# pass while tests silently do not run.
_STRICT_ENV = "LCP_TEST_STRICT"


def _fail_if_strict_skip(report: pytest.TestReport | pytest.CollectReport) -> None:
    """Turn a skip into a failure when strict mode is on.

    Expected failures (xfail) also report as skipped; they are left alone.

    Args:
        report: A test or collection report, changed in place.
    """
    if not report.skipped or hasattr(report, "wasxfail"):
        return
    if os.environ.get(_STRICT_ENV) != "1":
        return
    reason = report.longrepr[2] if isinstance(report.longrepr, tuple) else report.longrepr
    report.outcome = "failed"
    report.longrepr = f"{_STRICT_ENV}=1 but this was skipped: {reason}"


# Before the first test: no test may open the app's real profiles (profile_guard.py).
profile_guard.install()


@pytest.fixture(autouse=True)
def _no_real_profiles() -> Iterator[None]:
    """Fail a test that touched the app's real ``profiles/`` (``test/profile_guard.py``).

    The guard refuses the access itself; this also fails a test whose code
    swallowed the refusal.

    Yields:
        Control to the test.
    """
    profile_guard.take()
    yield
    touched = profile_guard.take()
    if touched:
        pytest.fail("The test touched the app's real profiles/ (stub the profile loading "
                    "or give it a directory under tmp_path):\n" + "\n".join(touched))


@pytest.hookimpl(hookwrapper=True)
def pytest_runtest_makereport(item: pytest.Item, call: pytest.CallInfo) -> object:
    """Fail skipped tests in strict mode (e.g. "PostgreSQL not reachable").

    Args:
        item: The test item being reported.
        call: Information about the setup, call or teardown phase.

    Yields:
        Control to pytest, which produces the report adjusted afterwards.
    """
    outcome = yield
    _fail_if_strict_skip(outcome.get_result())


@pytest.hookimpl(hookwrapper=True)
def pytest_make_collect_report(collector: pytest.Collector) -> object:
    """Fail modules skipped at import time in strict mode (``importorskip``).

    Args:
        collector: The collector whose report is being made.

    Yields:
        Control to pytest, which produces the report adjusted afterwards.
    """
    outcome = yield
    _fail_if_strict_skip(outcome.get_result())


@pytest.fixture
def make_config(tmp_path_factory: pytest.TempPathFactory) -> Callable[[dict], ConfigManager]:
    """Return a factory of real configs, each on a synthetic config.json of its own.

    Args:
        tmp_path_factory: Where the files go.

    Returns:
        ``make_config({"smtp": {"host": "mail.example"}})`` gives the app's
        config object with these values and the defaults for the rest.
    """
    def make(data: dict) -> ConfigManager:
        path = tmp_path_factory.mktemp("config") / "config.json"
        path.write_text(json.dumps(data), encoding="utf-8")
        return ConfigManager(str(path))

    return make


def pg_server_params() -> dict:
    """Return psycopg2 keyword arguments for the test server, without a dbname.

    Returns:
        ``host``, ``port``, ``user`` and ``password`` from the
        ``LCP_TEST_PG_HOST/PORT/USER/PASSWORD`` environment variables, each
        defaulting to the compose server (127.0.0.1:55432, user postgres,
        empty password).
    """
    params: dict = {
        key: os.environ.get(f"LCP_TEST_PG_{key.upper()}", default)
        for key, default in _PG_DEFAULTS.items()
    }
    params["port"] = int(params["port"])
    return params


def _pg_admin(server: dict, statement: str) -> None:
    """Run one statement on the server's ``postgres`` database in autocommit.

    Args:
        server: Connection parameters from :func:`pg_server_params`.
        statement: The SQL to run, e.g. ``CREATE DATABASE``.
    """
    import psycopg2

    conn = psycopg2.connect(dbname="postgres", connect_timeout=3, **server)
    conn.autocommit = True
    try:
        with conn.cursor() as cur:
            cur.execute(statement)
    finally:
        conn.close()


class _DatabaseFactory:
    """Creates throwaway databases on the test server and drops them all.

    Names are ``lcp_test_<pid>_<hex>``: unique to the process, so dropping
    them ``WITH (FORCE)`` can never end another process's sessions.
    """

    def __init__(self, server: dict) -> None:
        """Remember the server.

        Args:
            server: Connection parameters from the ``pg_server`` fixture.
        """
        self._server = server
        self._names: list[str] = []

    def __call__(self) -> dict:
        """Create an empty database.

        Returns:
            psycopg2 keyword arguments for it, ``dbname`` included.
        """
        name = f"lcp_test_{os.getpid()}_{uuid.uuid4().hex[:8]}"
        _pg_admin(self._server, f"CREATE DATABASE {name}")
        self._names.append(name)
        return {**self._server, "dbname": name}

    def drop_all(self) -> None:
        """Drop every database this factory created."""
        while self._names:
            name = self._names.pop()
            _pg_admin(self._server, f"DROP DATABASE IF EXISTS {name} WITH (FORCE)")


@pytest.fixture(scope="session")
def pg_server() -> dict:
    """Return the test server's connection parameters, or skip without one.

    In strict mode (``LCP_TEST_STRICT=1``) the skip fails the run.

    Returns:
        psycopg2 keyword arguments without a ``dbname``.
    """
    psycopg2 = pytest.importorskip("psycopg2")
    server = pg_server_params()
    try:
        psycopg2.connect(dbname="postgres", connect_timeout=3, **server).close()
    except psycopg2.OperationalError as exc:
        pytest.skip(f"PostgreSQL not reachable (start it with `mise run db-up`): {exc}")
    return server


@pytest.fixture()
def pg_database(pg_server: dict) -> Iterator[Callable[[], dict]]:
    """Yield a factory of empty databases, dropped after the test.

    Args:
        pg_server: The server's connection parameters.

    Yields:
        A callable that creates a database and returns its connection kwargs.
    """
    factory = _DatabaseFactory(pg_server)
    try:
        yield factory
    finally:
        factory.drop_all()


@pytest.fixture(scope="module")
def pg_module_database(pg_server: dict) -> Iterator[Callable[[], dict]]:
    """Like ``pg_database``, but the databases live until the module ends.

    Args:
        pg_server: The server's connection parameters.

    Yields:
        A callable that creates a database and returns its connection kwargs.
    """
    factory = _DatabaseFactory(pg_server)
    try:
        yield factory
    finally:
        factory.drop_all()


@pytest.fixture(scope="module")
def pg_app_params(pg_module_database: Callable[[], dict]) -> dict:
    """Return a module's database with the app's full schema.

    Built the way the app builds a new database: ``database.migrate.upgrade``
    applies the Alembic revisions (``database/schema/baseline.sql`` first).

    Args:
        pg_module_database: The module's database factory.

    Returns:
        psycopg2 keyword arguments for the database.
    """
    from database.migrate import upgrade

    params = pg_module_database()
    upgrade(params)
    return params


@pytest.fixture()
def pg_app_db(pg_app_params: dict) -> Iterator[object]:
    """Yield a connected ``Database`` on the app schema, companies empty.

    ``companies`` and every table referencing it are truncated first, ids
    restart at 1.

    Args:
        pg_app_params: The module's database with the full schema.

    Yields:
        The connected ``Database``; disconnected afterwards.
    """
    from database.connection import Database

    manager = Database(pg_app_params)
    assert manager.connect(quiet=True)
    with manager.conn.cursor() as cur:
        cur.execute("TRUNCATE companies RESTART IDENTITY CASCADE")
    manager.conn.commit()
    try:
        yield manager
    finally:
        manager.disconnect()


#: Emptied before every ``pg_core_db`` test: companies (and with CASCADE every
#: table referencing it), plus the tables that do not reference it.
_CORE_TRUNCATE = (
    "TRUNCATE companies, emails_sent, contact_forms_sent, contact_forms, sent_log, "
    "scheduled_campaigns, scheduled_campaign_companies, scheduled_followups, "
    "discovery_runs, discovery_candidates, site_crawl_cache, app_stats "
    "RESTART IDENTITY CASCADE"
)


def _drop_profile_tables(cursor: object) -> None:
    """Drop every per-profile sent table, so each test starts without any.

    Args:
        cursor: An open psycopg2 cursor.
    """
    cursor.execute(
        "SELECT tablename FROM pg_catalog.pg_tables WHERE schemaname = 'public' "
        r"AND tablename ~ '^(emails_sent|contact_forms_sent)_.+$'"
    )
    for (table,) in cursor.fetchall():
        cursor.execute(f'DROP TABLE "{table}"')


@pytest.fixture()
def pg_core_db(pg_app_params: dict) -> Iterator[object]:
    """Yield a connected ``Database`` on the app schema, every table emptied.

    For the repository tests, which reach a repository as ``db.<domain>``.
    Every per-profile sent table is dropped and the core tables are emptied
    first; ids restart at 1.

    Args:
        pg_app_params: The module's database with the full schema.

    Yields:
        The connected ``database.connection.Database``; disconnected afterwards.
    """
    from database.connection import Database

    db = Database(pg_app_params)
    assert db.connect(quiet=True)
    with db.conn.cursor() as cur:
        _drop_profile_tables(cur)
        cur.execute(_CORE_TRUNCATE)
    db.conn.commit()
    try:
        yield db
    finally:
        db.disconnect()


@pytest.fixture(autouse=True)
def _fresh_send_state(monkeypatch):
    """Keep process-wide send state out of the next test, and DNS off the net.

    Also the process-wide LLM client: each test starts without cooldowns.
    """
    ses_sender.clear_caches()
    mail_domain.clear_cache()
    monkeypatch.setattr(mail_domain, "_make_resolver", lambda: None)
    monkeypatch.setattr(llm_client, "_process_client", None)
    monkeypatch.setattr(llm_client, "_profile_keys", ())
    yield
    ses_sender.clear_caches()
    mail_domain.clear_cache()

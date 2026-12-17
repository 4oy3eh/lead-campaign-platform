"""The UI reaches the database only through controllers.

No repository call is made from ``ui/``; import-linter cannot enforce that,
because ``ui`` may import the lower layers. This
test parses every file under ``ui/`` and fails on

- ``<db>.<repository>`` — any repository of ``database.connection.Database``
  (each ``cached_property`` of the class, discovered by ``inspect``, so a
  new repository is covered without touching this file);
- ``<db>.conn``, ``<db>.transaction(…)``, ``<db>.read(…)``,
  ``<db>.render_sql(…)`` — raw SQL access;
- ``<db>.is_connected()`` / ``<db>.disconnect()`` outside
  ``ui/main_window.py``, which owns the connection's lifecycle;

where ``<db>`` is a name or attribute called ``db``, ``*_db`` or
``*db_manager`` (``self.db``, ``self._db``, ``new_db``, ``db_manager``).
"""

from __future__ import annotations

import ast
import functools
import inspect
from pathlib import Path

import pytest

from database.connection import Database

UI_DIR = Path(__file__).resolve().parent.parent / "ui"

#: Every repository the Database class offers, e.g. companies, sending, stats.
REPOSITORIES = frozenset(
    name
    for name, member in inspect.getmembers(Database)
    if isinstance(member, functools.cached_property)
)
#: Raw SQL entry points: forbidden as attribute (conn) or call (the others).
RAW_ATTRIBUTES = frozenset({"conn"})
RAW_CALLS = frozenset({"transaction", "read", "render_sql"})
#: Connection lifecycle, allowed in the main window only.
LIFECYCLE_CALLS = frozenset({"is_connected", "disconnect"})
LIFECYCLE_OWNER = "main_window.py"


def _is_db_name(node: ast.expr) -> bool:
    """Return True when *node* is a name or attribute that holds a database."""
    if isinstance(node, ast.Name):
        name = node.id
    elif isinstance(node, ast.Attribute):
        name = node.attr
    else:
        return False
    return name == "db" or name.endswith("_db") or name.endswith("db_manager")


def find_violations(source: str, relative_path: str) -> list[str]:
    """Return one ``path:line: reason`` per direct database access in *source*.

    Args:
        source: Python source of one UI file.
        relative_path: Its path relative to ``ui/``, for messages and the
            lifecycle allowlist.

    Returns:
        The violations, empty when the file only goes through controllers.
    """
    tree = ast.parse(source)
    called = {
        id(node.func) for node in ast.walk(tree) if isinstance(node, ast.Call)
    }
    violations = []
    for node in ast.walk(tree):
        if not isinstance(node, ast.Attribute) or not _is_db_name(node.value):
            continue
        attr = node.attr
        if attr in REPOSITORIES:
            reason = f"repository db.{attr}, go through a controller"
        elif attr in RAW_ATTRIBUTES:
            reason = f"raw connection db.{attr}"
        elif attr in RAW_CALLS and id(node) in called:
            reason = f"raw SQL db.{attr}()"
        elif (attr in LIFECYCLE_CALLS and id(node) in called
              and relative_path != LIFECYCLE_OWNER):
            reason = f"connection lifecycle db.{attr}() outside {LIFECYCLE_OWNER}"
        else:
            continue
        violations.append(f"ui/{relative_path}:{node.lineno}: {reason}")
    return violations


def test_repositories_are_discovered() -> None:
    """The inspect-based discovery must see the repositories, or nothing is checked."""
    assert {"companies", "sending", "forms", "stats", "scheduled"} <= REPOSITORIES


def test_ui_reaches_the_database_only_through_controllers() -> None:
    violations = []
    for path in sorted(UI_DIR.rglob("*.py")):
        relative = path.relative_to(UI_DIR).as_posix()
        # utf-8-sig: some files start with a BOM, which ast.parse rejects.
        violations += find_violations(path.read_text(encoding="utf-8-sig"), relative)
    assert not violations, "Direct database access in ui/:\n" + "\n".join(violations)


@pytest.mark.parametrize(
    "source",
    [
        "self.db.sending.count_failed_companies([1])",
        "self._db.companies.get_distinct_values('city', '%', 5)",
        "repo = db_manager.stats",
        "new_db.followups.get_companies_for_followup(3)",
        "cur = self._db.conn.cursor()",
        "with self.db.transaction() as cur: pass",
        "rows = self._db.read('SELECT 1')",
        "sql = db.render_sql('SELECT %s', (1,))",
        "self._db.is_connected()",
    ],
)
def test_the_guard_catches(source: str) -> None:
    assert find_violations(source, "tabs/some_tab.py")


@pytest.mark.parametrize(
    "source",
    [
        "self.db.is_connected()",
        "self.db.disconnect()",
        "self.campaign_controller.db = new_db",
        "self.db_changed.connect(self.refresh)",
        "Database.probe(config)",
        "self.reader.read()",
    ],
)
def test_the_guard_allows_in_the_main_window(source: str) -> None:
    assert find_violations(source, LIFECYCLE_OWNER) == []

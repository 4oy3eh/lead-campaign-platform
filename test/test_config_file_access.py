"""Only ``config_manager`` and the settings backup open config.json.

Everything else reads the typed settings of the app's ``ConfigManager``, or of
a ``ReadOnlyConfig`` in a process of its own. This test parses the app's source
and fails on every other string that is a path to config.json: ``"config.json"``
or ``"data/config.json"``. A sentence that mentions the file is no such path.
"""

from __future__ import annotations

import ast
from pathlib import Path, PureWindowsPath

import pytest

ROOT = Path(__file__).resolve().parent.parent
PACKAGES = ("controllers", "database", "discovery", "enrichment", "shared", "ui",
            "validators", "workers")
ALLOWED = {ROOT / "config_manager.py", ROOT / "shared" / "backup_manager.py"}


def find_violations(source: str) -> list[int]:
    """Return the lines of *source* that name config.json as a file.

    Args:
        source: Python source of one file.

    Returns:
        Line numbers, empty when the file is clean.
    """
    return [
        node.lineno for node in ast.walk(ast.parse(source))
        if isinstance(node, ast.Constant) and isinstance(node.value, str)
        # PureWindowsPath splits at both kinds of slash.
        and PureWindowsPath(node.value).name == "config.json"
    ]


def _violations_in(path: Path) -> list[int]:
    # utf-8-sig: some files start with a BOM, which ast.parse rejects.
    return find_violations(path.read_text(encoding="utf-8-sig"))


def test_only_the_config_manager_and_the_backup_open_config_json() -> None:
    files = [ROOT / "main.py"]
    for package in PACKAGES:
        files += sorted((ROOT / package).rglob("*.py"))
    violations = [f"{path.relative_to(ROOT).as_posix()}:{line}"
                  for path in files if path not in ALLOWED for line in _violations_in(path)]
    assert not violations, "Use the typed settings instead of config.json:\n" + "\n".join(violations)


def test_the_allowed_files_need_their_exception() -> None:
    assert all(_violations_in(path) for path in ALLOWED)


@pytest.mark.parametrize("source", [
    "open('config.json')",
    "path = get_app_data_dir() / 'config.json'",
    "path = f'{folder}/config.json'",
    "path = r'data\\config.json'",
])
def test_the_guard_catches(source: str) -> None:
    assert find_violations(source) == [1]


@pytest.mark.parametrize("source", [
    "raise RuntimeError('No Gemini API key in config.json')",
    "logger.error('Cannot connect: check config.json settings')",
    "'''Reads config.json.'''",
    "path = 'config_template.json'  # not config.json",
])
def test_the_guard_allows(source: str) -> None:
    assert find_violations(source) == []

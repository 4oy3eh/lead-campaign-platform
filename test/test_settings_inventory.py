#!/usr/bin/env python3
"""The guard that keeps config.json from drifting again.

The app once declared settings nothing read, next to keys of features long
removed. Three properties:

  1. Every setting ``AppConfig`` declares is read somewhere in the app, or is
     in UNREAD with the reason. Reading one it does not declare raises
     ``AttributeError``.
  2. ``migrate_config`` is idempotent and loses nothing.
  3. A config that still selects the removed SQLite backend loses
     ``database.type`` / ``sqlite_path`` with a warning, its PostgreSQL
     settings intact.

Run: python -m pytest test/test_settings_inventory.py -v
"""

import ast
import copy
import sys
from collections.abc import Iterator
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).parent.parent))

from config_manager import (  # noqa: E402
    _LEGACY_FILTER_PREFIX,
    _STALE_KEYS,
    migrate_config,
)
from shared.app_config import AppConfig, ConfigSection  # noqa: E402

ROOT = Path(__file__).parent.parent

#: The application itself, without its tooling.
SOURCES = [ROOT / "config_manager.py", ROOT / "main.py"] + [
    path
    for package in ("controllers", "database", "discovery", "enrichment", "shared",
                    "ui", "validators", "workers")
    for path in (ROOT / package).rglob("*.py")
]

#: Sections handed over as a dict, and the module that reads its keys.
READ_AS_DICT = {
    "smtp": "shared/campaign_settings.py",
    "output": "shared/campaign_settings.py",
    "gemini": "workers/gemini_service.py",
    "contact_forms.sender": "shared/profile_manager.py",
    "pdf": "workers/pdf_generator.py",
    "extractor": "enrichment/site_extractor/models.py",
}

#: Declared settings without a reader, by reason.
UNREAD = {
    "mirrored with the profile; replies read profile.json": {
        "smtp.imap_host", "smtp.imap_user", "smtp.imap_password"},
}

#: Every declared setting with its default.
DEFAULTS = AppConfig().model_dump()


# ============================================================================
# 1. No declared setting is dead
# ============================================================================

def _declared(section: ConfigSection, path: str = "") -> Iterator[str]:
    """Yield the path of every setting, ``"smtp.port"``."""
    for name in type(section).model_fields:
        value = getattr(section, name)
        if isinstance(value, ConfigSection):
            yield from _declared(value, f"{path}{name}.")
        else:
            yield path + name


def _attribute_reads(source: str) -> set[str]:
    """Return ``"mail.imap_host"`` for a read of ``<...>.mail.imap_host``."""
    return {
        f"{getattr(node.value, 'attr', getattr(node.value, 'id', ''))}.{node.attr}"
        for node in ast.walk(ast.parse(source))
        if isinstance(node, ast.Attribute) and isinstance(node.ctx, ast.Load)
    }


def _dict_keys(source: str) -> set[str]:
    """Return the string literals and the dataclass fields of a module."""
    nodes = list(ast.walk(ast.parse(source)))
    return {node.value for node in nodes if isinstance(node, ast.Constant)
            and isinstance(node.value, str)} | {
        node.target.id for node in nodes
        if isinstance(node, ast.AnnAssign) and isinstance(node.target, ast.Name)}


def _is_read(setting: str, reads: set[str], keys: dict[str, set[str]]) -> bool:
    """Whether a setting is read as an attribute of its section or by key."""
    section, _, name = setting.rpartition(".")
    owner = section.rpartition(".")[2] or "settings"
    return f"{owner}.{name}" in reads or name in keys.get(section, ())


def test_every_declared_setting_has_a_reader():
    # utf-8-sig: some files start with a BOM, which ast.parse rejects.
    reads = set().union(*(_attribute_reads(path.read_text(encoding="utf-8-sig"))
                          for path in SOURCES))
    keys = {section: _dict_keys((ROOT / module).read_text(encoding="utf-8-sig"))
            for section, module in READ_AS_DICT.items()}
    unread = {setting for setting in _declared(AppConfig())
              if not _is_read(setting, reads, keys)}
    assert unread == set().union(*UNREAD.values()), (
        "left: settings nothing reads (delete them); right: UNREAD entries "
        "that have a reader or are not declared any more"
    )


@pytest.mark.parametrize("source, found", [
    ("host = config.settings.mail.imap_host", True),
    ("mail = config.settings.mail\nhost = mail.imap_host", True),
    ("config.settings.mail.imap_host = host", False),       # a write
    ("host = config.settings.smtp.imap_host", False),       # another section
    ("host = 'mail.imap_host'  # mail.imap_host", False),   # only named
])
def test_only_a_read_of_its_section_is_a_reader(source, found):
    assert "mail.imap_host" in set(_declared(AppConfig()))
    assert _is_read("mail.imap_host", _attribute_reads(source), {}) is found


# ============================================================================
# 2. Migration
# ============================================================================

def _legacy_config():
    """A config in the shape the app wrote before the migration existed."""
    return {
        "database": {"type": "postgres", "postgres_host": "localhost"},
        "campaign": {
            "delay_between_emails": 120,
            "daily_limit": 500,          # stale
            "work_start_hour": 9,        # stale
            "days_before_letter_1": 14,  # stale
        },
        "output": {"pdf_directory": "data/pdfs", "logs_directory": "logs"},
        "contact_forms": {"delay_between_forms": 120, "daily_limit": 300},
        "gemini": {"model": "gemini-3.1-flash-lite", "max_retries": 7, "retry_delay": 45},  # stale
        "email_auto_stop": {"triggered_date": "2026-01-01"},
        "forms_filter": {"plz": ["01067"]},
        "email_filter": {"plz": ["legacy"]},
        "email_filter_aaaa-1111": {"plz": ["10115"]},
        "email_filter_bbbb-2222": {"plz": ["20095"], "require_ceo": True},
        "active_profile": "001 CONMEDIA",
    }


def test_migration_moves_filters_without_touching_their_values():
    cfg = _legacy_config()
    original = copy.deepcopy(cfg)

    assert migrate_config(cfg) is True

    assert not any(k.startswith(_LEGACY_FILTER_PREFIX) for k in cfg)
    assert cfg["email_filters"]["aaaa-1111"] == original["email_filter_aaaa-1111"]
    assert cfg["email_filters"]["bbbb-2222"] == original["email_filter_bbbb-2222"]
    # The bare legacy key stays: SendingTab still reads it as the fallback for
    # a profile that has never saved its own filters.
    assert cfg["email_filter"] == original["email_filter"]


def test_migration_removes_every_stale_key():
    cfg = _legacy_config()
    migrate_config(cfg)
    for path in _STALE_KEYS:
        if len(path) == 1:
            assert path[0] not in cfg, path
        else:
            assert path[1] not in cfg.get(path[0], {}), path


def test_migration_drops_the_database_type():
    cfg = _legacy_config()
    migrate_config(cfg)
    assert "type" not in cfg["database"]
    # and leaves the rest of the section alone
    assert cfg["database"]["postgres_host"] == "localhost"


def test_migration_keeps_every_live_value():
    cfg = _legacy_config()
    migrate_config(cfg)
    assert cfg["campaign"]["delay_between_emails"] == 120
    assert cfg["output"]["pdf_directory"] == "data/pdfs"
    assert cfg["contact_forms"]["delay_between_forms"] == 120
    # gemini.model lives on in the AI entries, built from the keys (none here).
    assert cfg["gemini"] == {}
    assert cfg["active_profile"] == "001 CONMEDIA"


def test_migration_is_idempotent():
    cfg = _legacy_config()
    migrate_config(cfg)
    once = copy.deepcopy(cfg)
    assert migrate_config(cfg) is False
    assert cfg == once


def test_a_clean_config_needs_no_migration():
    assert migrate_config(copy.deepcopy(DEFAULTS)) is False


def test_a_namespaced_value_wins_over_a_legacy_one():
    """A newer run already wrote the namespaced block; it is the live one."""
    cfg = {
        "email_filters": {"aaaa-1111": {"plz": ["new"]}},
        "email_filter_aaaa-1111": {"plz": ["old"]},
    }
    migrate_config(cfg)
    assert cfg["email_filters"]["aaaa-1111"] == {"plz": ["new"]}
    assert "email_filter_aaaa-1111" not in cfg


# ============================================================================
# 3. A config that still selects SQLite
# ============================================================================

@pytest.mark.parametrize("value", ["sqlite", "SQLite", " sqlite ", "sqlite3"])
def test_a_sqlite_config_moves_to_postgres_with_a_warning(value, caplog):
    cfg = {"database": {"type": value, "sqlite_path": "data/companies.db",
                        "postgres_host": "db.example", "postgres_database": "leads"}}
    with caplog.at_level("WARNING", logger="config_manager"):
        assert migrate_config(cfg) is True
    assert cfg["database"] == {"postgres_host": "db.example", "postgres_database": "leads"}
    assert "SQLite" in caplog.text and "db.example" in caplog.text


@pytest.mark.parametrize("value", ["postgres", "postgresql", "PostgreSQL"])
def test_a_postgres_type_is_dropped_silently(value, caplog):
    """Both spellings have been written to real config.json files."""
    cfg = {"database": {"type": value, "postgres_host": "db.example"}}
    with caplog.at_level("WARNING", logger="config_manager"):
        assert migrate_config(cfg) is True
    assert cfg["database"] == {"postgres_host": "db.example"}
    assert caplog.text == ""


def test_the_old_smtp_login_key_is_folded_into_smtp_user():
    cfg = {"smtp": {"username": "postfach@mxmuster.de"}}
    assert migrate_config(cfg) is True
    assert cfg["smtp"] == {"user": "postfach@mxmuster.de"}


def test_a_real_smtp_user_survives_the_legacy_fold():
    """The canonical key wins; the legacy one is dropped, not merged over."""
    cfg = {"smtp": {"user": "real@mxmuster.de", "username": "stale@old.de"}}
    migrate_config(cfg)
    assert cfg["smtp"] == {"user": "real@mxmuster.de"}

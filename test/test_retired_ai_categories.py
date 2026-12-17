"""Retiring the AI-category campaign filters never unrestricts a profile silently.

Covers :mod:`shared.retired_ai_categories` (capture to the side file, then
drop from the config; nothing dropped when the side file cannot be written),
its wiring into :class:`config_manager.ConfigManager`, and the one-time
warning of the main window.
"""
from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace

from config_manager import ConfigManager
from shared.i18n import TranslationManager
from shared.retired_ai_categories import (
    SIDE_FILE,
    restricted_profiles,
    retire_ai_categories,
)


def _old_config() -> dict:
    return {
        "profile_ai_matrix": {"uuid-a": ["IT"], "uuid-b": []},
        "email_filters": {
            "uuid-c": {"plz": ["10115"], "industry_ai_category_tags": ["Handel"]},
            "uuid-d": {"plz": ["20095"], "industry_ai_category_tags": []},
        },
        "email_filter_uuid-e": {"industry_ai_category_tags": ["Bau"]},
        "email_filter": {"industry_ai_category_tags": []},
    }


def test_the_restrictions_reach_the_side_file_before_they_leave_the_config(tmp_path):
    config = _old_config()
    side = tmp_path / SIDE_FILE
    assert retire_ai_categories(config, side) is True
    record = json.loads(side.read_text(encoding="utf-8"))
    assert record["profile_ai_matrix"] == {"uuid-a": ["IT"]}
    assert record["filter_tags"] == {"uuid-c": ["Handel"], "uuid-e": ["Bau"]}
    assert "profile_ai_matrix" not in config
    assert config["email_filters"]["uuid-c"] == {"plz": ["10115"]}
    assert "industry_ai_category_tags" not in config["email_filter_uuid-e"]
    # Idempotent: nothing left to retire.
    assert retire_ai_categories(config, side) is False


def test_nothing_is_dropped_when_the_side_file_cannot_be_written(tmp_path):
    config = _old_config()
    side = tmp_path / "missing-dir" / "sub" / SIDE_FILE
    (tmp_path / "missing-dir").write_text("a file, not a directory", encoding="utf-8")
    assert retire_ai_categories(config, side) is False
    assert config["profile_ai_matrix"]["uuid-a"] == ["IT"]
    assert config["email_filters"]["uuid-c"]["industry_ai_category_tags"] == ["Handel"]


def test_empty_leftovers_are_dropped_without_a_record(tmp_path):
    config = {"profile_ai_matrix": {}, "email_filters": {"u": {"industry_ai_category_tags": []}}}
    side = tmp_path / SIDE_FILE
    assert retire_ai_categories(config, side) is True
    assert not side.exists() and config == {"email_filters": {"u": {}}}


def test_restricted_profiles_names_matrix_tags_and_the_global_fallback(tmp_path):
    side = tmp_path / SIDE_FILE
    config = _old_config()
    config["email_filter"] = {"industry_ai_category_tags": ["Gastro"]}
    retire_ai_categories(config, side)
    profiles = [("A", "uuid-a"), ("B", "uuid-b"), ("C", "uuid-c"), ("D", "uuid-d"),
                ("E", "uuid-e"), ("New", "uuid-new")]
    # uuid-b and uuid-new never saved their own filters: they used the global state.
    assert restricted_profiles(side, profiles) == ["A", "B", "C", "E", "New"]
    assert restricted_profiles(tmp_path / "none.json", profiles) == []


def test_config_manager_retires_on_load_and_keeps_the_rest(tmp_path):
    path = tmp_path / "config.json"
    path.write_text(json.dumps(_old_config()), encoding="utf-8")
    manager = ConfigManager(str(path))
    assert manager.retired_ai_file() == tmp_path / SIDE_FILE
    assert manager.retired_ai_file().is_file()
    on_disk = json.loads(path.read_text(encoding="utf-8"))
    assert "profile_ai_matrix" not in on_disk
    assert on_disk["email_filters"]["uuid-c"]["plz"] == ["10115"]
    assert on_disk["wz"]["retired_ai_warning_shown"] is False


def test_the_warning_is_shown_once_and_names_the_profiles(tmp_path, monkeypatch):
    from ui import main_window

    path = tmp_path / "config.json"
    path.write_text(json.dumps(_old_config()), encoding="utf-8")
    config = ConfigManager(str(path))
    shown: list[str] = []
    monkeypatch.setattr(main_window.QMessageBox, "warning",
                        lambda _parent, _title, body: shown.append(body))
    window = SimpleNamespace(
        config=config,
        i18n=TranslationManager(str(Path(__file__).parents[1] / "translations")),
        _wz_ctrl=SimpleNamespace(profiles=lambda: [("Alpha", "uuid-a"), ("Delta", "uuid-d")]))
    main_window.MainWindow._warn_retired_ai_categories(window)
    main_window.MainWindow._warn_retired_ai_categories(window)
    assert len(shown) == 1 and "• Alpha" in shown[0] and "Delta" not in shown[0]
    assert ConfigManager(str(path)).settings.wz.retired_ai_warning_shown is True

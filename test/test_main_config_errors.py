"""main.py tells the user what is wrong with config.json, without its values.

Also: a second start meets the single-instance guard under the product name.
"""

from __future__ import annotations

import importlib
import json
import logging
import os
import sys
from pathlib import Path
from unittest.mock import MagicMock

import pytest

import shared.paths
from shared.i18n import get_i18n

pytest.importorskip("PyQt6.QtWidgets")


@pytest.fixture
def main(tmp_path: Path, monkeypatch):
    """main.py imported with its logs in tmp_path; dialogs land in ``main.shown``."""
    monkeypatch.setattr(shared.paths, "get_app_data_dir", lambda: tmp_path)
    monkeypatch.delitem(sys.modules, "main", raising=False)
    root, language = logging.getLogger(), get_i18n().get_language()
    handlers, level = root.handlers[:], root.level
    module = importlib.import_module("main")
    module.shown = []
    for kind in ("critical", "warning"):
        monkeypatch.setattr(
            module.QMessageBox, kind,
            lambda _parent, title, text, kind=kind: module.shown.append((kind, title, text)),
        )
    yield module
    for handler in [h for h in root.handlers if h not in handlers]:
        root.removeHandler(handler)
        handler.close()
    root.setLevel(level)
    get_i18n().set_language(language)
    sys.modules.pop("main", None)


def test_broken_json_names_file_line_copy_and_backups(main, tmp_path):
    path = tmp_path / "config.json"
    path.write_text('{"smtp":\n{"password": "relay-pw",,', encoding="utf-8")
    assert main._load_config(path) is None
    [(kind, _title, text)] = main.shown
    [copy] = tmp_path.glob("config.json.corrupt-*")
    assert kind == "critical"
    assert all(str(part) in text for part in (path, copy, tmp_path / "backups", "2"))
    assert "relay-pw" not in text and "{" not in text


def test_a_wrong_type_is_named(main, tmp_path):
    path = tmp_path / "config.json"
    path.write_text('{"smtp": {"port": "relay-pw"}}', encoding="utf-8")
    assert main._load_config(path) is None
    [(kind, _title, text)] = main.shown
    assert kind == "critical" and "smtp.port" in text
    assert "relay-pw" not in text and "{" not in text


@pytest.mark.parametrize("profile", [
    None, "x", 5, ["x"], {"smtp": "x"}, {"smtp": 5}, {"smtp": ["x"]}, {"id": ["x"]}, {"id": {"x": 1}}])
def test_a_damaged_profile_does_not_stop_the_start(main, tmp_path, make_config, profile):
    if isinstance(profile, dict):
        profile = {"id": "a", **profile}
    for name in ("a", "b"):
        path = tmp_path / "profiles" / name / "profile.json"
        path.parent.mkdir(parents=True)
        path.write_text(json.dumps(profile), encoding="utf-8")
    assert "Host" in main._delivery_problem(make_config({"active_profile": "a"}))
    main._get_or_create_profile_id(tmp_path / "profiles" / "a")
    main._fix_duplicate_profile_ids(tmp_path / "profiles")
    assert json.loads((tmp_path / "profiles/a/profile.json").read_text("utf-8")) == profile


def test_a_locked_file_is_not_called_damaged(main, tmp_path):
    path = tmp_path / "config.json"
    path.mkdir()  # reading a directory raises OSError
    assert main._load_config(path) is None
    assert "backups" not in main.shown[0][2]


def test_running_on_the_backup_shows_a_warning(main, tmp_path):
    path = tmp_path / "config.json"
    path.write_text("{broken", encoding="utf-8")
    (tmp_path / "config.json.bak").write_text(json.dumps({"ui": {"language": "de"}}), "utf-8")
    assert main._load_config(path).settings.ui.language == "de"
    [(kind, title, _text)] = main.shown
    assert kind == "warning" and title.startswith("Einstellungen")


@pytest.mark.parametrize("content", [None, "{}"])
def test_a_missing_or_good_file_shows_nothing(main, tmp_path, content):
    path = tmp_path / "config.json"
    if content is not None:
        path.write_text(content, encoding="utf-8")
    assert main._load_config(path).is_first_run()
    assert main.shown == []


def test_a_second_start_meets_the_single_instance_guard(main, monkeypatch):
    from PyQt6 import QtCore

    # main() sets this default; monkeypatch puts the environment back.
    monkeypatch.setenv("QT_QPA_PLATFORM_PLUGIN_PATH",
                       os.environ.get("QT_QPA_PLATFORM_PLUGIN_PATH", ""))
    application = MagicMock()
    monkeypatch.setattr(main, "QApplication", MagicMock(return_value=application))
    memory = MagicMock()
    memory.create.return_value = False  # another instance holds the segment
    shared_memory = MagicMock(return_value=memory)
    monkeypatch.setattr(QtCore, "QSharedMemory", shared_memory)
    monkeypatch.setattr(main.QMessageBox, "information",
                        lambda _parent, title, text: main.shown.append(("information", title, text)))

    assert main.main() == 0
    application.setApplicationName.assert_called_once_with("Lead Campaign Platform")
    shared_memory.assert_called_once_with("LeadCampaignPlatform_SingleInstance_v1")
    [(kind, title, _text)] = main.shown
    assert (kind, title) == ("information", "Lead Campaign Platform")

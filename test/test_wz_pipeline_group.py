#!/usr/bin/env python3
"""The WZ 2025 group of the AI Enricher tab: filter in, budget kept, texts.

No database, no Gemini: the service controller is replaced.
"""
from __future__ import annotations

import json
import os
import sys
from pathlib import Path

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import pytest  # noqa: E402
from PyQt6.QtWidgets import QApplication, QMessageBox  # noqa: E402

_app = QApplication.instance() or QApplication(sys.argv)

from config_manager import ConfigManager  # noqa: E402
from ui.widgets.wz_pipeline_group import WZPipelineGroup, describe_service  # noqa: E402
from ui.widgets.wz_service_status import indicator_text  # noqa: E402

APP_DIR = Path(__file__).resolve().parents[1]

FILTER = {"countries": ["DE"], "industries": [], "sources": ["overture"],
          "plz": ["10115", "20095"]}


class FakeController:
    def __init__(self) -> None:
        self.calls = []

    def start(self, selection, budget, profile):
        self.calls.append(("start", selection, budget, profile))

    def stop(self):
        self.calls.append(("stop",))

    def set_db(self, db):
        pass

    def last_run_key(self, service):
        return (service or {}).get("test_last_key")

    def resume(self):
        self.calls.append(("resume",))


@pytest.fixture
def config(tmp_path):
    return ConfigManager(str(tmp_path / "config.json"))


@pytest.fixture
def group(config):
    config.settings.wz.budget_usd = 12.5
    widget = WZPipelineGroup(None, config, lambda: dict(FILTER))
    widget._controller = FakeController()
    return widget


def test_the_budget_and_profile_come_back_from_the_config(group):
    assert group._budget.value() == 12.5
    assert group._profile.currentData() == "standard"
    assert group._start_btn.isEnabled() and not group._stop_btn.isEnabled()


def test_start_takes_the_shared_filter_profile_and_budget(group, monkeypatch):
    monkeypatch.setattr(QMessageBox, "question",
                        lambda *a, **k: QMessageBox.StandardButton.Yes)
    group._budget.setValue(30.0)
    group._profile.setCurrentIndex(group._profile.findData("short"))

    group._on_start()

    (_, selection, budget, profile), = group._controller.calls
    assert (selection.scope, selection.countries, selection.sources,
            selection.plz) == ("all_sites", ("DE",), ("overture",),
                               ("10115", "20095"))
    assert (budget, profile) == (30.0, "short")
    saved = ConfigManager(group._config.config_file).settings.wz
    assert (saved.budget_usd, saved.judge_profile) == (30.0, "short")


def test_start_says_when_the_classifier_differs_from_the_last_run(group, monkeypatch):
    from enrichment.wz_classifier import pipeline

    bodies: list[str] = []
    monkeypatch.setattr(QMessageBox, "question", lambda _parent, _title, body, *_a:
                        bodies.append(body) or QMessageBox.StandardButton.No)
    monkeypatch.setattr(pipeline, "app_run_key", lambda _config, profile: f"key-{profile}")
    group._service = {"state": "finished", "test_last_key": "key-standard"}
    group._on_start()
    group._profile.setCurrentIndex(group._profile.findData("short"))
    group._on_start()
    group._service = None
    group._on_start()
    note = "Only websites that are not classified yet"
    assert [note in body for body in bodies] == [False, True, False]


def test_the_controller_reads_the_last_run_key_from_the_snapshot(monkeypatch):
    from types import SimpleNamespace

    from controllers import wz_service_controller
    from controllers.wz_service_controller import WZServiceController

    monkeypatch.setattr(wz_service_controller, "WzStore", lambda db: db)
    db = SimpleNamespace(list_wz_runs=lambda: [{"id": 7, "config_key": "abc"}])
    controller = WZServiceController(db, launcher=lambda *_a: None)
    assert controller.last_run_key({"snapshot": {"run_id": 7}}) == "abc"
    assert controller.last_run_key({"snapshot": {"run_id": 8}}) is None
    assert controller.last_run_key({"snapshot": None}) is None
    assert controller.last_run_key(None) is None


def test_no_start_without_confirmation(group, monkeypatch):
    monkeypatch.setattr(QMessageBox, "question",
                        lambda *a, **k: QMessageBox.StandardButton.No)
    group._on_start()
    assert group._controller.calls == []


def test_a_running_service_locks_start_and_the_profile(group):
    group._on_state({"state": "running", "desired": "run", "alive": True,
                     "spent_usd": 3.0, "budget_usd": 30.0, "companies_updated": 1200,
                     "snapshot": {"phase": "crawl", "crawled": 5000}})
    assert not group._start_btn.isEnabled() and not group._profile.isEnabled()
    assert group._stop_btn.isEnabled()
    assert "1,200" in group._status.text() and "5,000" in group._status.text()
    group._on_stop()
    assert group._controller.calls == [("stop",)]
    group._on_state({"state": "stopping", "desired": "stop", "alive": True})
    assert not group._stop_btn.isEnabled() and not group._start_btn.isEnabled()
    group._on_state({"state": "stopped", "desired": "stop", "alive": False,
                     "heartbeat_age_s": 999})
    assert group._start_btn.isEnabled() and group._profile.isEnabled()


def test_a_dead_service_shows_as_interrupted_with_its_error():
    text = describe_service({"state": "running", "desired": "run", "alive": False,
                             "heartbeat_age_s": 4000, "last_error": "boom"})
    assert text.splitlines()[0].startswith("Interrupted") and "boom" in text
    assert indicator_text({"state": "running", "alive": True,
                           "companies_updated": 5}).endswith("5 companies filled")


@pytest.mark.parametrize("language", ["en", "de"])
def test_every_translation_fills_its_placeholders(language):
    texts = json.loads((APP_DIR / "translations" / f"{language}.json")
                       .read_text(encoding="utf-8-sig"))["enrichment"]
    counters = {"phase": "crawl", "crawled": 1200, "crawled_ok": 900,
                "junk_sites": 3, "judge_submitted": 800, "back": 700,
                "contacts_read": 400, "companies_updated": 350,
                "spent_usd": 1.5, "reserved_usd": 0.25, "tier": 2}
    assert "1,200" in texts["wz_status"].format(**counters)
    assert "Tier 2" in texts["wz_status"].format(**counters)
    texts["wz_confirm_body"].format(selection="scope all_sites", model="m",
                                    budget=5.0)
    texts["wz_crawling"].format(done=1, total=2)
    texts["wz_service_state"].format(state="x", spent=1.0, budget=2.0, companies=3)
    texts["wz_indicator"].format(state="x", companies=3)
    texts["wz_resume_body"].format(companies=3, spent=1.0, budget=2.0)
    texts["wz_continue_body"].format(spent=1.0, budget=2.0, companies=3)
    texts["wz_continue_option"].format(spent=1.0, budget=2.0)
    texts["wz_new_budget_note"].format(spent=1.0)
    assert texts["wz_classifier_changed"]
    for state in ("starting", "running", "stopping", "restarting", "stopped",
                  "finished", "failed", "interrupted"):
        assert texts[f"wz_state_{state}"]


def test_the_status_bar_offers_to_resume_once(monkeypatch):
    from ui.widgets import wz_service_status
    from ui.widgets.wz_service_status import WZServiceStatus

    calls, asked = [], []

    class Controller:
        def __init__(self, db):
            pass

        def resume(self):
            calls.append("resume")

        def stop(self):
            calls.append("stop")

    monkeypatch.setattr(wz_service_status, "WZServiceController", Controller)
    monkeypatch.setattr(QMessageBox, "question",
                        lambda *a, **k: asked.append(1) or QMessageBox.StandardButton.Yes)
    label = WZServiceStatus(lambda: None, None)
    dead = {"state": "running", "desired": "run", "alive": False,
            "heartbeat_age_s": 7200, "companies_updated": 10}
    label._on_state(dead)
    label._on_state(dead)
    assert calls == ["resume"] and len(asked) == 1
    assert "Interrupted" in label.text()
    label._on_state(None)
    assert label.isHidden()


def test_the_main_window_reloads_campaign_data_as_the_analysis_fills(config, monkeypatch):
    from types import SimpleNamespace

    from ui import main_window

    clock = iter([0.0, 60.0, 120.0, 180.0, 3000.0])
    monkeypatch.setattr(main_window.time, "monotonic", lambda: next(clock))
    reloads = []
    config.settings.wz.refresh_after_companies = 100
    config.settings.wz.refresh_minutes = 30
    window = SimpleNamespace(
        _wz_refreshed_at=None, _engine_loader=None,
        config=config,
        _refresh_filter_engine_after_enrichment=lambda: reloads.append(1))
    on_state = main_window.MainWindow._on_wz_state

    on_state(window, {"companies_updated": 1000})   # baseline: the snapshot has it
    on_state(window, {"companies_updated": 1050})   # 50 new after 1 min: wait
    assert reloads == []
    on_state(window, {"companies_updated": 1100})   # 100 new: reload
    assert reloads == [1] and window._wz_refreshed_at[0] == 1100
    on_state(window, {"companies_updated": 1101})   # 1 new after 1 min: wait
    on_state(window, {"companies_updated": 1101})   # 1 new after 48 min: reload
    assert reloads == [1, 1]


# =========================================================================
# Start after Stop: continue the request or start a new one, never silently
# =========================================================================

STOPPED = {"state": "stopped", "desired": "stop", "alive": False, "heartbeat_age_s": 999,
           "spent_usd": 3.0, "budget_usd": 30.0, "companies_updated": 40}


def test_which_requests_count_as_unfinished():
    from controllers.wz_service_controller import unfinished_request

    assert unfinished_request(STOPPED)
    assert unfinished_request({**STOPPED, "state": "failed"})
    assert unfinished_request({**STOPPED, "state": "running"})  # interrupted
    assert not unfinished_request({**STOPPED, "state": "finished"})
    assert not unfinished_request({**STOPPED, "state": "idle"})
    assert not unfinished_request({**STOPPED, "state": "running", "alive": True})
    assert not unfinished_request(None)


@pytest.mark.parametrize("choice, expected", [
    ("continue", [("resume",)]),
    ("cancel", []),
])
def test_start_after_stop_asks_first(group, monkeypatch, choice, expected):
    asked = []
    monkeypatch.setattr(group, "_ask_continue", lambda service: asked.append(service) or choice)
    group._on_state(dict(STOPPED))
    group._on_start()
    assert asked and group._controller.calls == expected


def test_a_new_request_after_stop_says_the_budget_starts_again(group, monkeypatch):
    bodies = []
    monkeypatch.setattr(group, "_ask_continue", lambda service: "new")
    monkeypatch.setattr(QMessageBox, "question", lambda _parent, _title, body, *_a:
                        bodies.append(body) or QMessageBox.StandardButton.Yes)
    group._on_state(dict(STOPPED))
    group._on_start()
    assert group._controller.calls[0][0] == "start"
    assert "$0.00" in bodies[0] and "$3.00" in bodies[0]


def test_the_question_shows_the_spending_and_when_it_cannot_continue():
    from ui.widgets.wz_pipeline_group import continue_question

    text = continue_question(STOPPED)
    assert "$3.00 of $30.00" in text and "Continue it" in text and "$0.00" in text
    spent = continue_question({**STOPPED, "spent_usd": 30.0})
    assert "cannot be continued" in spent and "Continue it:" not in spent


def test_the_note_no_longer_promises_that_start_continues(group):
    assert "continue where it was" not in group._note.text()
    assert "$0" in group._note.text()


# =========================================================================
# Errors and stop reasons reach the user translated
# =========================================================================

def _language_texts(language: str) -> dict:
    return json.loads((APP_DIR / "translations" / f"{language}.json")
                      .read_text(encoding="utf-8-sig"))["enrichment"]


def test_known_start_errors_are_translated_and_others_shown_as_they_are():
    from controllers.wz_service_controller import WZServiceBusy
    from enrichment.wz_classifier.service import ServiceNeedsSource
    from ui.widgets.wz_pipeline_group import service_error_text

    texts = _language_texts("en")
    assert service_error_text(WZServiceBusy("x")) == texts["wz_err_still_running"]
    assert service_error_text(ServiceNeedsSource("x")) == texts["wz_err_needs_source"]
    assert service_error_text(OSError("disk gone")) == "disk gone"


def test_known_stop_reasons_are_translated_and_others_shown_as_they_are():
    from enrichment.wz_classifier.service import (
        REASON_BUDGET_SPENT,
        REASON_CRAWL_INTERRUPTED,
        REASON_JOBS_HELD,
        REASON_REQUEST_BUDGET_SPENT,
    )
    from ui.widgets.wz_pipeline_group import reason_text

    texts = _language_texts("en")
    assert reason_text(REASON_REQUEST_BUDGET_SPENT) == texts["wz_reason_budget_spent"]
    assert reason_text(REASON_BUDGET_SPENT) == texts["wz_reason_budget_spent"]
    assert reason_text(REASON_CRAWL_INTERRUPTED) == texts["wz_state_interrupted"]
    assert reason_text(REASON_JOBS_HELD.format(n=12)) == \
        texts["wz_reason_jobs_held"].format(n=12)
    assert reason_text("ConnectionError: boom") == "ConnectionError: boom"
    line = describe_service({"state": "stopped", "desired": "stop", "alive": False,
                             "heartbeat_age_s": 999,
                             "last_error": REASON_REQUEST_BUDGET_SPENT})
    assert texts["wz_reason_budget_spent"] in line


@pytest.mark.parametrize("language", ["en", "de"])
def test_the_error_texts_exist_in_every_language(language):
    texts = _language_texts(language)
    for key in ("wz_err_still_running", "wz_err_needs_source", "wz_reason_budget_spent"):
        assert texts[key]
    assert "12" in texts["wz_reason_jobs_held"].format(n=12)


def test_a_frozen_build_cannot_launch_the_service(monkeypatch):
    from enrichment.wz_classifier import service

    monkeypatch.setattr(service.sys, "frozen", True, raising=False)
    with pytest.raises(service.ServiceNeedsSource):
        service.launch()


def test_start_failures_show_the_translated_text(group, monkeypatch):
    from controllers.wz_service_controller import WZServiceBusy

    shown = []
    monkeypatch.setattr(QMessageBox, "question",
                        lambda *a, **k: QMessageBox.StandardButton.Yes)
    monkeypatch.setattr(QMessageBox, "warning", lambda _p, _t, text: shown.append(text))

    def busy(*_a):
        raise WZServiceBusy("the WZ analysis is still running: stop it first")

    group._controller.start = busy
    group._on_start()
    assert shown == [_language_texts("en")["wz_err_still_running"]]

#!/usr/bin/env python3
"""The WZ analysis service and the app's controller of it.

No database and no Gemini: the service row lives in a fake, and the pipeline is
a function that reports progress and waits for its stop event.
"""
from __future__ import annotations

import os
import sys
import threading
import time
from types import SimpleNamespace

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import pytest  # noqa: E402

from controllers.wz_service_controller import (  # noqa: E402
    WZServiceController,
    offer_resume,
    service_alive,
)
from enrichment.wz_classifier.selection import WZSelection  # noqa: E402
from enrichment.wz_classifier.service import (  # noqa: E402
    Service,
    code_fingerprint,
    selection_from_json,
    selection_to_json,
)

SELECTION = WZSelection(countries=("DE",), plz=("10115",))


@pytest.fixture(autouse=True)
def _fakes_are_their_own_store(monkeypatch):
    """The fake databases here implement the ``WzStore`` methods themselves."""
    from controllers import wz_service_controller
    from enrichment.wz_classifier import service

    for module in (wz_service_controller, service):
        monkeypatch.setattr(module, "WzStore", lambda db: db)


class FakeDB:
    """The wz_service row, shared by every 'connection' of one test."""

    def __init__(self, row: dict | None, lock_free: bool = True,
                 schema_current: bool = True) -> None:
        self.row = row
        self.lock_free = lock_free
        self.schema_current = schema_current
        self.reports: list[dict] = []
        self.lock = threading.Lock()

    def connection(self):
        return FakeConnection(self)


class FakeConnection:
    def __init__(self, shared: FakeDB) -> None:
        self.shared = shared
        self.closed = False

    def try_lock_wz_service(self) -> bool:
        return self.shared.lock_free

    def wz_tables_exist(self, with_added_columns: bool = False) -> bool:
        return self.shared.schema_current

    def get_wz_service(self):
        with self.shared.lock:
            return None if self.shared.row is None else dict(self.shared.row)

    def report_wz_service(self, heartbeat: bool = True, **fields) -> None:
        with self.shared.lock:
            self.shared.reports.append(fields)
            self.shared.row.update(fields)

    def set_wz_service_desired(self, desired: str) -> None:
        with self.shared.lock:
            self.shared.row["desired"] = desired

    def disconnect(self) -> None:
        self.closed = True


def _row(**changes) -> dict:
    return {"desired": "run", "selection": selection_to_json(SELECTION),
            "budget_usd": 20.0, "spent_usd": 5.0, "companies_updated": 100,
            "judge_profile": "short", "state": "stopped", **changes}


def _summary(status: str, reason: str = "", spent: float = 2.0, companies: int = 30):
    snapshot = {"phase": "done", "spent_usd": spent, "companies_updated": companies,
                "status": status}
    return SimpleNamespace(status=status, reason=reason, snapshot=lambda: snapshot)


def _service(fake: FakeDB, run, **kwargs) -> Service:
    defaults = dict(launch_fn=lambda *a: pytest.fail("restarted"),
                    fingerprint=lambda app_dir: "same", heartbeat=0.01)
    return Service(SimpleNamespace(), None, open_db=fake.connection, run=run,
                   **{**defaults, **kwargs})


def _waiting_run(calls: list):
    """A pipeline that reports one tick and runs until it is told to stop."""
    def run(config, db, selection, budget, profile, stop, progress, host):
        calls.append((selection, budget, profile))
        progress({"pipeline": {"phase": "crawl", "spent_usd": 1.0,
                               "companies_updated": 7}})
        assert stop.wait(5), "never asked to stop"
        return _summary("stopped", "interrupted", spent=1.5, companies=9)
    return run


def test_nothing_runs_until_the_app_asks():
    fake = FakeDB(_row(desired="stop"))
    assert _service(fake, lambda *a: pytest.fail("ran")).run() == 0
    assert fake.reports == []


def test_a_second_service_exits_at_once():
    fake = FakeDB(_row(), lock_free=False)
    assert _service(fake, lambda *a: pytest.fail("ran")).run() == 0


def test_a_finished_request_counts_on_from_earlier_processes():
    calls = []

    def run(config, db, selection, budget, profile, stop, progress, host):
        calls.append((selection, budget, profile))
        return _summary("completed")

    fake = FakeDB(_row())
    assert _service(fake, run).run() == 0
    (selection, budget, profile), = calls
    assert (selection, budget, profile) == (SELECTION, 15.0, "short")  # 20 - 5 spent
    assert fake.row["state"] == "finished" and fake.row["desired"] == "stop"
    assert (fake.row["spent_usd"], fake.row["companies_updated"]) == (7.0, 130)


def test_the_app_stops_it_through_the_row():
    calls = []
    fake = FakeDB(_row())
    service = _service(fake, _waiting_run(calls))
    worker = threading.Thread(target=service.run)
    worker.start()
    deadline = time.time() + 5
    while not calls and time.time() < deadline:
        time.sleep(0.01)
    with fake.lock:
        fake.row["desired"] = "stop"
    worker.join(5)
    assert not worker.is_alive()
    assert fake.row["state"] == "stopped" and fake.row["last_error"] is None
    assert any(r.get("state") == "running" for r in fake.reports)  # heartbeats
    assert fake.row["companies_updated"] == 109


def test_new_code_on_disk_stops_it_and_starts_a_fresh_copy():
    prints = iter(["old"] + ["new"] * 1000)
    launched = []
    fake = FakeDB(_row())
    service = _service(fake, _waiting_run([]), fingerprint=lambda app_dir: next(prints),
                       launch_fn=lambda *a: launched.append(a) or 4242)
    assert service.run() == 0
    assert len(launched) == 1
    assert fake.row["desired"] == "run"  # the fresh copy continues the request


def test_a_spent_budget_ends_the_request_without_running():
    fake = FakeDB(_row(spent_usd=20.0))
    assert _service(fake, lambda *a: pytest.fail("ran")).run() == 0
    assert fake.row["desired"] == "stop" and "budget" in fake.row["last_error"]


def test_a_pipeline_that_spends_the_budget_ends_the_request():
    fake = FakeDB(_row())
    run = lambda *a: _summary("stopped", "the budget is spent", spent=15.0)  # noqa: E731
    assert _service(fake, run).run() == 0
    assert fake.row["desired"] == "stop" and fake.row["state"] == "stopped"


def test_a_failure_is_reported_and_the_request_stays_asked_for():
    def run(*args):
        raise RuntimeError("Gemini key rejected")

    fake = FakeDB(_row())
    assert _service(fake, run).run() == 1
    assert fake.row["state"] == "failed" and "key rejected" in fake.row["last_error"]
    assert fake.row["desired"] == "run"  # the app offers to resume it


def test_an_outdated_schema_is_the_reason_and_nothing_runs():
    from enrichment.wz_classifier.batch import SCHEMA_OUTDATED

    fake = FakeDB(_row(), schema_current=False)
    assert _service(fake, lambda *a: pytest.fail("ran on an old schema")).run() == 1
    assert fake.row["state"] == "failed"
    assert fake.row["last_error"] == SCHEMA_OUTDATED
    assert fake.row["desired"] == "run"  # resumable once the app migrated it


def test_main_opens_the_database_without_refusing_an_old_schema(tmp_path, monkeypatch):
    # The service must reach the wz_service row to report the reason, so the
    # command line's SystemExit on old WZ tables is not for it.
    from enrichment.wz_classifier import batch, service

    path = tmp_path / "config.json"
    _write_config(path, LEGACY_CONFIG)
    opened = []
    monkeypatch.setattr(service, "_setup_logging", lambda _app_dir: None)
    monkeypatch.setattr(service, "_set_console_title", lambda: None)
    monkeypatch.setattr(batch, "open_database",
                        lambda config, *args, **kwargs: opened.append(kwargs))
    monkeypatch.setattr(service.Service, "run", lambda self: self._open_db() or 0)

    assert service.main(["--config", str(path)]) == 0
    assert opened == [{"refuse_outdated": False}]


def test_the_selection_survives_json():
    assert selection_from_json(selection_to_json(SELECTION)) == SELECTION
    sample = WZSelection(websites=("a.de", "b.de"))
    assert selection_from_json(selection_to_json(sample)) == sample


def test_the_code_fingerprint_follows_the_files(tmp_path):
    (tmp_path / "enrichment").mkdir()
    module = tmp_path / "enrichment" / "x.py"
    module.write_text("a = 1\n")
    first = code_fingerprint(tmp_path)
    assert code_fingerprint(tmp_path) == first
    module.write_text("a = 22\n")
    assert code_fingerprint(tmp_path) != first


# =========================================================================
# The app's controller
# =========================================================================

def test_alive_means_the_lock_or_a_recent_heartbeat():
    assert not service_alive(None)
    assert service_alive({"alive": True, "heartbeat_age_s": 900})
    assert service_alive({"alive": False, "heartbeat_age_s": 20})
    assert not service_alive({"alive": False, "heartbeat_age_s": 900})
    assert not service_alive({"alive": False, "heartbeat_age_s": None})
    # Its last heartbeat is fresh, but it reported its end: a new start may go.
    assert not service_alive({"alive": False, "heartbeat_age_s": 20, "state": "finished"})
    assert service_alive({"alive": True, "heartbeat_age_s": 20, "state": "finished"})


def test_resume_is_offered_for_an_asked_run_without_a_process():
    assert offer_resume({"desired": "run", "alive": False, "heartbeat_age_s": 3600})
    assert not offer_resume({"desired": "run", "alive": True})
    assert not offer_resume({"desired": "stop", "alive": False})
    assert not offer_resume(None)


class ControllerDB:
    def __init__(self, service: dict | None) -> None:
        self.service = service
        self.calls: list = []

    def get_wz_service(self):
        return self.service

    def request_wz_service(self, selection, budget, profile):
        self.calls.append(("request", selection, budget, profile))

    def set_wz_service_desired(self, desired):
        self.calls.append(("desired", desired))


def test_start_writes_the_request_and_launches_the_service():
    db = ControllerDB(None)
    launched = []
    controller = WZServiceController(db, launcher=lambda *a: launched.append(a) or 7)
    assert controller.start(SELECTION, 30.0, "standard") == 7
    assert db.calls == [("request", selection_to_json(SELECTION), 30.0, "standard")]
    assert len(launched) == 1


def test_start_refuses_while_a_service_runs():
    db = ControllerDB({"alive": True})
    controller = WZServiceController(db, launcher=lambda *a: pytest.fail("launched"))
    with pytest.raises(RuntimeError, match="still running"):
        controller.start(SELECTION, 30.0, "standard")
    assert db.calls == []


def test_resume_launches_only_when_nothing_runs():
    launched = []
    WZServiceController(ControllerDB({"alive": True}),
                        launcher=lambda *a: launched.append(a)).resume()
    assert launched == []
    db = ControllerDB({"alive": False, "heartbeat_age_s": 3600})
    WZServiceController(db, launcher=lambda *a: launched.append(a)).resume()
    assert db.calls == [("desired", "run")] and len(launched) == 1


def test_stop_only_asks():
    db = ControllerDB({"alive": True})
    WZServiceController(db, launcher=lambda *a: pytest.fail("launched")).stop()
    assert db.calls == [("desired", "stop")]


def test_campaign_data_reloads_after_enough_new_companies_or_time():
    from controllers.wz_service_controller import should_refresh

    assert should_refresh(10_000, 1, False, 10_000, 30)        # enough new companies
    assert should_refresh(5, 31, False, 10_000, 30)            # some, and time passed
    assert not should_refresh(5, 10, False, 10_000, 30)        # some, too soon
    assert not should_refresh(0, 600, False, 10_000, 30)       # nothing new
    assert not should_refresh(50_000, 600, True, 10_000, 30)   # busy: next time


# =========================================================================
# The service reads config.json and never rewrites it
# =========================================================================

#: Keys ConfigManager would migrate or drop on load (and then save the file).
LEGACY_CONFIG = {
    "database": {"type": "PostgreSQL", "postgres_host": "db.local"},
    "gemini": {"api_key": "k"},
    "email_filter_aaaa": {"plz": ["10115"]},
    "profile_ai_matrix": {"aaaa": ["IT"]},
    "campaign": {"daily_limit": 500},
}


def _write_config(path, data) -> bytes:
    import json

    path.write_text(json.dumps(data), encoding="utf-8")
    return path.read_bytes()


def test_main_reads_the_config_without_touching_it(tmp_path, monkeypatch):
    from config_manager import ReadOnlyConfig
    from enrichment.wz_classifier import service

    path = tmp_path / "config.json"
    before = _write_config(path, LEGACY_CONFIG)
    seen = []
    monkeypatch.setattr(service, "_setup_logging", lambda _app_dir: None)
    monkeypatch.setattr(service, "_set_console_title", lambda: None)
    monkeypatch.setattr(service.Service, "run", lambda self: seen.append(self.config) or 0)

    assert service.main(["--config", str(path)]) == 0

    assert isinstance(seen[0], ReadOnlyConfig)
    assert seen[0].settings.database.postgres_host == "db.local"
    assert path.read_bytes() == before
    assert sorted(p.name for p in tmp_path.iterdir()) == ["config.json"]


@pytest.mark.parametrize("damaged", [None, "{broken", '{"gemini": []}'])
def test_a_damaged_config_is_read_from_its_backup_or_stops_the_service(
        tmp_path, monkeypatch, damaged):
    from config_manager import ReadOnlyConfig
    from enrichment.wz_classifier import service

    monkeypatch.setattr(service, "_setup_logging", lambda _app_dir: None)
    monkeypatch.setattr(service, "_set_console_title", lambda: None)
    path = tmp_path / "config.json"
    if damaged is not None:
        path.write_text(damaged, encoding="utf-8")
    with pytest.raises(SystemExit, match=r"config\.json"):
        service.main(["--config", str(path)])
    _write_config(tmp_path / "config.json.bak", LEGACY_CONFIG)
    before = {p.name: p.read_bytes() for p in tmp_path.iterdir()}
    assert [e.api_key for e in ReadOnlyConfig(path).settings.llm.entries] == ["k"]
    assert {p.name: p.read_bytes() for p in tmp_path.iterdir()} == before  # nothing written


def test_the_app_settings_work_from_the_read_only_config(tmp_path):
    from config_manager import ReadOnlyConfig
    from enrichment.wz_classifier.pipeline import (
        app_contacts_settings,
        app_judge_settings,
        app_pipeline_options,
    )

    path = tmp_path / "config.json"
    _write_config(path, LEGACY_CONFIG)  # no "wz" section: the defaults apply
    config = ReadOnlyConfig(path)
    assert app_judge_settings(config).mode == "batch"
    options = app_pipeline_options(config, SELECTION, 5.0)
    assert options.skip_classified and options.budget_usd == 5.0
    assert app_contacts_settings(config).mode == "batch"


# =========================================================================
# Restart only on settled code; a restart never looks like a dead request
# =========================================================================

def test_a_restart_waits_until_the_code_has_settled():
    # git reset --hard writes file by file: two different fingerprints in a
    # row are not a restart yet, the same one twice is.
    prints = iter(["old", "half-1", "half-2", "half-3", "new", "new"] + ["new"] * 100)
    seen, launched = [], []

    def fingerprint(_app_dir):
        value = next(prints)
        seen.append(value)
        return value

    fake = FakeDB(_row())
    service = _service(fake, _waiting_run([]), fingerprint=fingerprint,
                       launch_fn=lambda *a: launched.append(a) or 4242)
    assert service.run() == 0
    assert launched and seen[:6] == ["old", "half-1", "half-2", "half-3", "new", "new"]
    assert len(seen) == 6  # restarted at the second "new", not before
    assert fake.row["state"] == "restarting" and fake.row["desired"] == "run"
    assert any(r.get("state") == "restarting" for r in fake.reports)


def test_a_restart_the_app_cancelled_ends_stopped():
    prints = iter(["old"] + ["new"] * 1000)
    fake = FakeDB(_row())

    def run(config, db, selection, budget, profile, stop, progress, host):
        assert stop.wait(5)
        with fake.lock:
            fake.row["desired"] = "stop"  # the app asked to stop meanwhile
        return _summary("stopped", "interrupted")

    service = _service(fake, run, fingerprint=lambda _d: next(prints))
    assert service.run() == 0  # no restart (launch_fn would fail the test)
    assert fake.row["state"] == "stopped"


def test_a_fresh_copy_with_nothing_to_do_clears_the_restarting_state():
    fake = FakeDB(_row(state="restarting", desired="stop"))
    assert _service(fake, lambda *a: pytest.fail("ran")).run() == 0
    assert fake.row["state"] == "stopped"


def test_a_restarting_service_with_a_fresh_heartbeat_is_alive_and_not_resumed():
    restarting = {"state": "restarting", "desired": "run", "alive": False,
                  "heartbeat_age_s": 20}
    assert service_alive(restarting) and not offer_resume(restarting)
    stale = {**restarting, "heartbeat_age_s": 400}
    assert not service_alive(stale) and offer_resume(stale)


def test_the_ui_shows_a_run_without_a_process_as_interrupted():
    from controllers.wz_service_controller import display_state

    gone = {"alive": False, "heartbeat_age_s": 999}
    assert display_state({**gone, "state": "stopped", "desired": "run"}) == "interrupted"
    assert display_state({**gone, "state": "restarting", "desired": "run"}) == "interrupted"
    assert display_state({**gone, "state": "stopped", "desired": "stop"}) == "stopped"
    assert display_state({**gone, "state": "failed", "desired": "run"}) == "failed"
    assert display_state({**gone, "state": "finished", "desired": "stop"}) == "finished"
    assert display_state({"state": "restarting", "alive": False, "heartbeat_age_s": 5,
                          "desired": "run"}) == "restarting"
    assert display_state(None) == "idle"

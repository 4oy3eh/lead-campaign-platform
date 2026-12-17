"""Settings refuses to switch the database while a background job runs.

A campaign, a follow-up, an enrichment, an export, the WZ analysis or any
other job works on the database it started with; switching underneath it
would split its writes across two databases. ``MainWindow._running_jobs``
names what runs; ``SettingsTab.save_and_reconnect_database`` neither saves nor
reconnects while that list is not empty. Stand-ins carry only what is read.
"""

from __future__ import annotations

import time
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

pytest.importorskip("PyQt6.QtWidgets")

from shared.i18n import get_i18n, tr  # noqa: E402 - after the importorskip
from shared.i18n_keys import K  # noqa: E402
from ui import main_window  # noqa: E402
from ui.enrichment_window import EnrichmentWindow  # noqa: E402
from ui.main_window import MainWindow  # noqa: E402
from ui.tabs import settings_tab  # noqa: E402
from ui.tabs.email_import_tab import EmailImportTab  # noqa: E402
from ui.tabs.enrichment_tab import EnrichmentTab  # noqa: E402
from ui.tabs.followup_tab import FollowupTab  # noqa: E402
from ui.tabs.scheduled_campaigns_tab import ScheduledCampaignsTab  # noqa: E402
from ui.tabs.settings_tab import SettingsTab  # noqa: E402
from ui.widgets import wz_service_status  # noqa: E402
from ui.widgets.wz_service_status import WZServiceStatus  # noqa: E402

RUNNING = SimpleNamespace(isRunning=lambda: True)
STOPPED = SimpleNamespace(isRunning=lambda: False)


@pytest.fixture()
def idle() -> MagicMock:
    """A stand-in MainWindow where nothing runs."""
    window = MagicMock()
    window.campaign_registry.has_active_sessions.return_value = False
    window.campaign_launcher.is_preparing.return_value = False
    window._followup_workers = {}
    window._reply_watch_worker = None
    window.followup_tab.is_busy.return_value = False
    window.scheduled_campaigns_tab.is_exporting.return_value = False
    window._wz_loader.is_loading.return_value = False
    window._wz_status.is_service_alive.return_value = False
    window._enrichment_window = None
    return window


def test_nothing_runs(idle) -> None:
    assert MainWindow._running_jobs(idle) == []


@pytest.mark.parametrize(("name", "start"), [
    ("campaign", lambda w: setattr(w.campaign_registry.has_active_sessions,
                                   "return_value", True)),
    ("campaign", lambda w: setattr(w.campaign_launcher.is_preparing, "return_value", True)),
    ("scheduled followup", lambda w: setattr(w, "_followup_workers", {7: object()})),
    ("reply watch", lambda w: setattr(w, "_reply_watch_worker", RUNNING)),
    ("followup tab", lambda w: setattr(w.followup_tab.is_busy, "return_value", True)),
    ("export", lambda w: setattr(w.scheduled_campaigns_tab.is_exporting, "return_value", True)),
    ("WZ codes read", lambda w: setattr(w._wz_loader.is_loading, "return_value", True)),
    ("WZ analysis", lambda w: setattr(w._wz_status.is_service_alive, "return_value", True)),
    ("DB tools", lambda w: setattr(w, "_enrichment_window",
                                   SimpleNamespace(is_busy=lambda: True))),
])
def test_each_job_is_seen(idle, name: str, start) -> None:
    start(idle)
    assert MainWindow._running_jobs(idle) == [name]


def test_a_finished_reply_watch_and_a_closed_db_tools_window_do_not_count(idle) -> None:
    idle._reply_watch_worker = STOPPED
    idle._enrichment_window = SimpleNamespace(is_busy=lambda: False)
    assert MainWindow._running_jobs(idle) == []


# --------------------------------------------------------------------------- #
# The WZ analysis counts only while its last read is recent and says so
# --------------------------------------------------------------------------- #


@pytest.fixture()
def status() -> MagicMock:
    """A stand-in WZ status widget that has asked its resume question already."""
    widget = MagicMock()
    widget._asked_resume = True
    widget._alive = False
    widget._read_at = None
    return widget


def test_no_read_yet_means_not_running(status) -> None:
    assert WZServiceStatus.is_service_alive(status) is False


def test_a_running_analysis_counts(status) -> None:
    WZServiceStatus._on_state(status, {"state": "running", "alive": True})
    assert WZServiceStatus.is_service_alive(status) is True


@pytest.mark.parametrize("result", [None, {"state": "idle"}, {"state": None}])
def test_a_failed_or_idle_read_ends_it(status, result) -> None:
    """The database went away while the analysis ran: no lock for ever."""
    WZServiceStatus._on_state(status, {"state": "running", "alive": True})
    WZServiceStatus._on_state(status, result)
    assert WZServiceStatus.is_service_alive(status) is False


def test_no_database_ends_it(status) -> None:
    WZServiceStatus._on_state(status, {"state": "running", "alive": True})
    status._db_provider.return_value = None
    WZServiceStatus.refresh(status)
    assert WZServiceStatus.is_service_alive(status) is False


def test_an_old_read_does_not_count(status, monkeypatch) -> None:
    """Reads stopped arriving (the read itself raised): the last row is stale."""
    WZServiceStatus._on_state(status, {"state": "running", "alive": True})
    later = time.monotonic() + wz_service_status.STALE_MS / 1000 + 1
    monkeypatch.setattr(wz_service_status.time, "monotonic", lambda: later)
    assert WZServiceStatus.is_service_alive(status) is False


# --------------------------------------------------------------------------- #
# The tabs say whether they run something
# --------------------------------------------------------------------------- #


def test_the_followup_tab_is_busy_while_a_send_or_mailbox_read_runs() -> None:
    assert not FollowupTab.is_busy(SimpleNamespace(followup_worker=None, imap_worker=None))
    assert FollowupTab.is_busy(SimpleNamespace(followup_worker=RUNNING, imap_worker=None))
    assert FollowupTab.is_busy(SimpleNamespace(followup_worker=None, imap_worker=RUNNING))
    assert not FollowupTab.is_busy(SimpleNamespace(followup_worker=STOPPED, imap_worker=None))


def test_the_scheduled_tab_is_exporting_while_its_export_runs() -> None:
    assert not ScheduledCampaignsTab.is_exporting(SimpleNamespace(_export_worker=None))
    assert ScheduledCampaignsTab.is_exporting(SimpleNamespace(_export_worker=RUNNING))


def test_the_db_tools_window_is_busy_while_any_of_its_tabs_runs() -> None:
    def window(enrich=False, email=False, discovery=False, osm=None):
        return SimpleNamespace(
            tab=SimpleNamespace(is_busy=lambda: enrich),
            email_tab=SimpleNamespace(is_busy=lambda: email),
            discovery_tab=SimpleNamespace(is_busy=lambda: discovery),
            _worker_osm=osm)

    assert not EnrichmentWindow.is_busy(window())
    assert EnrichmentWindow.is_busy(window(enrich=True))
    assert EnrichmentWindow.is_busy(window(email=True))
    assert EnrichmentWindow.is_busy(window(discovery=True))
    assert EnrichmentWindow.is_busy(window(osm=RUNNING))
    assert not EnrichmentWindow.is_busy(window(osm=STOPPED))
    no_email = window()
    no_email.email_tab = None
    assert not EnrichmentWindow.is_busy(no_email)


def test_the_enrichment_and_import_tabs_are_busy_while_their_worker_runs() -> None:
    assert not EnrichmentTab.is_busy(SimpleNamespace(_active_worker=None))
    assert EnrichmentTab.is_busy(SimpleNamespace(_active_worker=RUNNING))
    assert not EnrichmentTab.is_busy(SimpleNamespace(_active_worker=STOPPED))
    assert not EmailImportTab.is_busy(SimpleNamespace(_worker=None))
    assert EmailImportTab.is_busy(SimpleNamespace(_worker=object()))


# --------------------------------------------------------------------------- #
# Settings: save and reconnect
# --------------------------------------------------------------------------- #


@pytest.fixture()
def tab(monkeypatch: pytest.MonkeyPatch) -> SimpleNamespace:
    """A stand-in Settings tab; records saves, reconnects and dialogs."""
    seen = SimpleNamespace(saved=[], warnings=[])
    monkeypatch.setattr(settings_tab, "save_settings",
                        lambda widget, config: seen.saved.append(config) or True)
    box = MagicMock()
    box.warning.side_effect = lambda parent, title, text: seen.warnings.append((title, text))
    monkeypatch.setattr(settings_tab, "QMessageBox", box)
    stub = MagicMock()
    stub.i18n = get_i18n()
    stub._pg_form_config.return_value = {
        "host": "db.example", "port": 5432, "database": "leads", "user": "u", "password": "p"}
    seen.stub = stub
    return seen


def test_a_reconnect_is_refused_while_a_job_runs(tab) -> None:
    tab.stub._running_jobs.return_value = ["campaign"]

    SettingsTab.save_and_reconnect_database(tab.stub)

    assert tab.saved == []
    tab.stub.database_reconnect_requested.emit.assert_not_called()
    assert tab.warnings == [(tr(K.common.warning), tr(K.settings.db_switch_blocked))]


def test_a_reconnect_goes_ahead_when_nothing_runs(tab) -> None:
    tab.stub._running_jobs.return_value = []

    SettingsTab.save_and_reconnect_database(tab.stub)

    assert len(tab.saved) == 1
    tab.stub.database_reconnect_requested.emit.assert_called_once()
    assert tab.warnings == []


def test_the_main_window_hands_the_settings_tab_its_check() -> None:
    """Wired in MainWindow.__init__ (by name, so a rename fails here)."""
    source = main_window.__file__
    with open(source, encoding="utf-8-sig") as handle:
        assert "settings_tab.set_running_jobs_check(self._running_jobs)" in handle.read()


def test_the_lock_text_word_for_word() -> None:
    i18n = get_i18n()
    language = i18n.get_language()
    try:
        i18n.set_language("de")
        assert tr(K.settings.db_switch_blocked) == (
            "Die Datenbank kann nicht gewechselt werden, solange eine Kampagne, eine "
            "Anreicherung oder ein anderer Auftrag läuft. Bitte warten, bis er fertig "
            "ist, oder ihn stoppen.")
    finally:
        i18n.set_language(language)

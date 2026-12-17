"""The followup brake and Test Mode are read live, never from a copy.

Every test builds the reader first (tab, scheduler, running worker), then flips
the real checkbox in the Settings tab and looks at the next send. In between,
the things that rewrite whole config sections happen: another profile is
applied, settings are saved. The last part checks that no sender mails for a
profile it cannot read, with the text or the link of another one, or without
the signature.

The config, the profiles and the mailboxes are synthetic; nothing is sent.
"""

from __future__ import annotations

import os
import smtplib
import threading
from collections.abc import Callable, Iterator
from datetime import date
from pathlib import Path
from types import SimpleNamespace

import pytest
from PyQt6 import QtCore, QtWidgets

from config_manager import ConfigManager
from controllers.campaign_scheduler_service import CampaignSchedulerService
from database.profile_tables import table_name
from shared.campaign_run_config import CampaignRunConfig, build_campaign_run_config
from shared.i18n_keys import K
from shared.profile_manager import ProfileManager, ProfileStore, ProfileUnreadable
from test.repo_helpers import add_company, query

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
_APP = QtWidgets.QApplication.instance() or QtWidgets.QApplication([])

TEST_ADDRESS = "test@sender.example"
PROFILES = ("Firma A", "Firma B")


class _Db:
    """The followup rows and their status; every write is accepted."""

    def __init__(self) -> None:
        self.sending = self.followups = self.scheduled = self.forms = self

    def is_connected(self) -> bool:
        return False

    def get_companies_for_followup_by_ids(self, ids: list[int], profile_name: str) -> list[dict]:
        return _companies(ids)

    def get_pending_emails(self, profile_name: str) -> list[dict]:
        return []

    def get_email_status(self, email_sent_id: int, profile_name: str) -> str:
        return "sent_1"

    def mark_followup_sent(self, **_fields: object) -> bool:
        return True


def _companies(ids: list[int]) -> list[dict]:
    return [{"email_sent_id": i, "company_id": i, "company_name": f"Kunde {i}",
             "email": f"kunde{i}@customer.example", "smtp_message_id": f"<{i}@sender.example>",
             "ceo_name": "", "days_passed": 8, "sent_at": None, "pdf_count": 0} for i in ids]


@pytest.fixture
def app(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[SimpleNamespace]:
    """Config, profiles and the tabs, wired as MainWindow wires them."""
    import shared.mail_sender as mail_sender
    import shared.profile_manager as pm_mod
    import ui.main_window as main_window
    import ui.tabs.followup_tab as followup_tab
    import workers.followup_scheduled_worker as scheduled_worker
    import workers.followup_worker as manual_worker
    import workers.email_worker as email_worker
    from shared import (
        attachment_library, campaign_run_config, paths, profile_files, signature_builder)
    from ui.tabs.campaigns_tab import CampaignsTab
    from ui.tabs.settings_tab import SettingsTab
    from workers import template_loader

    for module in (paths, pm_mod, template_loader, attachment_library, signature_builder,
                   campaign_run_config, email_worker, main_window):
        monkeypatch.setattr(module, "get_app_data_dir", lambda: tmp_path)
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(profile_files, "_RETRY_SECONDS", 0)

    config = ConfigManager(str(tmp_path / "config.json"))
    config.settings.test_mode.enabled = False
    config.settings.test_mode.test_email = TEST_ADDRESS
    profiles = ProfileManager(config, template_loader.TemplateLoader(),
                              store=ProfileStore(tmp_path / "profiles"))
    for name in PROFILES:
        profiles.create_profile(name)
        profiles.save_smtp(name, {"host": "mail.example", "from_email": "we@sender.example"},
                           {"delay_between_emails": 0})
    profiles.apply_profile(PROFILES[0])

    outbox: list[str] = []
    texts: list[str] = []
    after_mail: list[Callable[[], None]] = []

    def deliver(_smtp: dict, msg: object, **_kwargs: object) -> None:
        outbox.append(msg["To"])
        texts.append(" ".join(part.get_payload(decode=True).decode("utf-8")
                              for part in msg.walk() if part.get_content_maintype() == "text"))
        if after_mail:
            after_mail.pop(0)()

    monkeypatch.setattr(mail_sender, "send_with_backoff", deliver)
    for module in (scheduled_worker, manual_worker):
        monkeypatch.setattr(module.WorkerBase, "open_dedicated_db",
                            staticmethod(lambda db: (db, None)))
    monkeypatch.setattr(manual_worker.FollowupSendWorker, "_check_replies", lambda self: None)
    monkeypatch.setattr(manual_worker.FollowupSendWorker, "start", lambda self: self.run())
    monkeypatch.setattr(followup_tab, "wait_and_release", lambda _worker: None)
    yes = QtWidgets.QMessageBox.StandardButton.Yes
    for dialog in ("question", "warning", "critical", "information"):
        monkeypatch.setattr(QtWidgets.QMessageBox, dialog, staticmethod(lambda *a, **k: yes))

    database = _Db()
    campaigns = CampaignsTab(database, config, config.get_smtp_config(),
                             {**config.get_campaign_settings(), "delay_between_emails": 0},
                             str(tmp_path / "pdfs"),
                             profile_name=profiles.get_profile_id(PROFILES[0]))
    campaigns.followup_tab.mailbox = object()
    settings = SettingsTab(config)
    yield SimpleNamespace(config=config, profiles=profiles, db=database, outbox=outbox, texts=texts,
                          after_mail=after_mail, campaigns=campaigns, settings=settings)
    settings.close()
    campaigns.close()


def _press_send(app: SimpleNamespace) -> list[str]:
    """Tick one firm in the Followup tab, press Send; the recipients mailed."""
    tab = app.campaigns.followup_tab
    tab.companies_data = _companies([1])
    tab._populate_table(tab.companies_data)
    tab._on_select_all()
    app.outbox.clear()
    tab.on_send_selected()
    return list(app.outbox)


def _manual_followup(app: SimpleNamespace, email_sent_ids: list[int]) -> QtCore.QThread:
    """The worker the Followup tab starts for the active profile."""
    from workers.followup_worker import FollowupSendWorker

    return FollowupSendWorker(
        companies=_companies(email_sent_ids), smtp_config=app.config.get_smtp_config(),
        campaign_settings={"delay_between_emails": 0}, config=app.config, db_manager=app.db,
        pdf_dir=str(app.profiles.profiles_dir.parent / "pdfs"))


def _scheduled_followup(app: SimpleNamespace, email_sent_ids: list[int]) -> QtCore.QThread:
    """The worker MainWindow starts for a due followup of the first profile."""
    from workers.followup_scheduled_worker import FollowupScheduledWorker

    return FollowupScheduledWorker(
        followup_id=1, campaign_id=None, profile_name=PROFILES[0],
        profile_id=app.profiles.get_profile_id(PROFILES[0]),
        config=app.config, db=app.db, email_sent_ids=email_sent_ids, delay_seconds=0)


@pytest.mark.parametrize("key, value", [
    ("port", None), ("port", "x"), ("port", 10**12), ("host", {}), ("from_name", [])])
def test_a_manual_followup_needs_an_undamaged_login(app, key, value):
    """The app config holds a default in its place, which a campaign would not use."""
    assert _press_send(app) == ["kunde1@customer.example"]
    app.profiles.save_smtp(PROFILES[0], {key: value}, {})
    app.profiles.apply_profile(PROFILES[0])
    app.campaigns.followup_tab.smtp_config = app.config.get_smtp_config()
    assert _press_send(app) == []

    # Amazon SES uses the sender address, not the login.
    app.config.settings.delivery.backend = "ses_api"
    app.campaigns.followup_tab.smtp_config = app.config.get_smtp_config()
    assert _press_send(app) == ([] if key == "from_name" else ["kunde1@customer.example"])


#: What may happen between flipping a switch and the next send.
EVENTS = {
    "nothing": lambda app: None,
    "profile applied": lambda app: app.profiles.apply_profile(PROFILES[1]),
    "settings saved": lambda app: (app.campaigns.email_tab._on_save_settings(),
                                   app.settings.save_and_reconnect_database()),
}
each_event = pytest.mark.parametrize("event", EVENTS.values(), ids=EVENTS.keys())


# --------------------------------------------------------------------------- #
# The followup brake
# --------------------------------------------------------------------------- #

@each_event
def test_the_brake_reaches_the_send_button(app, event):
    brake = app.settings.followup_send_checkbox
    for allowed in (False, True, False):
        event(app)
        brake.setChecked(allowed)
        event(app)
        assert _press_send(app) == (["kunde1@customer.example"] if allowed else [])


@each_event
def test_the_brake_reaches_the_scheduler_and_the_start_of_a_due_followup(app, event):
    from ui.main_window import MainWindow

    window = SimpleNamespace(config=app.config)
    window.followup_sending_enabled = lambda: MainWindow.followup_sending_enabled(window)
    pending = [{"id": 7}]
    queue = SimpleNamespace(get_due=lambda: list(pending), hold_over_to_next_day=pending.clear,
                            detect_missed_followups=lambda active_ids=None: [])
    campaigns = SimpleNamespace(detect_missed_campaigns=lambda *a, **k: [],
                                get_pending_and_running=lambda *a, **k: [])
    service = CampaignSchedulerService(campaigns, followup_controller=queue,
                                       followups_enabled=window.followup_sending_enabled)
    due: list[int] = []
    service.followup_due.connect(due.append)

    started: list[int] = []
    released: list[int] = []
    window._followup_workers = {}
    window._scheduler_service = SimpleNamespace(unregister_followup_running=released.append)

    class _Started(Exception):
        """The brake was passed: the window goes on to look at the profile."""

    def look_at_profile(profile_id: str, _name: str) -> None:
        started.append(profile_id)
        raise _Started

    window._followup_reply_problem = look_at_profile
    window.followup_ctrl = SimpleNamespace(
        get_by_id=lambda fid: {"id": fid, "campaign_id": None, "profile_id": fid,
                               "profile_name": ""})

    event(app)
    app.settings.followup_send_checkbox.setChecked(False)
    event(app)
    service._poll()
    MainWindow._on_followup_due(window, 7)
    assert (due, started, released) == ([], [], [7])

    pending.append({"id": 7})  # the next day, when the held followup is due again
    app.settings.followup_send_checkbox.setChecked(True)
    event(app)
    service._poll()
    with pytest.raises(_Started):
        MainWindow._on_followup_due(window, 7)
    assert (due, started) == ([7], [7])


def _remember_sent(app: SimpleNamespace) -> None:
    """The database as a resumed run sees it: a sent followup is no longer due."""
    done: set[int] = set()

    def mark_followup_sent(email_sent_id: int, **_fields: object) -> bool:
        done.add(email_sent_id)
        return True

    def open_rows(ids: list[int], profile_name: str = "") -> list[dict]:
        return _companies([i for i in ids if i not in done])

    app.db.mark_followup_sent = mark_followup_sent
    app.db.get_email_status = lambda i, profile_name: "sent_2" if i in done else "sent_1"
    app.db.get_companies_for_followup_by_ids = open_rows
    app.db.get_companies_for_followup = lambda *_args, **_kwargs: open_rows([1, 2, 3])


def _scheduled_followups(
    app: SimpleNamespace,
) -> tuple[Callable[[], None], list[dict], list[str]]:
    """Starts the followup of three firms, how it was filed, the warnings shown."""
    from ui.main_window import MainWindow

    _remember_sent(app)
    profile_id = app.profiles.get_profile_id(PROFILES[0])
    filed: list[dict] = []
    warnings: list[str] = []
    window = SimpleNamespace(
        _followup_session_pids={}, _followup_workers={}, i18n=app.settings.i18n,
        followup_ctrl=SimpleNamespace(mark_failed=lambda fid, **fields: filed.append(fields),
                                      mark_completed=lambda fid, **f: filed.append(f)),
        _scheduler_service=SimpleNamespace(unregister_followup_running=lambda fid: None),
        scheduled_campaigns_tab=SimpleNamespace(refresh=lambda: None),
        _warn_nonmodal=lambda _title, text: warnings.append(text))

    def run() -> None:
        worker = window._followup_workers[1] = _scheduled_followup(app, [1, 2, 3])
        worker.profile_id = profile_id  # as stored, also after a rename
        worker.finished_stats.connect(
            lambda *stats: MainWindow._on_followup_worker_finished(window, *stats))
        worker.run()

    return run, filed, warnings


def test_the_brake_stops_a_running_scheduled_followup(app):
    """It is filed like one stopped by hand: Reschedule sends the rest, once."""
    run, filed, warnings = _scheduled_followups(app)
    app.after_mail.append(lambda: app.settings.followup_send_checkbox.setChecked(False))
    run()
    assert app.outbox == ["kunde1@customer.example"]
    assert filed == [{"sent": 1, "failed": 0,
                      "reason": "follow-up sending was switched off — Reschedule sends the rest"}]
    assert len(warnings) == 1 and PROFILES[0] in warnings[0]

    app.settings.followup_send_checkbox.setChecked(True)
    run()
    assert app.outbox == [f"kunde{i}@customer.example" for i in (1, 2, 3)]
    assert filed[1:] == [{"sent": 2, "failed": 0}] and len(warnings) == 1


def test_the_brake_stops_a_running_manual_followup(app, monkeypatch):
    """The user is told, and the list offers the firms that got no mail."""
    _remember_sent(app)
    tab = app.campaigns.followup_tab
    warnings: list[str] = []
    monkeypatch.setattr(QtWidgets.QMessageBox, "warning",
                        staticmethod(lambda _parent, _title, text: warnings.append(text)))

    def send_all() -> None:
        tab.on_refresh_list()
        tab._on_select_all()
        tab.on_send_selected()

    app.after_mail.append(lambda: app.settings.followup_send_checkbox.setChecked(False))
    send_all()
    assert app.outbox == ["kunde1@customer.example"]
    assert warnings == [tab.i18n.t(K.followup.stopped_text, profile=tab.profile_name,
                                   sent=1, failed=0)]
    assert [row["email_sent_id"] for row in tab.companies_data] == [2, 3]

    app.settings.followup_send_checkbox.setChecked(True)
    send_all()
    assert app.outbox == [f"kunde{i}@customer.example" for i in (1, 2, 3)]


def test_a_run_stopped_after_a_profile_switch_names_its_own_profile(app, monkeypatch):
    """The message spoke of the list, which belongs to the other profile by then."""
    tab = app.campaigns.followup_tab
    tab.profile_display_name = PROFILES[0]
    warnings: list[str] = []
    monkeypatch.setattr(QtWidgets.QMessageBox, "warning",
                        staticmethod(lambda _parent, _title, text: warnings.append(text)))

    def switch_profile_and_brake() -> None:
        tab.reset_for_profile()
        tab.profile_name = tab.profile_display_name = PROFILES[1]
        app.settings.followup_send_checkbox.setChecked(False)

    _remember_sent(app)
    app.after_mail.append(switch_profile_and_brake)
    _tab_run(app, 0)
    assert len(warnings) == 1 and PROFILES[0] in warnings[0]
    assert tab.companies_data == []


def test_a_manual_run_ends_before_the_next_one_starts(app, monkeypatch):
    """Select all offered Send again; the first run to end then crashed the app."""
    from workers.followup_worker import FollowupSendWorker

    tab = app.campaigns.followup_tab
    runs: list[QtCore.QThread] = []
    monkeypatch.setattr(FollowupSendWorker, "start", lambda self: runs.append(self))
    _press_send(app)
    tab._on_select_all()
    assert not tab.send_btn.isEnabled() and not tab.schedule_btn.isEnabled()
    tab.on_send_selected()
    assert len(runs) == 1

    runs[0].run()
    assert app.outbox == ["kunde1@customer.example"]
    _press_send(app)
    assert len(runs) == 2


@pytest.mark.parametrize("make_worker", [_manual_followup, _scheduled_followup])
def test_the_brake_ends_the_wait_between_two_mails(app, monkeypatch, make_worker):
    """It does not wait for the next mail to be due."""
    import time

    _remember_sent(app)
    worker = make_worker(app, [1, 2])
    worker.settings = {**getattr(worker, "settings", {}), "delay_between_emails": 120}
    worker.delay_seconds_override = 120
    brake = app.settings.followup_send_checkbox
    waited: list[float] = []

    def sleep(seconds: float) -> None:
        waited.append(seconds)
        brake.setChecked(len(waited) != 3)

    monkeypatch.setattr(time, "sleep", sleep)
    worker.run()
    assert app.outbox == ["kunde1@customer.example"]
    assert len(waited) == 3 and worker.stopped_by_brake


def _tab_run(app: SimpleNamespace, _campaign_id: int) -> None:
    tab = app.campaigns.followup_tab
    tab.on_refresh_list()
    tab._on_select_all()
    tab.on_send_selected()


def _scheduled_run(app: SimpleNamespace, campaign_id: int) -> None:
    worker = _scheduled_followup(app, None)
    worker.campaign_id = campaign_id
    worker.run()


def _scheduled_selection_run(app: SimpleNamespace, _campaign_id: int) -> None:
    _scheduled_followup(app, [1, 2, 3, 4]).run()


@pytest.fixture(params=[_tab_run, _scheduled_run, _scheduled_selection_run])
def followup_run(
    app: SimpleNamespace, pg_core_db: object, monkeypatch: pytest.MonkeyPatch,
    request: pytest.FixtureRequest
) -> Callable[[], None]:
    """Starts a followup run for three firms; the first was mailed in two campaigns."""
    import workers.followup_scheduled_worker as scheduled_worker

    profile_id = app.profiles.get_profile_id(PROFILES[0])
    pg_core_db.profile_tables.ensure_profile_tables(profile_id)
    ids = [add_company(pg_core_db, email=f"kunde{i}@customer.example") for i in (1, 2, 3)]
    for company_id in (1, *ids):
        pg_core_db.sending.mark_email_sent(
            company_id, f"kunde{company_id}@customer.example", "Firma", "sent_1",
            smtp_message_id="<m@sender.example>", pdf_count=0, profile_name=profile_id)
    query(pg_core_db, f"UPDATE {table_name('emails_sent', profile_id)} "
                      "SET sent_at = NOW() - INTERVAL '30 days'")
    campaign_id = pg_core_db.scheduled.create_scheduled_campaign(
        profile_id, PROFILES[0], "K", "2026-12-04", "00:00", "23:59")
    pg_core_db.scheduled.add_companies_to_scheduled_campaign(campaign_id, ids)
    for company_id in ids:
        pg_core_db.scheduled.update_scheduled_company_status(campaign_id, company_id, "sent")

    tab = app.campaigns.followup_tab
    app.db = tab.db = tab.campaign_controller.db = pg_core_db
    monkeypatch.setattr(scheduled_worker.FollowupScheduledWorker, "_run_imap_check",
                        lambda *_args: None)
    return lambda: request.param(app, campaign_id)


def test_a_firm_with_two_open_mails_gets_one_followup(app, followup_run):
    """A stopped and resumed run used to write to it again, "Select all" even at once."""
    for _ in range(3):
        app.after_mail.append(lambda: app.settings.followup_send_checkbox.setChecked(False))
        followup_run()
        app.settings.followup_send_checkbox.setChecked(True)
    app.after_mail.clear()
    followup_run()
    assert sorted(app.outbox) == [f"kunde{i}@customer.example" for i in (1, 2, 3)]


@pytest.mark.parametrize("current", ["", "c@customer.example", "a@customer.example"])
@pytest.mark.parametrize("stopped", [False, True], ids=["one run", "resumed"])
def test_a_firm_mailed_at_two_addresses_gets_one_followup(
    app, followup_run, current, stopped
):
    emails = table_name("emails_sent", app.profiles.get_profile_id(PROFILES[0]))
    for row_id, address in ((1, "a@customer.example"), (2, "b@customer.example")):
        query(app.db, f"UPDATE {emails} SET recipient_email = %s WHERE id = %s",
              (address, row_id))
    query(app.db, "UPDATE companies SET email = %s WHERE id = 1", (current,))
    app.campaigns.followup_tab.table.sortByColumn(  # b before a
        2, QtCore.Qt.SortOrder.DescendingOrder)

    for _ in range(3 * stopped):
        app.after_mail.append(lambda: app.settings.followup_send_checkbox.setChecked(False))
        followup_run()
        app.settings.followup_send_checkbox.setChecked(True)
    app.after_mail.clear()
    followup_run()
    to_the_firm = [to for to in app.outbox if to[0] in "ab"]
    assert len(to_the_firm) == 1 and len(app.outbox) == 3
    assert current != "c@customer.example" or to_the_firm == ["b@customer.example"]


def _first_mail_went_to(app: SimpleNamespace, stored: str) -> None:
    """Firm 1's first mail recorded *stored* as its recipient (a row from before the check)."""
    emails = table_name("emails_sent", app.profiles.get_profile_id(PROFILES[0]))
    query(app.db, f"UPDATE {emails} SET recipient_email = %s WHERE company_id = 1", (stored,))


@pytest.mark.parametrize("stored", ["kunde1@customer.example, x@victim.example",
                                    "Kunde 1 <kunde1@customer.example>; x@victim.example"])
def test_a_stored_list_gets_one_followup_at_its_first_address(app, followup_run, stored):
    """The AI once stored a list; the follow-up goes to one address, once."""
    _first_mail_went_to(app, stored)
    followup_run()
    followup_run()
    assert sorted(app.outbox) == [f"kunde{i}@customer.example" for i in (1, 2, 3)]


def test_a_stored_value_without_an_address_gets_no_followup(app, followup_run):
    """Not sent and not recorded: the firm stays open, as for an empty address."""
    _first_mail_went_to(app, "kunde1(at)customer.example")
    followup_run()
    followup_run()
    assert sorted(app.outbox) == [f"kunde{i}@customer.example" for i in (2, 3)]


def test_a_stored_list_in_test_mode_goes_to_the_test_address(app, followup_run):
    _first_mail_went_to(app, "kunde1@customer.example, x@victim.example")
    app.settings.test_mode_checkbox.setChecked(True)
    followup_run()
    assert app.outbox == [TEST_ADDRESS] * 3


# --------------------------------------------------------------------------- #
# Test Mode
# --------------------------------------------------------------------------- #

def test_a_followup_in_test_mode_leaves_the_firms_open(app, followup_run):
    app.settings.test_mode_checkbox.setChecked(True)
    followup_run()
    assert app.outbox == [TEST_ADDRESS] * 3
    app.settings.test_mode_checkbox.setChecked(False)
    followup_run()
    assert sorted(app.outbox[3:]) == [f"kunde{i}@customer.example" for i in (1, 2, 3)]


@each_event
def test_a_running_scheduled_followup_follows_test_mode_mail_by_mail(app, event):
    worker = _scheduled_followup(app, [1, 2, 3, 4])

    def flip(enabled: bool) -> Callable[[], None]:
        def run() -> None:
            app.settings.test_mode_checkbox.setChecked(enabled)
            event(app)
        return run

    app.after_mail += [flip(True), flip(False), flip(True)]
    errors: list[str] = []
    worker.error.connect(lambda _fid, message: errors.append(message))
    worker.run()

    assert errors == []
    assert app.outbox == ["kunde1@customer.example", TEST_ADDRESS,
                          "kunde3@customer.example", TEST_ADDRESS]


@each_event
def test_the_next_manual_followup_follows_test_mode(app, event):
    for enabled in (True, False, True):
        event(app)
        app.settings.test_mode_checkbox.setChecked(enabled)
        event(app)
        assert _press_send(app) == [TEST_ADDRESS if enabled else "kunde1@customer.example"]


@each_event
def test_a_campaign_run_keeps_the_test_mode_it_was_built_with(app, event):
    """The one deliberate snapshot: shared.campaign_run_config."""
    def build(**frozen: object) -> CampaignRunConfig:
        return build_campaign_run_config(PROFILES[0], app.profiles, app.config, frozen, {},
                                         send_forms=False)

    real = build()
    app.settings.test_mode_checkbox.setChecked(True)
    event(app)
    assert real.test_mode is False
    assert build().test_mode is True, "the next immediate campaign reads the switch"
    assert build(test_mode=False).test_mode is False, "a scheduled one was frozen before"


# --------------------------------------------------------------------------- #
# A profile that cannot be read
# --------------------------------------------------------------------------- #

@pytest.fixture(params=["missing", "damaged"])
def broken_profile(app: SimpleNamespace, request: pytest.FixtureRequest) -> SimpleNamespace:
    """The app, after a campaign was built and then its profile.json broke."""
    app.run_config = build_campaign_run_config(PROFILES[0], app.profiles, app.config, {}, {},
                                               send_forms=False)
    app.followup = _scheduled_followup(app, [1])
    profile = app.profiles.profiles_dir / PROFILES[0] / "profile.json"
    profile.with_name("profile.json.bak").unlink()
    if request.param == "missing":
        profile.unlink()
    else:
        profile.write_text("{broken", encoding="utf-8")
    return app


def test_the_followup_tab_sends_nothing_for_it(broken_profile):
    assert _press_send(broken_profile) == []


def test_a_scheduled_followup_fails_instead(broken_profile):
    errors: list[str] = []
    broken_profile.followup.error.connect(lambda _fid, message: errors.append(message))
    broken_profile.followup.run()
    assert broken_profile.outbox == []
    assert len(errors) == 1 and "profile.json" in errors[0]


def test_a_campaign_is_not_started_for_it(broken_profile):
    """CampaignLauncher reports what launch_email_prepared raises."""
    from controllers.campaign_orchestrator import CampaignOrchestrator
    from controllers.campaign_registry import CampaignRegistry

    registry = CampaignRegistry()
    orchestrator = CampaignOrchestrator(
        db=broken_profile.db, config=broken_profile.config, profile_manager=broken_profile.profiles,
        campaign_registry=registry, template_loader=broken_profile.profiles.template_loader)
    with pytest.raises(ProfileUnreadable):
        orchestrator.launch_email_prepared(broken_profile.run_config, _companies([1]))
    assert not registry.is_profile_running(broken_profile.run_config.profile_id)


def test_contact_forms_are_not_started_for_it(broken_profile, monkeypatch):
    from ui.main_window import MainWindow

    shown: list[str] = []
    monkeypatch.setattr(QtWidgets.QMessageBox, "critical",
                        staticmethod(lambda _parent, _title, text: shown.append(text)))
    started: list[dict] = []
    reset: list[bool] = []
    window = MainWindow.__new__(MainWindow)  # its methods, without the whole UI
    window.config, window.i18n = broken_profile.config, broken_profile.settings.i18n
    window.profile_manager = broken_profile.profiles
    window.campaign_registry = SimpleNamespace(get_locked_company_ids=set)
    window.campaign_launcher = SimpleNamespace(is_profile_busy=lambda _pid: False)
    window.contact_forms_tab = SimpleNamespace(on_worker_finished=lambda: reset.append(True))
    window.orchestrator = SimpleNamespace(launch_forms=lambda **run: started.append(run))
    window._validate_profile_for_campaign = lambda _kind: True
    window._update_campaign_ui_for_profile = lambda _pid: None

    window._on_forms_send(_companies([1]), fast_mode=True)
    assert started == [] and reset == [True]
    assert len(shown) == 1 and "profile.json" in shown[0]


def test_a_scheduled_campaign_says_why_it_did_not_start(broken_profile):
    """Found when it is due, or only when its worker is created."""
    from ui.main_window import MainWindow

    profile_id = broken_profile.run_config.profile_id
    missed: list[int] = []
    shown: list[str] = []
    window = MainWindow.__new__(MainWindow)  # its methods, without the whole UI
    window.config, window.i18n = broken_profile.config, broken_profile.settings.i18n
    window.profile_manager = broken_profile.profiles
    window.scheduled_ctrl = SimpleNamespace(
        get_by_id=lambda _cid: {"profile_id": profile_id, "profile_name": PROFILES[0]},
        get_companies=lambda _cid, status: [{"company_id": 1}],
        file_already_mailed=lambda _cid: 0,
        get_campaign_settings=lambda _cid: {}, mark_missed=missed.append)
    window.campaign_controller = SimpleNamespace(get_companies_by_ids=_companies)
    window.campaign_launcher = SimpleNamespace(is_profile_busy=lambda _pid: False)
    window.scheduled_campaigns_tab = SimpleNamespace(refresh=lambda: None)
    window._get_snapshot_dir = lambda *_args: Path("no snapshot")
    window._hide_busy = lambda: None
    window._warn_nonmodal = lambda _title, text: shown.append(text)

    window._on_campaign_due(5)
    window._on_launcher_email_failed(profile_id, 6, str(ProfileUnreadable(PROFILES[0])))
    assert missed == [5, 6]
    assert len(shown) == 2 and all("profile.json" in text for text in shown)

    def database_gone(_campaign_id: int) -> None:
        raise ConnectionError

    window.scheduled_ctrl.mark_missed = database_gone  # so it stays due, every minute
    window._unfiled_campaigns = set()
    window._on_campaign_due(7)
    window._on_campaign_due(7)
    assert len(shown) == 3


def _rename(app: SimpleNamespace) -> None:
    app.profiles.rename_profile(PROFILES[0], "Firma A GmbH")


def _give_the_name_to_another_profile(app: SimpleNamespace) -> None:
    _rename(app)
    app.profiles.rename_profile(PROFILES[1], PROFILES[0])


def _damage_a_template(app: SimpleNamespace) -> None:
    letter = app.profiles.profiles_dir / PROFILES[0] / "letter_1.txt"
    letter.write_bytes("Grüße".encode("cp1252"))


@pytest.mark.parametrize("make_worker", [_manual_followup, _scheduled_followup])
@pytest.mark.parametrize("event", [_rename, _give_the_name_to_another_profile, _damage_a_template])
def test_a_followup_never_uses_another_profiles_templates(app, caplog, make_worker, event):
    """The loader used to stay on the default profile's text."""
    worker = make_worker(app, [1, 2, 3])
    app.after_mail.append(lambda: event(app))
    counts: list[tuple[int, int]] = []
    worker.finished_stats.connect(lambda *stats: counts.append(stats[-2:]))
    worker.run()

    assert app.outbox == ["kunde1@customer.example"]
    assert counts == [(1, 1)]
    assert f"profile '{PROFILES[0]}' cannot be loaded" in caplog.text


# --------------------------------------------------------------------------- #
# The booking link
# --------------------------------------------------------------------------- #

@pytest.mark.parametrize("own_link", ["", "https://book.example/a"], ids=["none", "own"])
@pytest.mark.parametrize("make_worker", [_manual_followup, _scheduled_followup])
def test_a_followup_keeps_its_firms_booking_link(app, make_worker, own_link):
    """A firm without a link used to get the one of the profile applied meanwhile."""
    other_link = "https://book.example/b"
    for name, link in zip(PROFILES, (own_link, other_link)):
        app.profiles.save_smtp(name, {}, {"terminlink": link})
        (app.profiles.profiles_dir / name / "email_2.txt").write_text("Termin: {terminlink}.")
    worker = make_worker(app, [1, 2])
    app.after_mail.append(lambda: app.profiles.apply_profile(PROFILES[1]))
    worker.run()

    assert len(app.texts) == 2
    for text in app.texts:
        assert f"Termin: {own_link}." in text
        assert other_link not in text


# --------------------------------------------------------------------------- #
# The signature
# --------------------------------------------------------------------------- #

def _campaign(app: SimpleNamespace, company_ids: list[int]) -> QtCore.QThread:
    """The worker of an immediate campaign."""
    run = build_campaign_run_config(PROFILES[0], app.profiles, app.config, {}, {},
                                    send_forms=False)
    return _campaign_worker(app, run, _companies(company_ids))


def _campaign_worker(
    app: SimpleNamespace, run: CampaignRunConfig, companies: list[dict]
) -> QtCore.QThread:
    """The worker CampaignOrchestrator creates, without PDF letters and AI text."""
    from workers.email_worker import EmailWorker

    companies = [{**row, "firma": row["company_name"], "email_1_body": "Text."}
                 for row in companies]
    worker = EmailWorker(
        companies=companies, config=app.config, gemini_config={}, smtp_config=run.smtp,
        campaign_settings={"delay_between_emails": 0, "pdf_count": 0}, campaign_dates={},
        db_manager=app.db, pdf_dir=run.pdf_dir, test_mode=False, test_email="",
        profile_name=run.profile_id, pdf_profile_name=run.profile_name,
        snapshot_dir=run.snapshot_dir)
    worker.ai_enabled = False
    worker._smtp_preflight = worker._skip_dead_domain = lambda *_company: None
    return worker


def _scheduled_campaign(
    app: SimpleNamespace, db: object, monkeypatch: pytest.MonkeyPatch
) -> tuple[object, int, list[str]]:
    """A campaign for three firms in the database, and the window that runs it.

    Returns:
        The window, the campaign's id, and the warnings the window shows.
    """
    import ui.main_window as main_window
    from controllers.scheduled_campaign_controller import ScheduledCampaignController

    app.db = db
    app.profiles.save_smtp(PROFILES[0], {"user": "we", "password": "x"}, {})
    ids = [add_company(db, name=f"Kunde {i}", email=f"kunde{i}@customer.example")
           for i in (1, 2, 3)]
    profile_id = app.profiles.get_profile_id(PROFILES[0])
    db.profile_tables.ensure_profile_tables(profile_id)
    today = {"time_start": "00:00", "time_end": "23:59",
             "scheduled_date": date.today().isoformat()}
    shown: list[str] = []
    window = main_window.MainWindow.__new__(main_window.MainWindow)  # without the whole UI
    window.config, window.i18n = app.config, app.settings.i18n
    window.profile_manager, window.scheduled_ctrl = app.profiles, ScheduledCampaignController(db)
    window.campaign_controller = SimpleNamespace(
        get_companies_by_ids=lambda wanted: [c for c in _companies(ids) if c["company_id"] in wanted])
    window.scheduled_campaigns_tab = SimpleNamespace(refresh=lambda: None)
    window._scheduler_service = SimpleNamespace(unregister_running=lambda _cid: None)
    window.ses_guard = SimpleNamespace(note_sent=lambda: None)
    window._warn_nonmodal = lambda _title, text: shown.append(text)
    for name in ("_invalidate_sent_cache", "_auto_schedule_followup",
                 "_update_campaign_ui_for_profile", "_get_active_profile_id"):
        setattr(window, name, lambda *_args, **_kwargs: None)
    dialog = SimpleNamespace(exec=lambda: "accepted", get_values=lambda: today)
    monkeypatch.setattr(main_window, "RescheduleDialog", type("_Dialog", (), {
        "DialogCode": SimpleNamespace(Accepted="accepted"), "__new__": lambda *_a, **_k: dialog}))
    campaign_id = window.scheduled_ctrl.create_campaign(
        profile_id=profile_id, profile_name=PROFILES[0], name="K", company_ids=ids,
        filter_params={}, campaign_settings={}, **today)
    window._get_snapshot_dir(PROFILES[0], campaign_id).mkdir(parents=True)
    return window, campaign_id, shown


def _due(app: SimpleNamespace, window: object, campaign_id: int) -> QtCore.QThread:
    """The worker of a due campaign, its signals connected to the window."""
    launched: list[tuple[CampaignRunConfig, list[dict]]] = []
    window.campaign_launcher = SimpleNamespace(
        is_profile_busy=lambda _pid: False,
        launch_email=lambda run, companies, **_kwargs: not launched.append((run, companies)))
    window._on_campaign_due(campaign_id)
    run, companies = launched[0]
    worker = _campaign_worker(app, run, companies)
    window.campaign_registry = SimpleNamespace(
        get_session=lambda _pid: SimpleNamespace(scheduled_campaign_id=campaign_id, worker=worker),
        remove_session=lambda _pid: None)
    pid = run.profile_id
    worker.email_sent.connect(lambda company: window._on_email_sent_for(pid, company))
    worker.email_failed.connect(lambda company, error: window._on_email_failed_for(
        pid, company, error))
    worker.finished_stats.connect(lambda stats: window._on_email_finished_for(pid, stats))
    return worker


each_sender = pytest.mark.parametrize("make_worker",
                                      [_campaign, _manual_followup, _scheduled_followup])


def _run(
    app: SimpleNamespace, worker: QtCore.QThread, rows: list[dict] | None = None
) -> tuple[int, int]:
    """Run it here; what it reports as (sent, failed). *rows* gets what it records."""
    rows = [] if rows is None else rows
    app.db.mark_email_sent = lambda **fields: rows.append(fields) or True
    counts: list[tuple[int, int]] = []
    worker.finished_stats.connect(lambda *stats: counts.append(
        (stats[0]["sent"], stats[0]["failed"]) if len(stats) == 1 else stats[-2:]))
    worker.run()
    return counts[0]


def _damage_the_signature(profile: Path) -> None:
    (profile / "signature.html").write_bytes("Grüße".encode("cp1252"))


def _damage_a_signature_image(profile: Path) -> None:
    (profile / "sig_image_1.png").mkdir()  # exists, but cannot be read as a file


@each_sender
@pytest.mark.parametrize("damage", [_damage_the_signature, _damage_a_signature_image])
def test_no_mail_without_its_signature(app, caplog, make_worker, damage):
    """It used to go out without one, with a line in the log."""
    worker = make_worker(app, [1, 2, 3])
    app.after_mail.append(lambda: damage(app.profiles.profiles_dir / PROFILES[0]))
    assert _run(app, worker) == ((1, 0) if make_worker is _campaign else (1, 1))
    assert app.outbox == ["kunde1@customer.example"]
    assert f"signature of profile '{PROFILES[0]}' cannot be read" in caplog.text


@each_sender
@pytest.mark.parametrize("name", ["signature.html", "email_2.txt"])
def test_a_file_in_use_for_a_moment_does_not_stop_a_run(app, monkeypatch, make_worker, name):
    """A virus scanner or a backup reads it, or the user saves it."""
    from shared import profile_files

    worker = make_worker(app, [1, 2, 3])
    file = app.profiles.profiles_dir / PROFILES[0] / name
    content = file.read_bytes()
    waits: list[float] = []

    def wait(seconds: float) -> None:
        waits.append(seconds)
        if len(waits) == 3:
            file.write_bytes(content)

    monkeypatch.setattr(profile_files, "time", SimpleNamespace(sleep=wait))
    app.after_mail.append(lambda: file.write_bytes("Grüße".encode("cp1252")))
    assert _run(app, worker) == (3, 0)
    assert len(waits) == (0 if make_worker is _campaign and name == "email_2.txt" else 3)


@pytest.mark.parametrize(("make_worker", "stop"), [
    *((sender, lambda app, worker: worker.stop())
      for sender in (_campaign, _manual_followup, _scheduled_followup)),
    *((sender, lambda app, worker: app.settings.followup_send_checkbox.setChecked(False))
      for sender in (_manual_followup, _scheduled_followup)),
])
def test_stop_and_the_brake_end_the_wait_for_a_file_in_use(app, monkeypatch, make_worker, stop):
    """Also when the file is readable again by then."""
    from shared import profile_files

    worker = make_worker(app, [1, 2, 3])
    profile = app.profiles.profiles_dir / PROFILES[0]

    def wait(_seconds: float) -> None:
        stop(app, worker)
        _repair_the_signature(app)

    monkeypatch.setattr(profile_files, "time", SimpleNamespace(sleep=wait))
    app.after_mail.append(lambda: _damage_the_signature(profile))
    _run(app, worker)
    assert app.outbox == ["kunde1@customer.example"]


@pytest.mark.parametrize("make_worker", [_manual_followup, _scheduled_followup])
def test_a_followup_that_may_have_arrived_is_not_offered_again(app, monkeypatch, make_worker):
    """A failed one stays at sent_1, so the next run would send it once more."""
    import shared.mail_sender as mail_sender
    from shared.delivery_outcome import DeliveryUnknownError

    def break_off(*_args: object, **_kwargs: object) -> None:
        raise DeliveryUnknownError("read timeout")

    monkeypatch.setattr(mail_sender, "send_with_backoff", break_off)
    rows: list[dict] = []
    app.db.mark_followup_sent = lambda **fields: rows.append(fields)
    assert _run(app, make_worker(app, [1])) == (0, 1)
    assert [(row["email_sent_id"], row["status"], row["error_message"]) for row in rows] == [
        (1, "sent_2", "[may have arrived] read timeout")]


def test_stop_between_two_attempts_leaves_the_firm_sendable(app, monkeypatch):
    """A failed row would keep it out of every later campaign of the profile."""
    import shared.mail_sender as mail_sender

    attempts: list[str] = []

    def refuse(_smtp: dict, msg: object, **_kwargs: object) -> None:
        attempts.append(msg["To"])
        raise ConnectionRefusedError("mail server is restarting")

    monkeypatch.setattr(mail_sender, "send_with_backoff", refuse)
    worker = _campaign(app, [1, 2])
    worker.sleep_interruptible = lambda _seconds: worker.stop()
    rows: list[dict] = []
    failed: list[dict] = []
    worker.email_failed.connect(lambda company, _error: failed.append(company))
    counts = _run(app, worker, rows)
    assert attempts == ["kunde1@customer.example"]
    assert (counts, rows, failed) == ((0, 0), [], [])


def test_test_mode_switched_on_during_the_wait_counts(app, monkeypatch):
    from shared import profile_files

    worker = _scheduled_followup(app, [1, 2])

    def wait(_seconds: float) -> None:
        app.settings.test_mode_checkbox.setChecked(True)
        _repair_the_signature(app)

    monkeypatch.setattr(profile_files, "time", SimpleNamespace(sleep=wait))
    app.after_mail.append(lambda: _damage_the_signature(app.profiles.profiles_dir / PROFILES[0]))
    _run(app, worker)
    assert app.outbox == ["kunde1@customer.example", TEST_ADDRESS]


@each_sender
def test_a_profile_without_a_signature_sends(app, make_worker):
    (app.profiles.profiles_dir / PROFILES[0] / "signature.html").unlink()
    assert _run(app, make_worker(app, [1, 2])) == (2, 0)


def _repair_the_signature(app: SimpleNamespace) -> None:
    (app.profiles.profiles_dir / PROFILES[0] / "signature.html").write_text("Gr", encoding="utf-8")


def _repair_the_template(app: SimpleNamespace) -> None:
    (app.profiles.profiles_dir / PROFILES[0] / "letter_1.txt").write_text("Gr", encoding="utf-8")


profile_problems = pytest.mark.parametrize(("event", "repair"), [
    (lambda app: _damage_the_signature(app.profiles.profiles_dir / PROFILES[0]),
     _repair_the_signature),
    (_damage_a_template, _repair_the_template),
    (_rename, lambda app: None),
], ids=["signature damaged", "template damaged", "renamed"])


@profile_problems
def test_a_scheduled_followup_its_profile_stopped_is_rescheduled(app, event, repair):
    """It used to be filed completed, without a message."""
    run, filed, warnings = _scheduled_followups(app)
    app.after_mail.append(lambda: event(app))
    run()
    assert app.outbox == ["kunde1@customer.example"]
    assert len(filed) == 1 and "cannot be" in filed[0]["reason"]
    assert len(warnings) == 1 and "cannot be" in warnings[0]
    repair(app)
    run()
    assert app.outbox == [f"kunde{i}@customer.example" for i in (1, 2, 3)]
    assert filed[1:] == [{"sent": 2, "failed": 0}] and len(warnings) == 1


@profile_problems
def test_a_manual_followup_its_profile_stopped_lists_the_rest(app, monkeypatch, event, repair):
    _remember_sent(app)
    tab = app.campaigns.followup_tab
    warnings: list[str] = []
    monkeypatch.setattr(QtWidgets.QMessageBox, "warning",
                        staticmethod(lambda _parent, _title, text: warnings.append(text)))
    app.after_mail.append(lambda: event(app))
    _tab_run(app, 0)
    assert app.outbox == ["kunde1@customer.example"]
    assert len(warnings) == 1 and "cannot be" in warnings[0]
    assert [row["email_sent_id"] for row in tab.companies_data] == [2, 3]

    repair(app)
    _tab_run(app, 0)
    assert app.outbox == [f"kunde{i}@customer.example" for i in (1, 2, 3)]


@pytest.mark.parametrize("while_building", [False, True], ids=["between mails", "while building"])
@pytest.mark.parametrize(("event", "repair"), [
    (_rename, None),
    (_give_the_name_to_another_profile, None),
    (lambda app: _damage_the_signature(app.profiles.profiles_dir / PROFILES[0]),
     _repair_the_signature),
], ids=["renamed", "name given away", "signature damaged"])
def test_a_campaign_its_profile_stopped_is_rescheduled(
    app, pg_core_db, monkeypatch, event, repair, while_building
):
    """The rest used to be filed failed: out of reach for this and every later campaign."""
    window, campaign_id, shown = _scheduled_campaign(app, pg_core_db, monkeypatch)
    worker = _due(app, window, campaign_id)
    if while_building:  # the letters fail first, with an error of their own
        def no_letters(*_args: object) -> list[str]:
            event(app)
            raise OSError("no letterhead")

        app.after_mail.append(lambda: setattr(worker, "_generate_pdfs", no_letters))
    else:
        app.after_mail.append(lambda: event(app))
    worker.run()

    assert app.outbox == ["kunde1@customer.example"]
    assert window.scheduled_ctrl.get_by_id(campaign_id)["status"] == "timed_out"
    assert len(shown) == 1 and worker.stopped_because in shown[0]
    assert [c["status"] for c in window.scheduled_ctrl.get_companies(campaign_id)] == [
        "reserved", "reserved", "sent"]
    if repair:
        repair(app)

    window._on_reschedule(campaign_id)
    again = window.scheduled_ctrl.get_all(["pending"])[0]["id"]
    worker = _due(app, window, again)
    assert worker.snapshot_dir and Path(worker.snapshot_dir).is_dir()
    worker.run()
    assert app.outbox == [f"kunde{i}@customer.example" for i in (1, 2, 3)]
    assert window.scheduled_ctrl.get_by_id(again)["status"] == "completed" and len(shown) == 1


# --------------------------------------------------------------------------- #
# A switch that cannot be saved
# --------------------------------------------------------------------------- #

@pytest.mark.parametrize("name, applies", [
    ("followup_send_checkbox", lambda settings: settings.followup.sending_enabled),
    ("test_mode_checkbox", lambda settings: settings.test_mode.enabled),
])
def test_a_switch_that_is_not_saved_says_so_and_shows_what_applies(
    app, monkeypatch, name, applies
):
    import config_manager

    shown: list[str] = []
    monkeypatch.setattr(QtWidgets.QMessageBox, "critical",
                        staticmethod(lambda _parent, _title, text: shown.append(text)))

    def read_only(*_args: object, **_kwargs: object) -> None:
        raise PermissionError("config.json")

    monkeypatch.setattr(config_manager, "write_json_atomic", read_only)
    checkbox = getattr(app.settings, name)
    for number in (1, 2):  # there and back
        checkbox.toggle()
        assert shown == [app.settings.i18n.t(K.settings.switch_not_saved)] * number
        assert checkbox.isChecked() == applies(app.config.settings)


def test_typing_the_test_address_reports_a_failed_save_once(app, monkeypatch):
    shown: list[str] = []
    monkeypatch.setattr(QtWidgets.QMessageBox, "critical",
                        staticmethod(lambda _parent, _title, text: shown.append(text)))
    monkeypatch.setattr(app.config, "save", lambda: False)
    for text in ("a", "ab", "abc"):
        app.settings.test_email_input.setText(text)
    assert len(shown) == 1 and app.config.settings.test_mode.test_email == "abc"


# --------------------------------------------------------------------------- #
# An outage of the mail server or of Amazon SES
# --------------------------------------------------------------------------- #

def _outage(monkeypatch: pytest.MonkeyPatch, outcomes: list[BaseException | None]) -> list[str]:
    """Each send takes the next outcome: None goes out, an exception is raised.

    Returns:
        The recipients handed over, in order.
    """
    import shared.mail_sender as mail_sender

    handed_over: list[str] = []

    def send(_smtp: dict, msg: object, **_kwargs: object) -> None:
        outcome = outcomes[len(handed_over)] if len(handed_over) < len(outcomes) else None
        handed_over.append(msg["To"])
        if outcome is not None:
            raise outcome

    monkeypatch.setattr(mail_sender, "send_with_backoff", send)
    return handed_over


def _on_message(worker: QtCore.QThread, text: str, action: Callable[[], None]) -> list[str]:
    """Run *action* each time the worker shows *text*; the messages it showed."""
    shown: list[str] = []

    def seen(message: str) -> None:
        shown.append(message)
        if message == text:
            action()

    worker.status_changed.connect(seen)
    return shown


def _unknown() -> BaseException:
    from shared.delivery_outcome import DeliveryUnknownError

    return DeliveryUnknownError("read timeout")


def test_an_outage_pauses_the_campaign_after_three_unknown_outcomes(app, monkeypatch):
    """It used to mark every firm of the list may-have-arrived, at delay 0 in seconds."""
    from shared.i18n import tr

    handed_over = _outage(monkeypatch, [_unknown()] * 10)
    worker = _campaign(app, list(range(1, 11)))
    paused = tr(K.campaign.paused_unknown_outcomes, count=3)
    shown = _on_message(worker, paused, worker.stop)
    rows: list[dict] = []
    assert _run(app, worker, rows) == (0, 3)
    assert len(handed_over) == 3 and paused in shown and worker.is_paused
    assert [row["company_id"] for row in rows] == [1, 2, 3]  # the rest stays sendable


def test_after_resume_the_next_unknown_outcome_pauses_again(app, monkeypatch):
    """Only a mail that goes out shows that the server is back."""
    from shared.i18n import tr

    handed_over = _outage(monkeypatch, [_unknown()] * 4)
    worker = _campaign(app, list(range(1, 11)))
    _on_message(worker, tr(K.campaign.paused_unknown_outcomes, count=3), worker.resume)
    _on_message(worker, tr(K.campaign.paused_unknown_outcomes, count=4), worker.stop)
    assert _run(app, worker) == (0, 4)
    assert len(handed_over) == 4


def test_a_mail_that_goes_out_resets_the_count(app, monkeypatch):
    unknown = _unknown()
    handed_over = _outage(monkeypatch, [unknown, unknown, None, unknown, unknown, None])
    assert _run(app, _campaign(app, list(range(1, 7)))) == (2, 4)
    assert len(handed_over) == 6


def test_an_untrusted_certificate_pauses_and_keeps_the_firm(app, monkeypatch):
    """Nothing went out: it used to be filed failed, firm after firm."""
    import ssl

    from shared.i18n import tr

    error = ssl.SSLCertVerificationError(1, "certificate verify failed")
    handed_over = _outage(monkeypatch, [error])
    worker = _campaign(app, [1, 2])
    shown = _on_message(worker, tr(K.campaign.paused_untrusted_certificate, detail=error),
                        worker.resume)
    rows: list[dict] = []
    assert _run(app, worker, rows) == (2, 0)
    assert handed_over == ["kunde1@customer.example"] * 2 + ["kunde2@customer.example"]
    assert [(row["company_id"], row["status"]) for row in rows] == [(1, "sent_1"), (2, "sent_1")]
    assert shown.index(tr(K.campaign.paused_untrusted_certificate, detail=error)) > shown.index(
        "Paused")


@pytest.mark.parametrize("make_worker", [_manual_followup, _scheduled_followup])
def test_an_outage_stops_a_followup_run_after_three_unknown_outcomes(
    app, monkeypatch, make_worker
):
    from shared.i18n import tr

    handed_over = _outage(monkeypatch, [_unknown()] * 10)
    rows: list[dict] = []
    app.db.mark_followup_sent = lambda **fields: rows.append(fields)
    worker = make_worker(app, list(range(1, 11)))
    assert _run(app, worker) == (0, 3)
    assert len(handed_over) == len(rows) == 3  # the other seven stay at sent_1
    assert worker.stopped_because == tr(K.followup.unknown_outcomes, count=3)


@pytest.mark.parametrize("make_worker", [_manual_followup, _scheduled_followup])
def test_an_untrusted_certificate_stops_a_followup_run(app, monkeypatch, make_worker):
    import ssl

    from shared.i18n import tr

    error = ssl.SSLCertVerificationError(1, "certificate verify failed")
    handed_over = _outage(monkeypatch, [error] * 3)
    rows: list[dict] = []
    app.db.mark_followup_sent = lambda **fields: rows.append(fields)
    worker = make_worker(app, [1, 2, 3])
    _run(app, worker)
    assert (len(handed_over), rows) == (1, [])
    assert worker.stopped_because == tr(K.followup.untrusted_certificate, detail=error)


def test_the_campaign_card_offers_resume_after_the_run_paused_itself(app, monkeypatch):
    """Pause on the card used to pause it once more: two clicks to go on."""
    from controllers.campaign_orchestrator import CampaignOrchestrator
    from controllers.campaign_registry import CampaignRegistry, CampaignSession
    from shared.i18n import tr

    _outage(monkeypatch, [_unknown()] * 10)
    worker = _campaign(app, list(range(1, 11)))
    registry = CampaignRegistry()
    registry.add_session(CampaignSession(profile_id="p", profile_name=PROFILES[0],
                                         campaign_type="email", worker=worker))
    orchestrator = CampaignOrchestrator(
        db=app.db, config=app.config, profile_manager=app.profiles,
        campaign_registry=registry, template_loader=app.profiles.template_loader)
    worker.status_changed.connect(lambda message: orchestrator._on_email_status("p", message))
    paused = tr(K.campaign.paused_unknown_outcomes, count=3)
    card: list[tuple[bool, str]] = []

    def look_at_the_card() -> None:
        session = registry.get_session("p")
        card.append((session.is_paused, session.status_text))
        worker.resume()
        card.append((session.is_paused, session.status_text))
        worker.stop()

    _on_message(worker, paused, look_at_the_card)
    _run(app, worker)
    assert card == [(True, paused), (False, "Running")]


# --------------------------------------------------------------------------- #
# Stop while Amazon SES makes the run wait for its sending rate
# --------------------------------------------------------------------------- #

def _stop_in_the_rate_wait(
    monkeypatch: pytest.MonkeyPatch, worker: QtCore.QThread, at_attempt: int
) -> list[str]:
    """Every send waits for the rate; Stop is pressed in the wait of *at_attempt*."""
    import shared.mail_sender as mail_sender
    from shared.ses_sender import SendRateExceeded

    handed_over: list[str] = []

    def wait_for_the_rate(_smtp: dict, msg: object, **_kwargs: object) -> None:
        handed_over.append(msg["To"])
        if len(handed_over) == at_attempt:
            worker.stop()
        raise SendRateExceeded("Maximum sending rate exceeded")  # what Stop ends it with

    monkeypatch.setattr(mail_sender, "send_with_backoff", wait_for_the_rate)
    return handed_over


@pytest.mark.parametrize("at_attempt", [1, 2, 3])
def test_stop_in_the_rate_wait_leaves_the_firm_sendable(app, monkeypatch, at_attempt):
    """In the third attempt it used to be filed failed."""
    worker = _campaign(app, [1, 2])
    worker.sleep_interruptible = lambda _seconds: None
    handed_over = _stop_in_the_rate_wait(monkeypatch, worker, at_attempt)
    failed: list[dict] = []
    worker.email_failed.connect(lambda company, _error: failed.append(company))
    rows: list[dict] = []
    assert (_run(app, worker, rows), rows, failed) == ((0, 0), [], [])
    assert handed_over == ["kunde1@customer.example"] * at_attempt


@pytest.mark.parametrize("firms", [[1], [1, 2]], ids=["last firm", "not the last"])
def test_stop_in_the_rate_wait_leaves_a_scheduled_followup_open(app, monkeypatch, firms):
    """For the last firm it used to be filed completed, the firm still at sent_1."""
    worker = _scheduled_followup(app, firms)
    _stop_in_the_rate_wait(monkeypatch, worker, 1)
    rows: list[dict] = []
    app.db.mark_followup_sent = lambda **fields: rows.append(fields)
    assert _run(app, worker) == (0, 0)
    assert rows == [] and not worker.ran_to_completion()


def test_stop_in_the_rate_wait_is_no_failure_of_a_manual_followup(app, monkeypatch):
    """It was counted and shown as failed, although nothing went out."""
    worker = _manual_followup(app, [1, 2])
    _stop_in_the_rate_wait(monkeypatch, worker, 1)
    rows: list[dict] = []
    app.db.mark_followup_sent = lambda **fields: rows.append(fields)
    done: list[bool] = []
    worker.company_done.connect(lambda _index, ok, _name: done.append(ok))
    assert (_run(app, worker), rows, done) == ((0, 0), [], [])


# --------------------------------------------------------------------------- #
# A campaign started again after Reschedule
# --------------------------------------------------------------------------- #

def test_a_rescheduled_campaign_does_not_mail_a_firm_again(app, pg_core_db, monkeypatch):
    """Its status write failed, so the firm was still reserved and was mailed twice."""
    window, campaign_id, _shown = _scheduled_campaign(app, pg_core_db, monkeypatch)
    filed = window.scheduled_ctrl.on_company_sent
    calls: list[int] = []

    def deadlock_once(campaign: int, company: int) -> None:
        calls.append(company)
        if len(calls) == 1:
            raise RuntimeError("deadlock detected")
        filed(campaign, company)

    window.scheduled_ctrl.on_company_sent = deadlock_once
    worker = _due(app, window, campaign_id)
    app.after_mail.extend([lambda: None, worker.stop])
    worker.run()
    assert app.outbox == ["kunde1@customer.example", "kunde2@customer.example"]

    window._on_reschedule(campaign_id)
    again = window.scheduled_ctrl.get_all(["pending"])[0]["id"]
    app.outbox.clear()
    _due(app, window, again).run()
    assert app.outbox == ["kunde3@customer.example"]
    assert [(c["company_id"], c["status"]) for c in window.scheduled_ctrl.get_companies(again)] \
        == [(1, "sent"), (3, "sent")]


def test_a_rescheduled_campaign_mails_a_firm_that_got_nothing(app, pg_core_db, monkeypatch):
    """Only a mail that may have arrived keeps a firm out; a refused one does not."""
    from shared.delivery_outcome import DeliveryUnknownError

    window, campaign_id, _shown = _scheduled_campaign(app, pg_core_db, monkeypatch)
    profile_id = app.profiles.get_profile_id(PROFILES[0])
    for company_id, error in ((1, "550 mailbox unavailable"),
                              (2, str(DeliveryUnknownError("read timeout")))):
        pg_core_db.sending.mark_email_sent(
            company_id=company_id, recipient_email=f"kunde{company_id}@customer.example",
            recipient_name="n", status="failed", error_message=error, profile_name=profile_id)
    # A mail from before the campaign was planned is not one of its own.
    pg_core_db.sending.mark_email_sent(
        company_id=3, recipient_email="kunde3@customer.example", recipient_name="n",
        status="sent_1", profile_name=profile_id)
    query(pg_core_db, f"UPDATE {table_name('emails_sent', profile_id)} "
          "SET first_sent_at = NOW() - INTERVAL '1 day' WHERE company_id = 3")
    _due(app, window, campaign_id).run()
    assert app.outbox == ["kunde1@customer.example", "kunde3@customer.example"]
    assert {c["company_id"]: (c["status"], c["error_message"])
            for c in window.scheduled_ctrl.get_companies(campaign_id)}[2] \
        == ("failed", "[may have arrived] read timeout")


def test_a_paused_campaign_shows_why_instead_of_a_countdown(app, monkeypatch):
    """The countdown to the next mail replaced the reason it paused for."""
    import threading

    from shared.i18n import tr

    _outage(monkeypatch, [_unknown()] * 10)
    worker = _campaign(app, list(range(1, 11)))
    worker.settings["delay_between_emails"] = 10
    slept: list[int] = []
    worker.sleep_interruptible = slept.append

    class _StopWhenWaitedFor(threading.Event):
        """The user presses Stop instead of Resume."""

        def wait(self, timeout: float | None = None) -> bool:
            worker.stop()
            return True

    worker._resume_event = _StopWhenWaitedFor()
    shown = _on_message(worker, "", lambda: None)
    _run(app, worker)
    paused = tr(K.campaign.paused_unknown_outcomes, count=3)
    after = shown[shown.index(paused) + 1:]
    assert len(slept) == 2 and not [text for text in after if text.startswith("Next email")]


@pytest.mark.parametrize("make_worker", [_manual_followup, _scheduled_followup])
def test_an_unknown_outcome_at_the_last_firm_stops_nothing(app, monkeypatch, make_worker):
    """No firm is left to keep, so there is no stopped run to report."""
    _outage(monkeypatch, [_unknown()] * 3)
    app.db.mark_followup_sent = lambda **_fields: True
    worker = make_worker(app, [1, 2, 3])
    assert _run(app, worker) == (0, 3)
    assert not worker.stopped_because
    if make_worker is _scheduled_followup:
        assert worker.ran_to_completion()


def test_a_firm_without_a_letterhead_stops_its_campaign(app):
    """Every firm of the list used to be filed failed, and the campaign "completed"."""
    worker = _campaign(app, [1, 2, 3])
    worker.settings["pdf_count"] = 2
    rows: list[dict] = []
    assert _run(app, worker, rows) == (0, 0)
    assert (app.outbox, rows) == ([], [])
    assert "pdf_blank_1.pdf" in worker.stopped_because


def _account_failures() -> dict[str, BaseException]:
    import smtplib
    import ssl

    from shared.ses_sender import SendingQuotaExhausted

    return {"paused_login_rejected": smtplib.SMTPAuthenticationError(535, b"bad login"),
            "paused_untrusted_certificate": ssl.SSLCertVerificationError(1, "verify failed"),
            "paused_quota_used_up": SendingQuotaExhausted("200 of 200 sent"),
            "paused_not_delivered": ConnectionRefusedError(10061, "connection refused")}


@pytest.mark.parametrize("key", ["paused_login_rejected", "paused_untrusted_certificate",
                                 "paused_quota_used_up", "paused_not_delivered"])
def test_an_account_pause_says_what_helps(app, monkeypatch, key):
    """Resume cannot help a login or a certificate: the fields are locked meanwhile.

    After Stop the remaining firms stay reserved by the campaign: loading them
    again does not bring them back, only Reschedule in the Scheduled tab does.
    """
    from shared.i18n import tr

    error = _account_failures()[key]
    _outage(monkeypatch, [error] * 3)
    worker = _campaign(app, [1])
    worker.sleep_interruptible = lambda _seconds: None
    text = tr(getattr(K.campaign, key), detail=error)
    shown = _on_message(worker, text, worker.stop)
    _run(app, worker)
    assert text in shown
    resume, stop = tr(K.campaign_manager.resume), tr(K.campaign_manager.stop)
    expected = {"paused_quota_used_up": (True, False), "paused_not_delivered": (True, True)}
    assert (resume in text, stop in text) == expected.get(key, (False, True))
    if stop in text:
        assert tr(K.tabs.scheduled) in text and tr(K.scheduled_tab.btn_reschedule) in text
        assert "neu starten" not in text and "start the campaign again" not in text
    if key == "paused_not_delivered":  # only the last attempt decides it
        assert "at the last of three attempts" in text


# --------------------------------------------------------------------------- #
# The mail server cannot be reached: nothing went out
# --------------------------------------------------------------------------- #

def _nothing_delivered() -> dict[str, BaseException]:
    import smtplib
    import socket

    return {"refused": ConnectionRefusedError(10061, "connection refused"),
            "dns": socket.gaierror(11001, "getaddrinfo failed"),
            "421 at connect": smtplib.SMTPConnectError(421, b"too busy, try later"),
            "dropped": smtplib.SMTPServerDisconnected("Connection unexpectedly closed")}


@pytest.mark.parametrize("name", _nothing_delivered().keys())
def test_a_campaign_pauses_when_the_mail_server_cannot_be_reached(app, monkeypatch, name):
    """5 of 5 firms used to be filed failed, without a pause."""
    from shared.i18n import tr

    error = _nothing_delivered()[name]
    handed_over = _outage(monkeypatch, [error] * 3)
    worker = _campaign(app, [1, 2, 3, 4, 5])
    worker.sleep_interruptible = lambda _seconds: None
    paused = tr(K.campaign.paused_not_delivered, detail=error)
    shown = _on_message(worker, paused, worker.resume)
    rows: list[dict] = []
    assert _run(app, worker, rows) == (5, 0)
    assert paused in shown and len(handed_over) == 3 + 5
    assert [(row["company_id"], row["status"]) for row in rows] == [
        (company, "sent_1") for company in (1, 2, 3, 4, 5)]


def test_a_firm_the_server_refuses_is_filed_failed_and_the_run_goes_on(app, monkeypatch):
    import smtplib

    refused = smtplib.SMTPRecipientsRefused({"kunde1@customer.example": (550, b"unknown")})
    _outage(monkeypatch, [refused])
    worker = _campaign(app, [1, 2])
    rows: list[dict] = []
    assert _run(app, worker, rows) == (1, 1)
    assert [row["status"] for row in rows] == ["failed", "sent_1"] and not worker.is_paused


@pytest.mark.parametrize("make_worker", [_manual_followup, _scheduled_followup])
@pytest.mark.parametrize("name", ["refused", "421 at connect"])
def test_a_followup_run_stops_when_the_mail_server_cannot_be_reached(
    app, monkeypatch, make_worker, name
):
    from shared.i18n import tr

    error = _nothing_delivered()[name]
    waits = _no_followup_waits(monkeypatch)
    handed_over = _outage(monkeypatch, [error] * 3)
    rows: list[dict] = []
    app.db.mark_followup_sent = lambda **fields: rows.append(fields)
    worker = make_worker(app, [1, 2, 3])
    _run(app, worker)
    assert (len(handed_over), rows, waits) == (3, [], [30, 60])  # all stay at sent_1
    assert worker.stopped_because == tr(K.followup.not_delivered, detail=error)
    if make_worker is _scheduled_followup:
        assert not worker.ran_to_completion()


def _for_one_firm(monkeypatch: pytest.MonkeyPatch, error: BaseException) -> list[str]:
    """Only the mail to the first firm fails, every time; the others go out."""
    import shared.mail_sender as mail_sender

    handed_over: list[str] = []

    def send(_smtp: dict, msg: object, **_kwargs: object) -> None:
        handed_over.append(msg["To"])
        if msg["To"] == "kunde1@customer.example":
            raise error

    monkeypatch.setattr(mail_sender, "send_with_backoff", send)
    return handed_over


@pytest.mark.parametrize("error", [
    pytest.param(smtplib.SMTPDataError(451, b"content scan failed, try later"),
                 id="451 at DATA"),
    pytest.param(smtplib.SMTPResponseException(452, b"try later"), id="452"),
    pytest.param(ValueError("header cannot be encoded"), id="unrecognised"),
])
def test_one_firms_mail_the_server_will_not_take_now_is_left_for_later(
    app, monkeypatch, caplog, error
):
    """It paused the whole campaign, again after every Resume."""
    handed_over = _for_one_firm(monkeypatch, error)
    worker = _campaign(app, [1, 2, 3])
    worker.sleep_interruptible = lambda _seconds: None
    from shared.i18n import tr

    paused = tr(K.campaign.paused_not_delivered, detail=error)
    shown = _on_message(worker, paused, worker.stop)
    rows: list[dict] = []
    assert _run(app, worker, rows) == (2, 0)
    assert paused not in shown and not worker.is_paused
    assert handed_over == ["kunde1@customer.example"] * 3 + [
        "kunde2@customer.example", "kunde3@customer.example"]
    assert [row["company_id"] for row in rows] == [2, 3]  # the first stays sendable
    assert "Kunde 1" in caplog.text and "left sendable" in caplog.text


def _no_followup_waits(monkeypatch: pytest.MonkeyPatch) -> list[float]:
    """The waits between two follow-up attempts, recorded instead of waited."""
    import workers.followup_email_builder as builder

    waits: list[float] = []
    monkeypatch.setattr(builder, "wait_unless_stopped",
                        lambda seconds, _is_stopped, **_kwargs: waits.append(seconds))
    return waits


@pytest.mark.parametrize("make_worker", [_manual_followup, _scheduled_followup])
def test_one_dropped_connection_does_not_stop_a_followup_run(app, monkeypatch, make_worker):
    """The run stopped at the first blip; the second attempt goes out."""
    _no_followup_waits(monkeypatch)
    handed_over = _outage(monkeypatch, [_nothing_delivered()["dropped"]])
    rows: list[dict] = []
    app.db.mark_followup_sent = lambda **fields: rows.append(fields)
    worker = make_worker(app, [1, 2, 3])
    _run(app, worker)
    assert len(handed_over) == 4 and len(rows) == 3 and not worker.stopped_because


@pytest.mark.parametrize("make_worker", [_manual_followup, _scheduled_followup])
def test_stop_in_the_wait_between_two_followup_attempts_sends_nothing_more(
    app, monkeypatch, make_worker
):
    import workers.followup_email_builder as builder

    handed_over = _outage(monkeypatch, [_nothing_delivered()["dropped"]] * 3)
    worker = make_worker(app, [1, 2, 3])
    monkeypatch.setattr(builder, "wait_unless_stopped",
                        lambda _seconds, _is_stopped, **_kwargs: worker.stop())
    rows: list[dict] = []
    app.db.mark_followup_sent = lambda **fields: rows.append(fields)
    _run(app, worker)
    assert (len(handed_over), rows) == (1, []) and not worker.stopped_because


@pytest.mark.parametrize("make_worker", [_manual_followup, _scheduled_followup])
def test_one_firms_refused_followup_does_not_stop_the_run(app, monkeypatch, make_worker):
    _no_followup_waits(monkeypatch)
    handed_over = _for_one_firm(monkeypatch, smtplib.SMTPDataError(451, b"try later"))
    rows: list[dict] = []
    app.db.mark_followup_sent = lambda **fields: rows.append(fields)
    worker = make_worker(app, [1, 2, 3])
    _run(app, worker)
    assert len(handed_over) == 3 + 2 and len(rows) == 2 and not worker.stopped_because


def _sender_rate_limit() -> BaseException:
    return smtplib.SMTPSenderRefused(451, b"4.7.1 Sender rate limit exceeded", "we@sender.example")


def _greylisted() -> BaseException:
    return smtplib.SMTPRecipientsRefused({"kunde1@customer.example": (450, b"Greylisted")})


def test_a_sender_turned_away_for_now_pauses_the_campaign(app, monkeypatch):
    """451 at MAIL FROM filed every firm failed after one attempt each."""
    from shared.i18n import tr

    error = _sender_rate_limit()
    handed_over = _outage(monkeypatch, [error] * 3)
    worker = _campaign(app, [1, 2, 3])
    worker.sleep_interruptible = lambda _seconds: None
    paused = tr(K.campaign.paused_not_delivered, detail=error)
    shown = _on_message(worker, paused, worker.resume)
    rows: list[dict] = []
    assert _run(app, worker, rows) == (3, 0)
    assert paused in shown and len(handed_over) == 3 + 3
    assert [row["status"] for row in rows] == ["sent_1"] * 3


def test_a_greylisted_firm_is_left_sendable(app, monkeypatch):
    handed_over = _for_one_firm(monkeypatch, _greylisted())
    worker = _campaign(app, [1, 2, 3])
    worker.sleep_interruptible = lambda _seconds: None
    rows: list[dict] = []
    assert _run(app, worker, rows) == (2, 0)
    assert handed_over.count("kunde1@customer.example") == 3 and not worker.is_paused
    assert [row["company_id"] for row in rows] == [2, 3]


@pytest.mark.parametrize("make_worker", [_manual_followup, _scheduled_followup])
def test_followups_try_a_refusal_for_now_again(app, monkeypatch, make_worker):
    from shared.i18n import tr

    waits = _no_followup_waits(monkeypatch)
    handed_over = _for_one_firm(monkeypatch, _greylisted())
    rows: list[dict] = []
    app.db.mark_followup_sent = lambda **fields: rows.append(fields)
    worker = make_worker(app, [1, 2, 3])
    _run(app, worker)
    assert (len(handed_over), len(rows), waits) == (3 + 2, 2, [30, 60])
    assert not worker.stopped_because

    error = _sender_rate_limit()
    _outage(monkeypatch, [error] * 3)
    worker = make_worker(app, [1, 2, 3])
    _run(app, worker)
    assert worker.stopped_because == tr(K.followup.not_delivered, detail=error)


def test_a_firm_whose_rcpt_makes_the_server_hang_up_is_left_sendable(app, monkeypatch):
    """The campaign paused at it after every Resume and never got past it."""
    from shared.smtp_sender import SENDER_ACCEPTED

    error = smtplib.SMTPServerDisconnected("Connection unexpectedly closed")
    error.add_note(SENDER_ACCEPTED)
    handed_over = _for_one_firm(monkeypatch, error)
    worker = _campaign(app, [1, 2, 3])
    worker.sleep_interruptible = lambda _seconds: None
    rows: list[dict] = []
    assert _run(app, worker, rows) == (2, 0)
    assert handed_over.count("kunde1@customer.example") == 3 and not worker.is_paused
    assert [row["company_id"] for row in rows] == [2, 3]


def test_a_firm_left_sendable_is_counted_and_shown(app, monkeypatch, caplog):
    """It stayed reserved and out of every new campaign, and nothing said so."""
    import logging

    from shared.i18n import tr

    caplog.set_level(logging.INFO, logger="workers.email_worker")
    _for_one_firm(monkeypatch, smtplib.SMTPDataError(451, b"try later"))
    worker = _campaign(app, [1, 2, 3])
    worker.sleep_interruptible = lambda _seconds: None
    shown = _on_message(worker, "", lambda: None)
    stats: list[dict] = []
    worker.finished_stats.connect(stats.append)
    _run(app, worker)
    assert stats[0]["left"] == 1
    assert tr(K.campaign.completed_with_left, left=1) in shown
    assert "Left sendable: 1" in caplog.text and "Reschedule" in caplog.text


def test_reschedule_mails_a_firm_left_sendable_once(app, pg_core_db, monkeypatch):
    import shared.mail_sender as mail_sender
    from shared.i18n import tr

    window, campaign_id, shown = _scheduled_campaign(app, pg_core_db, monkeypatch)
    deliver, refused = mail_sender.send_with_backoff, []

    def refuse_the_first_three_times(smtp: dict, msg: object, **kwargs: object) -> object:
        if msg["To"] == "kunde1@customer.example" and len(refused) < 3:
            refused.append(msg["To"])
            raise smtplib.SMTPDataError(451, b"try later")
        return deliver(smtp, msg, **kwargs)

    monkeypatch.setattr(mail_sender, "send_with_backoff", refuse_the_first_three_times)
    worker = _due(app, window, campaign_id)
    worker.sleep_interruptible = lambda _seconds: None
    worker.run()
    assert app.outbox == ["kunde2@customer.example", "kunde3@customer.example"]
    assert shown == [tr(K.campaign.left_sendable_text, id=campaign_id, left=1)]
    assert {c["company_id"]: c["status"] for c in window.scheduled_ctrl.get_companies(
        campaign_id)}[1] == "reserved"

    window._on_reschedule(campaign_id)
    again = window.scheduled_ctrl.get_all(["pending"])[0]["id"]
    app.outbox.clear()
    worker = _due(app, window, again)
    worker.run()
    assert app.outbox == ["kunde1@customer.example"]
    assert [(c["company_id"], c["status"]) for c in window.scheduled_ctrl.get_companies(again)] \
        == [(1, "sent")]


@pytest.mark.parametrize("make_worker", [_manual_followup, _scheduled_followup])
def test_the_brake_ends_the_wait_between_two_followup_attempts(app, monkeypatch, make_worker):
    """The wait saw only Stop: the next attempt went out with sending switched off."""
    import workers.followup_email_builder as builder

    handed_over = _outage(monkeypatch, [_nothing_delivered()["dropped"]] * 3)
    real_wait = builder.wait_unless_stopped

    def brake_in_the_wait(seconds: float, is_stopped: Callable[[], bool], **kwargs: object) -> None:
        app.settings.followup_send_checkbox.setChecked(False)
        real_wait(min(seconds, 1), is_stopped, **kwargs)

    monkeypatch.setattr(builder, "wait_unless_stopped", brake_in_the_wait)
    worker = make_worker(app, [1, 2, 3])
    _run(app, worker)
    assert len(handed_over) == 1 and worker.stopped_by_brake


@pytest.mark.parametrize("make_worker", [_manual_followup, _scheduled_followup])
def test_pause_holds_the_next_followup_attempt(app, monkeypatch, make_worker):
    import workers.followup_email_builder as builder

    handed_over = _outage(monkeypatch, [_nothing_delivered()["dropped"]])
    real_wait = builder.wait_unless_stopped
    attempts_while_paused: list[int] = []
    worker = make_worker(app, [1])

    def pause_in_the_wait(seconds: float, is_stopped: Callable[[], bool], **kwargs: object) -> None:
        worker.pause()
        threading.Timer(0.5, lambda: (attempts_while_paused.append(len(handed_over)),
                                      worker.resume())).start()
        real_wait(0, is_stopped, **kwargs)

    monkeypatch.setattr(builder, "wait_unless_stopped", pause_in_the_wait)
    _run(app, worker)
    assert attempts_while_paused == [1] and len(handed_over) == 2


def test_the_wait_between_two_followup_attempts_ends_on_stop():
    import time as clock

    from workers.followup_email_builder import wait_unless_stopped

    started = clock.monotonic()
    wait_unless_stopped(5, lambda: True)
    assert clock.monotonic() - started < 1


# --------------------------------------------------------------------------- #
# STARTTLS or AUTH no longer offered
# --------------------------------------------------------------------------- #

@pytest.mark.parametrize("make_worker", [_manual_followup, _scheduled_followup])
def test_a_followup_run_stops_when_the_server_offers_no_starttls(app, monkeypatch, make_worker):
    from shared.i18n import tr

    error = smtplib.SMTPNotSupportedError("STARTTLS extension not supported by server.")
    handed_over = _outage(monkeypatch, [error])
    rows: list[dict] = []
    app.db.mark_followup_sent = lambda **fields: rows.append(fields)
    worker = make_worker(app, [1, 2, 3])
    _run(app, worker)
    assert (len(handed_over), rows) == (1, [])
    assert worker.stopped_because == tr(K.followup.no_tls_or_auth, detail=error)


def test_a_firm_whose_address_needs_smtputf8_is_still_filed_failed(app, monkeypatch):
    """The same smtplib class, but about this one address: the run goes on."""
    handed_over = _for_one_firm(
        monkeypatch, smtplib.SMTPNotSupportedError("SMTPUTF8 not supported by server"))
    worker = _campaign(app, [1, 2])
    rows: list[dict] = []
    assert _run(app, worker, rows) == (1, 1)
    assert len(handed_over) == 2 and not worker.is_paused


# --------------------------------------------------------------------------- #
# The server throttles: firm after firm is left sendable
# --------------------------------------------------------------------------- #

def _throttled() -> dict[str, BaseException]:
    from shared.ses_sender import SendRateExceeded

    return {"SES rate": SendRateExceeded("Maximum sending rate exceeded."),
            "450 at RCPT": smtplib.SMTPRecipientsRefused(
                {"kunde@customer.example": (450, b"4.7.1 Rate limit exceeded")}),
            "421 at RCPT": smtplib.SMTPRecipientsRefused(
                {"kunde@customer.example": (421, b"4.7.0 Too many messages")})}


@pytest.mark.parametrize("name", _throttled().keys())
def test_three_firms_in_a_row_left_sendable_pause_the_campaign(app, monkeypatch, name):
    """The run went through the whole list, three attempts each, and sent nothing."""
    from shared.i18n import tr

    handed_over = _outage(monkeypatch, [_throttled()[name]] * 9)
    worker = _campaign(app, [1, 2, 3, 4])
    worker.sleep_interruptible = lambda _seconds: None
    paused = tr(K.campaign.paused_not_taken_in_a_row, count=3)
    shown = _on_message(worker, paused, worker.stop)
    stats: list[dict] = []
    worker.finished_stats.connect(stats.append)
    rows: list[dict] = []
    assert _run(app, worker, rows) == (0, 0)
    assert paused in shown and len(handed_over) == 9 and rows == []
    assert stats[0]["left"] == 3


def test_a_firm_that_is_sent_ends_the_row(app, monkeypatch):
    not_taken = _throttled()["450 at RCPT"]
    _outage(monkeypatch, [not_taken] * 6 + [None] + [not_taken] * 6)
    worker = _campaign(app, [1, 2, 3, 4, 5])
    worker.sleep_interruptible = lambda _seconds: None
    shown = _on_message(worker, "", lambda: None)
    assert _run(app, worker) == (1, 0)
    assert not [text for text in shown if "pause" in text.lower()]


@pytest.mark.parametrize("make_worker", [_manual_followup, _scheduled_followup])
def test_three_followups_in_a_row_not_taken_stop_the_run(app, monkeypatch, make_worker):
    from shared.i18n import tr

    _no_followup_waits(monkeypatch)
    handed_over = _outage(monkeypatch, [_throttled()["450 at RCPT"]] * 12)
    rows: list[dict] = []
    app.db.mark_followup_sent = lambda **fields: rows.append(fields)
    worker = make_worker(app, [1, 2, 3, 4])
    _run(app, worker)
    assert (len(handed_over), rows) == (9, [])
    assert worker.stopped_because == tr(K.followup.not_taken_in_a_row, count=3)


# --------------------------------------------------------------------------- #
# The Silent BCC copy goes with the first attempt only
# --------------------------------------------------------------------------- #

@each_sender
def test_the_silent_bcc_copy_goes_with_the_first_attempt_only(app, monkeypatch, make_worker):
    """The server took the copy and refused the firm, three times: three copies."""
    import shared.mail_sender as mail_sender

    _no_followup_waits(monkeypatch)
    app.profiles.save_smtp(PROFILES[0], {"host": "mail.example", "from_email": "we@sender.example",
                                         "silent_bcc": ["archiv@sender.example"]},
                           {"delay_between_emails": 0})
    copies: list[tuple[str, str | None]] = []

    def send(_smtp: dict, msg: object, **_kwargs: object) -> None:
        copies.append((msg["To"], msg["BCC"]))
        if msg["To"] == "kunde1@customer.example":
            raise _throttled()["450 at RCPT"]

    monkeypatch.setattr(mail_sender, "send_with_backoff", send)
    app.db.mark_followup_sent = lambda **_fields: True
    worker = make_worker(app, [1, 2])
    if make_worker is _manual_followup:  # the Followup tab hands it the profile's settings
        worker.smtp_config = {**worker.smtp_config, "silent_bcc": ["archiv@sender.example"]}
    worker.sleep_interruptible = lambda _seconds: None
    _run(app, worker)
    assert copies == [("kunde1@customer.example", "archiv@sender.example"),
                      ("kunde1@customer.example", None), ("kunde1@customer.example", None),
                      ("kunde2@customer.example", "archiv@sender.example")]

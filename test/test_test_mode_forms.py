"""Test Mode never submits a contact form, whichever way a run is started.

Test Mode sends every mail to the test address, but a contact form goes to
the firm itself: there is no test address for a form. The Sending tab's
checkbox is greyed in Test Mode, and these tests prove the app's guards
behind it: a scheduled row that asks for forms without a frozen Test Mode,
an e-mail worker started with forms on, and the Contact Forms tab. Every
engine and sender is a fake that records being built; nothing is opened.
"""

from __future__ import annotations

import logging
import os
from datetime import date
from types import SimpleNamespace

import pytest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PyQt6 import QtWidgets  # noqa: E402

from controllers import campaign_orchestrator  # noqa: E402
from controllers.campaign_orchestrator import CampaignOrchestrator  # noqa: E402
from controllers.campaign_registry import CampaignRegistry  # noqa: E402
from shared.campaign_run_config import build_campaign_run_config  # noqa: E402
from shared.i18n import tr  # noqa: E402
from shared.i18n_keys import K  # noqa: E402
from test.test_campaign_run_config import (  # noqa: E402
    DATES,
    GLOBAL_CONFIG,
    PROFILE,
    FakeConfigManager,
    FakeProfileManager,
)
from test.test_email_worker_edges import _company, _outgoing  # noqa: E402
from workers import email_worker  # noqa: E402
from workers.email_worker import EmailWorker  # noqa: E402
from workers.worker_base import WorkerBase  # noqa: E402

_APP = QtWidgets.QApplication.instance() or QtWidgets.QApplication([])
TEST_ADDRESS = "test@sender.example"


# --------------------------------------------------------------------------- #
# The run config every launch path builds
# --------------------------------------------------------------------------- #

def _run_config(live: bool, frozen: dict, send_forms: bool = True):
    config = {**GLOBAL_CONFIG, "test_mode": {"enabled": live, "test_email": TEST_ADDRESS}}
    return build_campaign_run_config(
        profile_name="Firma", profile_manager=FakeProfileManager(PROFILE),
        config_manager=FakeConfigManager(config), campaign_settings=frozen,
        campaign_dates=DATES, send_forms=send_forms)


@pytest.mark.parametrize(("live", "frozen", "forms"), [
    (True, {}, False),                      # immediate run, or a row without the key
    (True, {"test_mode": True}, False),
    (False, {"test_mode": True}, False),    # scheduled in Test Mode, switched off since
    (True, {"test_mode": False}, True),     # a production row stays one
    (False, {}, True),
], ids=["live on", "frozen on", "frozen on, live off", "frozen off", "off"])
def test_test_mode_turns_the_runs_forms_off(live, frozen, forms, caplog):
    with caplog.at_level(logging.INFO):
        cfg = _run_config(live, frozen)
    assert (cfg.test_mode, cfg.send_forms) == (not forms, forms)
    assert ("contact forms are off" in caplog.text) is (not forms)


def test_a_run_without_forms_says_nothing_about_them(caplog):
    with caplog.at_level(logging.INFO):
        assert _run_config(True, {}, send_forms=False).send_forms is False
    assert "contact forms are off" not in caplog.text


# --------------------------------------------------------------------------- #
# The e-mail worker
# --------------------------------------------------------------------------- #

@pytest.fixture
def engines(monkeypatch, tmp_path) -> list:
    """Every ContactFormEngine the e-mail worker would build; no profile is read."""
    monkeypatch.setattr(WorkerBase, "open_dedicated_db", staticmethod(lambda db: (db, None)))
    monkeypatch.setattr(EmailWorker, "_load_profile_data", lambda _self: {})
    monkeypatch.setattr(email_worker, "get_app_data_dir", lambda: tmp_path)
    built: list = []
    monkeypatch.setattr(email_worker, "ContactFormEngine",
                        lambda *args, **kwargs: built.append(kwargs) or SimpleNamespace())
    return built


def _mail_worker(make_config, test_mode: bool, analyzer: object) -> EmailWorker:
    return EmailWorker(
        companies=[_company(1), _company(2)], config=make_config({}), gemini_config={},
        smtp_config={}, campaign_settings={"delay_between_emails": 0},
        campaign_dates={"letter_1_date": date(2026, 11, 2), "letter_2_date": date(2026, 11, 16)},
        db_manager=SimpleNamespace(sending=SimpleNamespace()), pdf_dir="",
        test_mode=test_mode, test_email=TEST_ADDRESS, send_forms=True, forms_analyzer=analyzer)


@pytest.mark.parametrize("test_mode", [True, False])
def test_the_email_worker_builds_no_form_engine_in_test_mode(make_config, engines, test_mode):
    worker = _mail_worker(make_config, test_mode, SimpleNamespace())
    assert worker.send_forms is not test_mode
    assert (worker._form_engine is None) is test_mode
    assert len(engines) == (0 if test_mode else 1)


def test_a_test_mode_campaign_starts_no_form(make_config, engines):
    analysed: list = []
    worker = _mail_worker(make_config, True,
                          SimpleNamespace(analyze=lambda *a, **_kw: analysed.append(a)))
    worker.ai_enabled = False
    delivered: list = []
    worker._smtp_preflight = lambda: None
    worker._profile_problem = lambda: ""
    worker._deliver = lambda company: delivered.append(company) or (True, _outgoing(), "")
    worker._record_sent = lambda *_a: None
    worker._save_failed = lambda *_a: pytest.fail("a mail failed")
    worker._ki_text = lambda *_a: "done"
    worker._forget_ki_text_days = lambda _c: None
    worker._pause_when_throttled = lambda *_a: None
    worker._pause_in_an_outage = lambda *_a: None
    worker.sleep_interruptible = lambda _s: None
    worker.log_sent_email = lambda *_a: None
    worker.run()
    assert len(delivered) == 2
    assert (engines, analysed, worker._form_threads) == ([], [], [])


# --------------------------------------------------------------------------- #
# The Contact Forms tab: CampaignOrchestrator.launch_forms
# --------------------------------------------------------------------------- #

@pytest.fixture
def senders(monkeypatch) -> list:
    """Every ContactFormSender the orchestrator would build; none is started."""
    built: list = []

    def sender(**kwargs: object) -> None:
        built.append(kwargs)
        raise AssertionError("a form run was built")

    monkeypatch.setattr(campaign_orchestrator, "ContactFormSender", sender)
    return built


def _orchestrator() -> CampaignOrchestrator:
    orchestrator = CampaignOrchestrator(
        db=None, config=None, profile_manager=None, campaign_registry=CampaignRegistry(),
        template_loader=None)
    orchestrator._make_analyzer = lambda: pytest.fail("an analyser was built")
    orchestrator._load_contact_templates = lambda _name: {}
    return orchestrator


def test_launch_forms_refuses_in_test_mode(senders, caplog):
    with caplog.at_level(logging.WARNING):
        started = _orchestrator().launch_forms(_run_config(True, {}, send_forms=False),
                                               [{"company_id": 1}], fast_mode=True)
    assert started is False
    assert senders == []
    assert "Test Mode" in caplog.text


def test_launch_forms_starts_without_test_mode(monkeypatch):
    started: list = []

    class Sender(SimpleNamespace):
        """A form run that records being started; its signals accept any slot."""

        def __getattr__(self, _name: str) -> SimpleNamespace:
            return SimpleNamespace(connect=lambda _slot: None)

        def start(self) -> None:
            started.append(True)

    monkeypatch.setattr(campaign_orchestrator, "ContactFormSender", lambda **_kw: Sender())
    monkeypatch.setattr(campaign_orchestrator, "wait_and_release", lambda _worker: None)
    orchestrator = _orchestrator()
    orchestrator._make_analyzer = lambda: None
    assert orchestrator.launch_forms(_run_config(False, {}, send_forms=False),
                                     [{"company_id": 1}], fast_mode=True) is True
    assert started == [True]


# --------------------------------------------------------------------------- #
# The Contact Forms tab: what the user is told
# --------------------------------------------------------------------------- #

@pytest.mark.parametrize("started", [False, True])
def test_the_tab_says_why_no_form_run_started(make_config, monkeypatch, started):
    from ui.main_window import MainWindow

    shown: list[str] = []
    monkeypatch.setattr(QtWidgets.QMessageBox, "warning",
                        staticmethod(lambda _parent, _title, text: shown.append(text)))
    reset: list[bool] = []
    window = MainWindow.__new__(MainWindow)  # its methods, without the whole UI
    window.config = make_config({})
    window.i18n = SimpleNamespace(t=tr)
    window.campaign_registry = SimpleNamespace(get_locked_company_ids=set)
    window.campaign_launcher = SimpleNamespace(is_profile_busy=lambda _pid: False)
    window.contact_forms_tab = SimpleNamespace(on_worker_finished=lambda: reset.append(True))
    window.orchestrator = SimpleNamespace(launch_forms=lambda **_run: started)
    window.tabs = SimpleNamespace(setCurrentWidget=lambda _tab: None)
    window.campaign_manager_tab = None
    window._validate_profile_for_campaign = lambda _kind: True
    window._get_active_profile = lambda: "Firma"
    window._get_active_profile_id = lambda: "p1"
    window._forms_run_config = lambda _name: SimpleNamespace(test_mode=not started)
    window._update_campaign_ui_for_profile = lambda _pid: None

    window._on_forms_send([{"company_id": 1}], fast_mode=True)
    assert shown == ([] if started else [tr(K.forms.locked_test_mode)])
    assert reset == ([] if started else [True])

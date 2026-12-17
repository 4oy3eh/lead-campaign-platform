"""A delay of 0 is a real setting: it survives every path to the send loop.

Zero is falsy, and two places used to treat it as "unset": the scheduled
followup dropped it from the profile and took whatever the active profile had,
and the reschedule dialog turned it into 120 s.
"""

from __future__ import annotations

import os
import sys
from types import SimpleNamespace

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

import pytest  # noqa: E402
from PyQt6.QtWidgets import QApplication  # noqa: E402

from ui.tabs import sending_tab  # noqa: E402
from ui.tabs.sending_tab import SendingTab  # noqa: E402
from workers.followup_scheduled_worker import FollowupScheduledWorker  # noqa: E402

_APP = QApplication.instance() or QApplication([])


class _Pm:
    """ProfileManager with one profile whose campaign section is given."""

    def __init__(self, campaign: dict) -> None:
        self._campaign = campaign

    def __call__(self, *_args):
        return self

    def get_profile_name_by_id(self, _pid):
        return "firm"

    def list_profiles(self):
        return ["firm"]

    def load_profile_for_sending(self, _name):
        return {"campaign": self._campaign, "smtp": {}}


def _resolved_settings(monkeypatch, make_config, campaign: dict, global_campaign: dict) -> dict:
    """Run _resolve_profile_config against a stubbed profile manager."""
    import shared.campaign_run_config as run_config
    import shared.profile_manager as profile_manager
    import workers.followup_scheduled_worker as module
    import workers.template_loader as template_loader

    monkeypatch.setattr(profile_manager, "ProfileManager", _Pm(campaign))
    # Its default folder is <app data>/profiles: real firms' templates in a checkout.
    monkeypatch.setattr(template_loader, "TemplateLoader", lambda *_a: None)
    monkeypatch.setattr(run_config, "build_smtp_config", lambda *_a: {})
    monkeypatch.setattr(module, "groups_for_profile", lambda *_a: [])
    worker = FollowupScheduledWorker(
        followup_id=1,
        campaign_id=None,
        profile_id="uuid",
        profile_name="firm",
        config=make_config({"campaign": global_campaign}),
        db=SimpleNamespace(),
    )
    worker._resolve_profile_config()
    return worker._campaign_settings


def test_scheduled_followup_keeps_a_zero_delay(monkeypatch, make_config):
    settings = _resolved_settings(
        monkeypatch,
        make_config,
        {"delay_between_emails": 0},
        {"delay_between_emails": 120},
    )
    assert settings["delay_between_emails"] == 0


def test_scheduled_followup_still_falls_back_for_an_unset_value(monkeypatch, make_config):
    settings = _resolved_settings(
        monkeypatch,
        make_config,
        {"delay_between_emails": None, "terminlink": ""},
        {"delay_between_emails": 45},
    )
    assert settings["delay_between_emails"] == 45


@pytest.fixture
def tab(make_config) -> SendingTab:
    return SendingTab(make_config({"campaign": {"delay_between_emails": 120}}))


def test_sending_tab_accepts_a_zero_delay(tab):
    tab.delay_spin.setValue(0)
    assert tab.delay_spin.value() == 0


@pytest.mark.parametrize(("delay", "visible"), [(0, True), (9, True), (10, False)])
def test_low_delay_hint_only_shows_while_low(tab, delay, visible):
    tab.delay_spin.setValue(delay)
    assert (not tab.delay_hint_label.isHidden()) is visible


@pytest.mark.parametrize(
    ("mode", "delay", "seconds"),
    [("full", 0, 6), ("email_only", 0, 1), ("full", 30, 30)],
)
def test_estimate_uses_the_real_time_per_mail(tab, monkeypatch, mode, delay, seconds):
    """Delay × count would promise 0 minutes for a list of a thousand."""
    monkeypatch.setattr(sending_tab, "allows_ki_text", lambda m: m != "email_only")
    tab.set_lead_mode(mode)
    tab.delay_spin.setValue(delay)
    tab._loaded_count = 600
    tab._update_estimate()
    hours, minutes = divmod(seconds * 600 // 60, 60)
    expected = f"{hours}h {minutes:02d}m" if hours else f"{minutes}m"
    assert expected in tab.estimate_label.text()

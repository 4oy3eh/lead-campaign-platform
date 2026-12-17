#!/usr/bin/env python3
"""Reply mailbox ("keys to the mailbox") in the UI — Company tab + Profile Manager.

The postman account (SMTP login) sends, and its own mailbox is also where the
replies arrive - the firm addresses are aliases forwarded into it. So the
per-firm IMAP fields are an OVERRIDE for the firm whose answers really do land
somewhere else, not a requirement: left empty they inherit the app-wide mailbox
(Settings > Replies) and then the SMTP login. These tests pin that the optional
fields persist, reach the send path, and that both UI surfaces show the same
verdict the followup gate uses.

Runs against a throwaway app-data dir — never the real profiles/.

Run:
    python -m pytest test/test_reply_mailbox_ui.py -v
"""

import os
import sys
from types import SimpleNamespace

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import pytest  # noqa: E402

QtWidgets = pytest.importorskip("PyQt6.QtWidgets")

from shared.reply_mailbox import mailbox_problem, resolve_for_profile  # noqa: E402

_APP = QtWidgets.QApplication.instance() or QtWidgets.QApplication([])

PROFILE = "Firma R"
RELAY = "mailing.mailbox@portal-service.example"
FROM = "anton.musterberg@muster-beratung.example"


@pytest.fixture
def ctx(tmp_path, monkeypatch):
    """A real CompanyTab + ProfileManager wired to a throwaway app-data dir."""
    import config_manager as cm
    import shared.attachment_library as al
    import shared.paths as paths
    import shared.profile_manager as pm_mod
    import workers.template_loader as tl_mod

    for module in (paths, pm_mod, tl_mod, al):
        monkeypatch.setattr(module, "get_app_data_dir", lambda: tmp_path)

    import ui.tabs.company_tab as ct

    config = cm.ConfigManager(config_file=str(tmp_path / "config.json"))
    loader = tl_mod.TemplateLoader()
    manager = pm_mod.ProfileManager(
        config, loader, store=pm_mod.ProfileStore(tmp_path / "profiles")
    )
    manager.create_profile(PROFILE)
    # The customer's shape: postman login ≠ From, no reply mailbox yet.
    manager.save_smtp(PROFILE, {"host": "mail.norvia.de", "port": 587, "user": RELAY,
                                "password": "relay-pw", "from_email": FROM}, {})
    config.settings.active_profile = PROFILE

    ok = QtWidgets.QMessageBox.StandardButton.Ok
    for name in ("information", "warning", "critical"):
        monkeypatch.setattr(ct.QMessageBox, name, staticmethod(lambda *a, **k: ok))

    tab = ct.CompanyTab(config, loader, manager)
    tab.refresh_for_profile()
    tab.show()
    _APP.processEvents()
    try:
        yield SimpleNamespace(tab=tab, profiles=manager, config=config)
    finally:
        tab.close()


def _stored_smtp(ctx) -> dict:
    return ctx.profiles._store.read_json(PROFILE).get("smtp") or {}


def test_hint_stays_silent_while_the_fields_are_empty(ctx):
    """Empty IMAP fields are the normal case, not a problem to warn about.

    Until 2026-09-28 this warning was on for all 94 customer profiles and their
    followups really were blocked. The hint is now reserved for the one case
    that genuinely stops a check: no credentials to open any mailbox with.
    """
    assert not ctx.tab.imap_status_label.isVisibleTo(ctx.tab)

    ctx.tab.imap_user_input.setText(FROM)
    ctx.tab.imap_pass_input.setText("own-pw")
    assert not ctx.tab.imap_status_label.isVisibleTo(ctx.tab)

    ctx.tab.imap_user_input.setText("")
    ctx.tab.imap_pass_input.setText("")
    assert not ctx.tab.imap_status_label.isVisibleTo(ctx.tab)

    # Nothing to log in with anywhere - the one thing still worth a warning.
    ctx.tab.smtp_user_input.setText("")
    ctx.tab.smtp_pass_input.setText("")
    ctx.tab._update_imap_hint()
    assert ctx.tab.imap_status_label.isVisibleTo(ctx.tab)


def test_saved_reply_keys_reach_profile_and_send_path(ctx):
    ctx.tab.imap_user_input.setText(f"  {FROM} ")
    ctx.tab.imap_pass_input.setText("own-pw")
    ctx.tab._save_settings_page()

    smtp = _stored_smtp(ctx)
    assert (smtp["imap_user"], smtp["imap_password"], smtp["imap_host"]) == (FROM, "own-pw", "")
    assert (smtp["user"], smtp["password"]) == (RELAY, "relay-pw")  # postman untouched

    account = resolve_for_profile(ctx.profiles.load_profile(PROFILE), ctx.config)
    assert account.user == FROM and account.source == "firm"
    assert mailbox_problem(ctx.profiles.load_profile(PROFILE), ctx.config) is None


def test_existing_profile_without_keys_loads_with_empty_fields(ctx):
    assert ctx.tab.imap_host_input.text() == ""
    assert ctx.tab.imap_user_input.text() == ""
    assert ctx.tab.imap_pass_input.text() == ""
    # Empty is usable: the scan opens the SMTP login's own mailbox.
    assert mailbox_problem(ctx.profiles.load_profile(PROFILE), ctx.config) is None


def test_profile_manager_column_shows_the_gate_verdict(ctx):
    from ui.dialogs.profile_manager_dialog import _COL_NAME, _COL_REPLY, ProfileManagerDialog

    def reply_cell() -> str:
        dialog = ProfileManagerDialog(ctx.profiles)
        for row in range(dialog.table.rowCount()):
            if dialog.table.item(row, _COL_NAME).text() == PROFILE:
                return dialog.table.item(row, _COL_REPLY).text()
        raise AssertionError(PROFILE)

    # A usable mailbox shows counts (0 / 0 with no send history), not a tick:
    # a tick would say exactly what the SMTP column beside it already says.
    assert "/" in reply_cell(), "the inherited login is a usable reply mailbox"
    ctx.profiles.save_smtp(PROFILE, {"imap_user": FROM, "imap_password": "own-pw"}, {})
    assert "/" in reply_cell()
    # Only a profile that cannot be checked at all is flagged - that one stops
    # its own followups.
    ctx.profiles.save_smtp(
        PROFILE,
        {"user": "", "password": "", "imap_user": "", "imap_password": ""},
        {},
    )
    assert reply_cell() == "⚠"


# ---------------------------------------------------------------------------
# The app-wide reply mailbox (Settings ▸ Replies) seen from the per-firm tab
# ---------------------------------------------------------------------------

def test_app_wide_mailbox_shows_as_the_placeholder_of_the_empty_fields(ctx):
    """An empty field says what it inherits, rather than nothing.

    With an app-wide mailbox set, empty fields mean "read that mailbox", so the
    placeholder has to name it - a box that still read "same as SMTP" would
    claim the opposite of what the send path does.
    """
    archive = "archiv@portal-service.example"
    ctx.config.settings.mail.imap_user = archive
    ctx.config.settings.mail.imap_password = "app-pw"
    ctx.tab._update_imap_placeholders()

    assert archive in ctx.tab.imap_user_input.placeholderText()
    assert ctx.tab.imap_user_input.text() == "", "inherited, not written into the firm"
    account = resolve_for_profile(ctx.profiles.load_profile(PROFILE), ctx.config)
    assert account.user == archive and account.source == "app"


def test_the_ses_test_reads_the_sender_from_the_profile_not_the_mirror(ctx):
    """config["smtp"] is a mirror, and a stale one until a profile switch.

    On the customer's machine it held an empty From address and a host from
    some earlier session while the active profile had a perfectly good sender,
    so "Test SES" reported that the profile had no From address at all. The
    profile is the only honest source.
    """
    import ui.tabs.settings_tab as st

    ctx.config.settings.smtp.from_email = ""      # the stale mirror
    ctx.config.settings.smtp.host = "host-en.de"

    tab = st.SettingsTab(ctx.config)
    try:
        tab.set_profile_manager(ctx.profiles)
        assert tab._active_from_email() == FROM
        assert tab._ses_probe_config()["from_email"] == FROM
    finally:
        tab.close()


def test_settings_tab_saves_the_mailbox_where_a_profile_switch_cannot_wipe_it(ctx, monkeypatch):
    import ui.tabs.settings_tab as st

    ok = QtWidgets.QMessageBox.StandardButton.Ok
    monkeypatch.setattr(st.QMessageBox, "information", staticmethod(lambda *a, **k: ok))

    tab = st.SettingsTab(ctx.config)
    try:
        tab.reply_user_input.setText(f"  {RELAY} ")
        tab.reply_pass_input.setText("relay-pw")
        tab._save_reply_mailbox()
    finally:
        tab.close()

    assert ctx.config.settings.mail.imap_user == RELAY
    assert ctx.config.settings.mail.imap_password == "relay-pw"
    assert not ctx.config.settings.smtp.imap_user, "must not land in the mirror"
    assert resolve_for_profile(
        ctx.profiles.load_profile(PROFILE), ctx.config
    ).user == RELAY


def test_profile_manager_column_follows_the_app_wide_mailbox(ctx):
    from ui.dialogs.profile_manager_dialog import _COL_NAME, _COL_REPLY, ProfileManagerDialog

    def reply_cell() -> str:
        dialog = ProfileManagerDialog(ctx.profiles)
        try:
            for row in range(dialog.table.rowCount()):
                if dialog.table.item(row, _COL_NAME).text() == PROFILE:
                    return dialog.table.item(row, _COL_REPLY).text()
        finally:
            dialog.close()
        raise AssertionError(PROFILE)

    ctx.profiles.save_smtp(PROFILE, {"user": "", "password": ""}, {})
    assert reply_cell() == "⚠", "nothing to log in with anywhere"
    ctx.config.settings.mail.imap_user = RELAY
    ctx.config.settings.mail.imap_password = "relay-pw"
    assert "/" in reply_cell(), "the app-wide mailbox is a mailbox to open"


# ---------------------------------------------------------------------------
# Scheduled followup: the gate is the first decision when it becomes due
# ---------------------------------------------------------------------------

class _Recorder:
    """Stand-in for MainWindow's collaborators; records every call."""

    def __init__(self):
        self.calls = []

    def __getattr__(self, name):
        return lambda *a, **k: self.calls.append((name, a, k))


def _due_host(problem, busy_profile=None):
    from ui.main_window import MainWindow

    followup = {"id": 5, "campaign_id": None, "profile_id": "pid-r",
                "profile_name": PROFILE, "email_sent_ids": "[1]", "delay_seconds": 0}
    host = SimpleNamespace(
        followup_ctrl=_Recorder(),
        scheduled_ctrl=_Recorder(),
        _scheduler_service=_Recorder(),
        scheduled_campaigns_tab=_Recorder(),
        _followup_workers={},
        warnings=[],
        i18n=SimpleNamespace(t=lambda key, **k: key),
        # The app-wide follow-up brake, on by default here: this test is about
        # the reply-mailbox gate, not about the brake.
        followup_sending_enabled=lambda: True,
    )
    host.followup_ctrl.get_by_id = lambda fid: followup
    host._followup_reply_problem = lambda pid, name: problem
    host._warn_nonmodal = lambda title, text: host.warnings.append(text)
    if busy_profile:
        host._followup_workers[99] = SimpleNamespace(profile_id=busy_profile, profile_name="x")
    MainWindow._on_followup_due(host, 5)
    return host


def test_due_followup_without_reply_mailbox_is_failed_not_started():
    host = _due_host("reply mailbox not set up: replies go to x")
    names = [c[0] for c in host.followup_ctrl.calls]
    assert "mark_failed" in names and "mark_started" not in names
    failed = next(c for c in host.followup_ctrl.calls if c[0] == "mark_failed")
    assert failed[2]["reason"].startswith("reply mailbox not set up")
    assert host.warnings  # the user is told what to set up
    assert ("unregister_followup_running", (5,), {}) in host._scheduler_service.calls


def test_due_followup_with_reply_mailbox_passes_the_gate():
    # Another followup of the same profile runs, so it stops at the queue check —
    # proving the gate let it through without being marked failed.
    host = _due_host(None, busy_profile="pid-r")
    names = [c[0] for c in host.followup_ctrl.calls]
    assert "mark_failed" not in names and "mark_started" not in names
    assert not host.warnings

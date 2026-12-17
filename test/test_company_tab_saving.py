#!/usr/bin/env python3
"""Saving on the Company ▸ Settings page.

The page carried ONE dirty flag but FIVE Save buttons, one per group. Each
saved only its own group and then cleared that flag, so editing the SMTP host
and pressing the Save under the app title discarded the host - and no prompt
appeared on the way out, because the page no longer believed it was dirty.
``pdf_count`` and ``lead_mode`` were worse off still: their widgets sit in one
group but only the SMTP group's Save ever wrote them.

One dirty flag now gets one Save, pinned below the page so it is reachable
from any group. The Gemini box keeps its own button because it is the one
GLOBAL block on this per-profile page.

Runs against a throwaway app-data dir — never the real profiles/.

Run:
    python -m pytest test/test_company_tab_saving.py -v
"""

import os
import sys
from types import SimpleNamespace

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import pytest  # noqa: E402

QtWidgets = pytest.importorskip("PyQt6.QtWidgets")

_APP = QtWidgets.QApplication.instance() or QtWidgets.QApplication([])

PROFILE = "Firma S"

#: The page's one Save button. There used to be five, one per group, each
#: saving everything anyway - which only hid which groups a press would touch.
SAVE_BUTTONS = ("save_settings_btn",)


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
    manager.save_smtp(PROFILE, {"host": "mail.original.de"}, {"pdf_count": 0})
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


def _stored(ctx) -> dict:
    return ctx.profiles._store.read_json(PROFILE)


def _edit_every_group(tab) -> None:
    """Touch one field in each group that the page's dirty flag tracks."""
    tab.app_title_input.setText("Firma S EDITED")
    tab.sender_name_input.setText("Anke Müller")
    tab.smtp_host_input.setText("mail.edited.de")
    tab.pdf_margin_left_input.setValue(33.5)
    tab.pdf_count_combo.setCurrentIndex(tab.pdf_count_combo.findData(2))
    tab.ki_intro_profile_input.setText("Laut Webseite")


@pytest.mark.parametrize("button", SAVE_BUTTONS)
def test_any_save_button_persists_the_whole_page(ctx, button):
    """Whichever button the user reaches for, nothing else is thrown away."""
    _edit_every_group(ctx.tab)
    getattr(ctx.tab, button).click()

    data = _stored(ctx)
    assert data["app_title"] == "Firma S EDITED"
    assert data["sender"]["name"] == "Anke Müller"
    assert data["smtp"]["host"] == "mail.edited.de"
    assert data["pdf_margins"]["margin_left_mm"] == 33.5
    assert data["campaign"]["pdf_count"] == 2
    assert data["ki_intro_phrase"] == "Laut Webseite"


@pytest.mark.parametrize("button", SAVE_BUTTONS)
def test_the_page_is_clean_after_a_save(ctx, button):
    """Clearing the dirty flag is only honest once everything is written."""
    _edit_every_group(ctx.tab)
    assert ctx.tab._dirty
    getattr(ctx.tab, button).click()
    assert not ctx.tab._dirty


def test_the_campaign_widgets_are_not_orphaned(ctx):
    """pdf_count and lead_mode live outside the SMTP group but are saved too."""
    ctx.tab.pdf_count_combo.setCurrentIndex(ctx.tab.pdf_count_combo.findData(1))
    ctx.tab.lead_mode_combo.setCurrentIndex(
        ctx.tab.lead_mode_combo.findData("email_only")
    )
    ctx.tab.save_settings_btn.click()

    campaign = _stored(ctx)["campaign"]
    assert campaign["pdf_count"] == 1
    assert campaign["lead_mode"] == "email_only"


def test_a_failed_save_keeps_the_page_dirty(ctx, monkeypatch):
    """A user who pressed Save has to be told when it did not work."""
    def boom(*a, **k):
        raise OSError("disk full")

    monkeypatch.setattr(ctx.profiles, "save_config", boom)
    monkeypatch.setattr(ctx.profiles, "save_smtp", boom)
    monkeypatch.setattr(ctx.profiles, "save_pdf_margins", boom)
    monkeypatch.setattr(ctx.profiles, "save_ki_intro_phrase", boom)

    _edit_every_group(ctx.tab)
    assert ctx.tab._save_all_settings() == "disk full"

    ctx.tab.save_settings_btn.click()
    assert ctx.tab._dirty, "a failed save must not mark the page clean"


def test_a_config_that_cannot_be_written_is_not_reported_as_saved(ctx, monkeypatch):
    shown: list[str] = []
    for dialog in ("information", "critical"):
        monkeypatch.setattr(QtWidgets.QMessageBox, dialog,
                            staticmethod(lambda _parent, _title, text: shown.append(text)))
    monkeypatch.setattr(ctx.config, "save", lambda: False)
    ctx.tab.smtp_host_input.setText("mail.edited.de")
    ctx.tab.save_settings_btn.click()

    assert len(shown) == 1 and "config.json" in shown[0]
    assert ctx.tab._dirty
    assert ctx.config.settings.smtp.host == "mail.edited.de", "it applies all the same"


def test_the_page_edits_the_active_profile_by_definition(ctx):
    """The combo switches the ACTIVE profile, so the two can never differ.

    Four savers used to guard their global mirror with
    ``if name == get_active_profile()`` - a condition that can never be false.
    """
    assert ctx.tab._selected_profile() == ctx.profiles.get_active_profile()


def test_the_save_bar_says_whether_anything_is_waiting(ctx):
    """The page saves as a whole, so "is there anything to save" is the only
    state worth showing."""
    assert ctx.tab.settings_dirty_label.text() == ""
    ctx.tab.smtp_host_input.setText("mail.edited.de")
    assert ctx.tab.settings_dirty_label.text()
    ctx.tab.save_settings_btn.click()
    assert ctx.tab.settings_dirty_label.text() == ""


def test_the_backend_note_repaints_without_a_restart(ctx):
    """Flipping SMTP to SES must show the note at once.

    It used to be painted inside ``retranslate()`` only, which runs on a
    language change — so switching the backend in Settings left this tab
    telling the user nothing, and the note is precisely the one saying the SMTP
    credentials are still the reply mailbox and must not be cleared.
    """
    assert ctx.tab.smtp_backend_note.isVisible() is False

    ctx.config.settings.delivery.backend = "ses_api"
    ctx.tab._paint_delivery_state()

    assert ctx.tab.smtp_backend_note.isVisible() is True
    assert ctx.tab.smtp_backend_note.text(), "the note must say why"

    ctx.config.settings.delivery.backend = "smtp"
    ctx.tab._paint_delivery_state()

    assert ctx.tab.smtp_backend_note.isVisible() is False


def test_the_ses_hint_warns_only_when_it_actually_knows(ctx, monkeypatch):
    """Silence covers both "fine" and "no idea".

    A warning the app cannot stand behind is worse than none: it would send
    someone to look at DNS that is already correct. So the line stays hidden
    unless SES is the backend AND a snapshot has been read AND that snapshot
    says this address is not covered.
    """
    from shared import ses_identities as si

    label = ctx.tab.ses_status_label
    ctx.tab.from_email_input.setText("anton.musterberg@solvaris.example")

    # SES is not the backend — nothing to say, however bad the address.
    ctx.config.settings.delivery.backend = "smtp"
    ctx.tab._update_ses_hint()
    assert label.isVisible() is False

    ctx.config.settings.delivery.backend = "ses_api"
    ctx.config.settings.delivery.aws_region = "us-west-2"

    # Backend is SES but nothing has been looked up — still silent.
    monkeypatch.setattr(si, "cached_index", lambda region=None: None)
    ctx.tab._update_ses_hint()
    assert label.isVisible() is False

    # A snapshot that does not cover this domain — now it warns.
    row = {"IdentityName": "mxmuster.de", "IdentityType": "DOMAIN",
           "VerificationStatus": "SUCCESS", "SendingEnabled": True}
    index = si.IdentityIndex(rows=(row,), by_name={"mxmuster.de": row},
                             region="us-west-2")
    monkeypatch.setattr(si, "cached_index", lambda region=None: index)
    ctx.tab._update_ses_hint()
    assert label.isVisible() is True
    assert "solvaris.example" in label.text()

    # Typing an address the snapshot covers clears it, without any save.
    ctx.tab.from_email_input.setText("mara.beispiel@mxmuster.de")
    assert label.isVisible() is False


def test_the_page_has_exactly_one_save(ctx):
    """One dirty flag, one Save. The five per-group buttons are gone, and so is
    the Gemini box, which was app-wide and moved to the Settings tab."""
    assert hasattr(ctx.tab, "save_settings_btn")
    for gone in ("save_title_btn", "save_sender_btn", "save_margins_btn",
                 "save_smtp_btn", "save_ki_intro_profile_btn", "save_gemini_btn"):
        assert not hasattr(ctx.tab, gone), gone


def test_no_app_wide_widget_is_left_on_the_per_firm_page(ctx):
    """The Gemini key pool, model and default phrase belong to every firm."""
    for gone in ("gemini_keys_list", "gemini_model_combo", "gemini_intro_input"):
        assert not hasattr(ctx.tab, gone), gone
    # The firm's own override stays.
    assert hasattr(ctx.tab, "ki_intro_profile_input")

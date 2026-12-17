"""A damaged value in profile.json never stops the app: not on a switch, not at a start."""

from __future__ import annotations

import copy
import json
import os
from collections.abc import Callable
from pathlib import Path

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import pytest  # noqa: E402
from PyQt6 import QtWidgets  # noqa: E402

from config_manager import ConfigManager  # noqa: E402
from shared.app_config import AppConfig  # noqa: E402
from shared.profile_manager import (  # noqa: E402
    ProfileConfigCorrupt,
    ProfileManager,
    ProfileStore,
    ProfileUnreadable,
)
from ui.tabs.company_tab import CompanyTab  # noqa: E402
from ui.tabs.sending_tab import SendingTab  # noqa: E402

_APP = QtWidgets.QApplication.instance() or QtWidgets.QApplication([])

#: No setting has its default, so a default on screen is a replaced value.
FIRM = {
    "id": "firm-id",
    "app_title": "Firm",
    "sender": {"name": "N", "email": "E", "phone": "P", "company": "C", "website": "W"},
    "smtp": {"host": "mail.example", "port": 2525, "user": "U", "password": "PW",
             "from_email": "F", "from_name": "FN", "silent_bcc": ["copy@firm.example"],
             "imap_host": "IH", "imap_user": "IU", "imap_password": "IP"},
    "campaign": {"email_subject": "S", "terminlink": "T", "pdf_count": 0,
                 "letter_1_days_before": 3, "letter_2_days_before": 4,
                 "delay_between_emails": 45, "send_forms_enabled": True},
    "pdf_margins": {"margin_left_mm": 11, "margin_right_mm": 12, "margin_top_p1_mm": 13,
                    "margin_top_p2_mm": 14, "margin_bottom_mm": 15, "address_gap_mm": 16},
    "attachments": ["flyer.pdf"],
}
TEXTS = {
    "app_title": ("app_title_input", "Lead Campaign Platform"),
    **{f"sender.{key}": (f"sender_{key}_input", "") for key in FIRM["sender"]},
    "smtp.host": ("smtp_host_input", ""),
    "smtp.user": ("smtp_user_input", ""),
    "smtp.password": ("smtp_pass_input", ""),
    "smtp.from_email": ("from_email_input", ""),
    "smtp.from_name": ("from_name_input", ""),
    "smtp.silent_bcc": ("silent_bcc_input", ""),
    "smtp.imap_host": ("imap_host_input", ""),
    "smtp.imap_user": ("imap_user_input", ""),
    "smtp.imap_password": ("imap_pass_input", ""),
    "campaign.email_subject": ("email_subject_input",
                               "Zusammenarbeit und Vereinbarung eines Zoom-Meetings"),
    "campaign.terminlink": ("terminlink_input", ""),
}
NUMBERS = {
    "smtp.port": ("smtp_port_input", 587),
    "pdf_margins.margin_left_mm": ("pdf_margin_left_input", 25),
    "pdf_margins.margin_right_mm": ("pdf_margin_right_input", 20),
    "pdf_margins.margin_top_p1_mm": ("pdf_margin_top_p1_input", 50),
    "pdf_margins.margin_top_p2_mm": ("pdf_margin_top_p2_input", 25),
    "pdf_margins.margin_bottom_mm": ("pdf_margin_bottom_input", 28),
    "pdf_margins.address_gap_mm": ("pdf_address_gap_input", 28),
    "campaign.letter_1_days_before": ("letter1_days_spin", 14),
    "campaign.letter_2_days_before": ("letter2_days_spin", 7),
    "campaign.delay_between_emails": ("delay_spin", 120),
}
DEFAULTS = {path: default for path, (_field, default) in {**TEXTS, **NUMBERS}.items()} | {
    "campaign.pdf_count": 2, "attachments": [],
    # Not the default: a submitted form cannot be taken back.
    "campaign.send_forms_enabled": False}
DAMAGE = [None, {"SECRET": 1}, "SECRET \ud800"]
#: Right for a text, not for these.
NUMBER_DAMAGE = ["SECRET", "", float("nan"), float("inf")]


class App:
    """The tabs that show a profile, wired as MainWindow wires them."""

    def __init__(self, folder: Path) -> None:
        from workers.template_loader import TemplateLoader

        self.config = ConfigManager(str(folder / "config.json"))
        loader = TemplateLoader()
        self.profiles = ProfileManager(
            self.config, loader, store=ProfileStore(folder / "profiles"))
        self.profiles.switch_damaged_forms_off()
        self.company = CompanyTab(self.config, loader, self.profiles)
        self.sending = SendingTab(self.config)

    def switch(self, name: str) -> None:
        """What MainWindow._switch_profile does with the profile's values."""
        data = self.profiles.apply_profile(name)
        self.sending.load_campaign_settings(data.get("campaign", {}))
        self.company.refresh_for_profile()

    def shown(self) -> dict:
        """The profile's settings as the fields show them."""
        def field(name: str) -> QtWidgets.QWidget:
            return getattr(self.company, name, None) or getattr(self.sending, name)

        return {
            **{path: field(name).text() for path, (name, _default) in TEXTS.items()},
            **{path: field(name).value() for path, (name, _default) in NUMBERS.items()},
            "campaign.pdf_count": self.sending.pdf_count,
            "campaign.send_forms_enabled": self.sending.send_forms,
            "attachments": self.company._attachments,
        }


@pytest.fixture
def start(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Callable[[], App]:
    """Start the app on a throwaway data folder, as often as needed."""
    import shared.profile_manager as profile_manager
    import workers.template_loader as template_loader
    from shared import attachment_library, paths, signature_builder

    for module in (paths, profile_manager, template_loader, attachment_library,
                   signature_builder):
        monkeypatch.setattr(module, "get_app_data_dir", lambda: tmp_path)
    return lambda: App(tmp_path)


def _write(app: App, profile: object) -> Path:
    path = app.profiles._store.profile_dir("firm") / "profile.json"
    path.write_text(json.dumps(profile), encoding="utf-8")
    return path


def _damaged(path: str, value: object) -> dict:
    profile = copy.deepcopy(FIRM)
    section, _, key = path.rpartition(".")
    (profile[section] if section else profile)[key] = value
    return profile


def test_every_field_shows_the_value_of_a_good_profile(start):
    app = start()
    _write(app, FIRM)
    app.switch("firm")
    shown = app.shown()
    assert not [path for path in DEFAULTS if shown[path] == DEFAULTS[path]]
    assert start().shown() == shown


#: Settings a firm may never have saved; no field shows the last three.
OWN = {"campaign": {"letter_1_days_before": 3, "letter_2_days_before": 4, "pdf_count": 0,
                    "delay_between_emails": 45, "send_forms_enabled": False,
                    "letter_1_date": "2026-11-02", "letter_2_date": "2026-11-09"},
       "smtp": {"imap_port": 143}, "pdf": FIRM["pdf_margins"]}


def _in_config(app: App) -> dict:
    return {section: {key: getattr(getattr(app.config.settings, section), key) for key in values}
            for section, values in OWN.items()}


def test_a_firm_without_own_values_gets_the_defaults(start):
    """It kept those of the firm shown before, pinned letter dates included."""
    defaults = {section: {key: getattr(getattr(AppConfig(), section), key) for key in values}
                for section, values in OWN.items()}
    defaults["campaign"]["send_forms_enabled"] = False  # a form cannot be taken back
    app = start()
    app.config.settings.campaign.work_hours_start = 6
    for profile in ({"id": "firm-id"}, {"id": "firm-id", "smtp": {}, "campaign": {}}):
        _write(app, {"id": "firm-id", "smtp": OWN["smtp"], "campaign": OWN["campaign"],
                     "pdf_margins": OWN["pdf"]})
        app.switch("firm")
        assert _in_config(app) == OWN, "an explicit value stays"
        _write(app, profile)
        app.switch("firm")
        assert _in_config(app) == _in_config(start()) == defaults
        assert app.shown() == start().shown()
        assert app.shown()["campaign.delay_between_emails"] == 120
    assert app.config.settings.campaign.work_hours_start == 6, "no firm has its own"


@pytest.mark.parametrize("path", DEFAULTS)
def test_a_damaged_value_shows_its_default(start, caplog, path):
    app = start()
    _write(app, FIRM)
    app.switch("firm")
    good = app.shown()
    more = NUMBER_DAMAGE if path in NUMBERS else [[None, {}]] if path == "attachments" else []
    for value in DAMAGE + more:
        app.switch("default")
        caplog.clear()
        file = _write(app, _damaged(path, value))
        before = file.read_bytes()
        app.switch("firm")
        assert app.shown() == {**good, path: DEFAULTS[path]}, ascii(value)
        if path != "attachments":  # a list of file names, not a setting
            assert path in caplog.text
        assert "SECRET" not in caplog.text
        assert start().shown() == app.shown(), "the next start, with this firm active"
        assert file.read_bytes() == before


@pytest.mark.parametrize("number", [10**12, 10**400], ids=["large", "huge"])
def test_a_number_no_field_can_hold_shows_the_default(start, number):
    app = start()
    for path in ("smtp.port", "campaign.letter_1_days_before", "campaign.delay_between_emails"):
        _write(app, _damaged(path, number))
        app.switch("firm")
        assert app.shown()[path] == start().shown()[path] == DEFAULTS[path]


@pytest.mark.parametrize("value", [None, "SECRET", 5, ["SECRET"]])
@pytest.mark.parametrize("section", ["sender", "smtp", "campaign", "pdf_margins"])
def test_a_damaged_section_shows_its_defaults(start, caplog, section, value):
    """Also where the previous firm left values of its own."""
    app = start()
    _write(app, FIRM)
    app.switch("firm")
    good = app.shown()
    _write(app, _damaged(section, value))
    app.switch("firm")
    expected = {path: DEFAULTS[path] if path.startswith(f"{section}.") else shown
                for path, shown in good.items()}
    if section == "campaign":
        expected["campaign.email_subject"] = ""  # as for a profile without one
    assert app.shown() == start().shown() == expected
    assert section in caplog.text and "SECRET" not in caplog.text

    before = app.profiles._store.read_json("firm")
    app.profiles.save_smtp("firm", {}, {})
    assert app.profiles._store.read_json("firm") == before, "nothing to save"
    app.profiles.save_smtp("firm", {"host": "new.example"}, {"terminlink": "new"})
    app.profiles.save_campaign_settings("firm", {"delay_between_emails": 60})
    app.switch("firm")
    assert app.shown()["smtp.host"] == "new.example", "saving repairs the profile"
    assert app.sending.send_forms is (section != "campaign"), "the user has not ticked it"


@pytest.mark.parametrize("value", [None, "", "SECRET", [], {}, 5])
@pytest.mark.parametrize("path", ["campaign", "campaign.send_forms_enabled"])
def test_damaged_while_the_app_was_closed_means_no_contact_forms(start, path, value):
    """config.json still says on, from before the damage."""
    app = start()
    _write(app, FIRM)
    app.switch("firm")
    assert start().sending.send_forms
    _write(app, _damaged(path, value))
    assert not start().sending.send_forms  # a section without the key too


@pytest.mark.parametrize("profile", [None, "SECRET", 5, [], ["SECRET"]])
def test_a_file_without_a_profile_is_a_corrupt_one(start, profile):
    app = start()
    file = _write(app, profile)
    before = file.read_bytes()
    app.switch("firm")
    assert start().shown()["smtp.port"] == 587
    with pytest.raises(ProfileUnreadable):
        app.profiles.load_profile_for_sending("firm")
    with pytest.raises(ProfileConfigCorrupt):
        app.profiles.save_smtp("firm", {}, {})
    assert file.read_bytes() == before


@pytest.mark.parametrize("profile_id", [5, ["SECRET"], {"SECRET": 1}])
def test_a_damaged_id_is_no_profile_to_send_for(start, caplog, profile_id):
    """The id names the tables that say who was already written to."""
    app = start()
    file = _write(app, _damaged("id", profile_id))
    before = file.read_bytes()
    app.switch("firm")
    assert app.profiles.get_profile_id("firm") == "firm"
    assert app.profiles.fix_duplicate_profile_ids() == []
    with pytest.raises(ProfileUnreadable):
        app.profiles.load_profile_for_sending("firm")
    assert file.read_bytes() == before and "SECRET" not in caplog.text


def test_a_mail_gets_the_values_of_the_file(start):
    """A default is no substitute for a damaged login: the send fails, as before."""
    app = start()
    for section, key, value in (("smtp", "port", "x"), ("smtp", "from_name", []),
                                ("campaign", "delay_between_emails", "x")):
        _write(app, _damaged(f"{section}.{key}", value))
        assert app.profiles.load_profile_for_sending("firm")[section][key] == value


def test_a_damaged_old_login_key_does_not_stop_the_next_start(start):
    """``smtp.username`` becomes ``smtp.user`` when config.json is loaded."""
    app = start()
    profile = _damaged("smtp.username", ["SECRET"])
    profile["smtp"]["user"] = ""
    _write(app, profile)
    app.switch("firm")
    assert start().shown()["smtp.user"] == ""


# --------------------------------------------------------------------------- #
# The default profile, made from what config.json held before profiles existed
# --------------------------------------------------------------------------- #

#: What a profile of an older installation never had to save, since config.json kept it.
KEPT = {"campaign": {key: value for key, value in OWN["campaign"].items()
                     if key != "send_forms_enabled"},
        "smtp": {"imap_port": 143, "silent_bcc": ["copy@firm.example"], "imap_host": "IH"},
        "pdf": FIRM["pdf_margins"]}


def _config_of_the_app(folder: Path, active: str) -> None:
    """config.json of an app that has kept its values there."""
    (folder / "config.json").write_text(json.dumps({
        "active_profile": active, "campaign": KEPT["campaign"],
        "smtp": {**KEPT["smtp"], "user": "U", "password": "PW"}, "pdf": KEPT["pdf"],
        "contact_forms": {"sender": {"phone": "P"}}}), encoding="utf-8")


def _kept(app: App) -> dict:
    return {section: {key: getattr(getattr(app.config.settings, section), key) for key in values}
            for section, values in KEPT.items()}


def test_the_default_profile_keeps_the_values_of_the_app(start, tmp_path):
    """They became the defaults after a switch to another firm and back."""
    _config_of_the_app(tmp_path, "default")
    app = start()
    _write(app, {"id": "firm-id"})
    app.switch("firm")
    app.switch("default")
    assert _kept(app) == _kept(start()) == KEPT
    assert app.config.settings.contact_forms.sender.phone == "P"


def test_a_default_profile_made_while_another_firm_is_active_gets_none_of_its_values(
    start, tmp_path
):
    """Its login, its numbers and its logo stay its own."""
    _config_of_the_app(tmp_path, "firm")
    (tmp_path / "profiles" / "firm").mkdir(parents=True)
    (tmp_path / "profiles" / "firm" / "profile.json").write_text('{"id": "firm-id"}')
    (tmp_path / "assets").mkdir()
    (tmp_path / "assets" / "header_logo.png").write_bytes(b"logo of the firm")
    app = start()
    default = app.profiles.profiles_dir / "default"
    text = (default / "profile.json").read_text(encoding="utf-8")
    assert not [value for value in ('"U"', '"PW"', '"P"', "143", "45", "copy@")
                if value in text]
    assert (default / "header_logo.png").read_bytes() != b"logo of the firm"


@pytest.mark.parametrize("other_firm", [False, True])
def test_an_old_default_profile_gets_back_what_it_lacks(start, tmp_path, other_firm):
    """Only while it is the only one: else config.json may hold another firm's values."""
    _config_of_the_app(tmp_path, "default")
    default = tmp_path / "profiles" / "default"
    default.mkdir(parents=True)
    old = {"id": "default-id", "campaign": {"email_subject": "S", "terminlink": "T"}}
    (default / "profile.json").write_text(json.dumps(old), encoding="utf-8")
    if other_firm:
        (tmp_path / "profiles" / "firm").mkdir()
        (tmp_path / "profiles" / "firm" / "profile.json").write_text('{"id": "firm-id"}')
    app = start()
    app.switch("default")
    saved = json.loads((default / "profile.json").read_text(encoding="utf-8"))
    assert saved["campaign"]["email_subject"] == "S"
    assert (saved == old) is other_firm
    assert (_kept(app) == KEPT) is not other_firm


# --------------------------------------------------------------------------- #
# Contact forms: only a profile that saved the switch on has them on
# --------------------------------------------------------------------------- #

@pytest.mark.parametrize("profile", [
    {"id": "firm-id"}, {"id": "firm-id", "campaign": {"email_subject": "S"}},
    "{not json", "", None, 5,
], ids=["no campaign", "never saved", "damaged file", "empty file", "null", "a number"])
def test_contact_forms_a_profile_never_switched_on_are_off(start, profile):
    """It inherited the switch of the firm shown before, or of the defaults."""
    app = start()
    _write(app, FIRM)
    app.switch("firm")
    assert app.sending.send_forms and start().sending.send_forms
    path = app.profiles._store.profile_dir("firm") / "profile.json"
    path.write_text(profile if isinstance(profile, str) else json.dumps(profile),
                    encoding="utf-8")
    (path.parent / "profile.json.bak").unlink(missing_ok=True)
    assert not start().sending.send_forms, "at the start of the app"
    app.switch("firm")
    assert not app.sending.send_forms and not app.config.settings.campaign.send_forms_enabled


def test_contact_forms_a_profile_switched_on_stay_on(start):
    app = start()
    _write(app, {"id": "firm-id", "campaign": {"send_forms_enabled": True}})
    app.switch("firm")
    assert app.sending.send_forms and start().sending.send_forms


def test_a_default_profile_made_from_the_config_has_no_contact_forms(start, tmp_path):
    """config.json cannot tell a saved switch from its default, which is on."""
    _config_of_the_app(tmp_path, "default")
    config = json.loads((tmp_path / "config.json").read_text(encoding="utf-8"))
    config["campaign"]["send_forms_enabled"] = True
    (tmp_path / "config.json").write_text(json.dumps(config), encoding="utf-8")
    app = start()
    saved = json.loads((app.profiles.profiles_dir / "default" / "profile.json").read_text(
        encoding="utf-8"))
    assert "send_forms_enabled" not in saved["campaign"]
    assert not app.sending.send_forms and not start().sending.send_forms


def test_a_new_firm_gets_no_other_firms_letterhead(start):
    """Its letters went out on the letterhead of the firm active when it was made."""
    app = start()
    _write(app, FIRM)
    firm = app.profiles.profiles_dir / "firm"
    for blank in ("pdf_blank_1.pdf", "pdf_blank_2.pdf"):
        (firm / blank).write_bytes(b"%PDF letterhead of the firm")
    app.switch("firm")
    app.profiles.create_profile("new firm")
    assert not list((app.profiles.profiles_dir / "new firm").glob("pdf_blank_*"))


def test_new_profile_in_the_company_tab_takes_nothing_of_the_active_firm(start, monkeypatch):
    """It copied the letterhead, the logo, the login, the mailbox and the contact forms."""
    from workers.template_loader import TemplateLoader

    app = start()
    _write(app, FIRM)
    firm = app.profiles.profiles_dir / "firm"
    for own in ("pdf_blank_1.pdf", "pdf_blank_2.pdf", "header_logo.png", "signature.html",
                "email_1.txt", "address.txt"):
        (firm / own).write_bytes(b"of the firm")
    app.switch("firm")
    monkeypatch.setattr(QtWidgets.QInputDialog, "getText", lambda *_args: ("Firma B", True))
    app.company._new_profile()
    new = app.profiles.profiles_dir / "Firma B"
    bundled = TemplateLoader().bundled_dir / "default"
    assert sorted(path.name for path in new.iterdir() if path.suffix != ".bak") == sorted(
        ["profile.json", "signature.html", *(path.name for path in bundled.glob("*.txt"))])
    assert all((new / path.name).read_bytes() == path.read_bytes()
               for path in bundled.glob("*.txt"))
    app.switch("Firma B")
    assert app.shown() == DEFAULTS | {"campaign.email_subject": ""}  # a blank profile
    assert app.profiles.get_profile_id("Firma B") != "firm-id"

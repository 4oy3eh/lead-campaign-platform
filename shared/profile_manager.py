#!/usr/bin/env python3
"""
ProfileManager – Company profile storage and switching.

Each profile lives in:
  <app_data_dir>/profiles/<name>/
    profile.json        – app_title + sender + smtp + campaign extras
                          + "wz" (target WZ 2025 industries)
    header_logo.png     – company logo
    address.txt         – PDF recipient address block
    footer.txt          – PDF footer template
    email_1/2.txt       – email campaign templates
    letter_1/2.txt      – physical letter templates
    contact_*.txt       – contact form templates

Each profile directory is also a TemplateLoader template set, so
switching the active profile automatically switches the templates used
for campaign generation.

The active profile is stored as ``active_profile`` in the main config.json.

Architecture
------------
ProfileStore   — all file I/O (read/write JSON, copy files, list dirs).
               Can be replaced with a mock in tests.
ProfileManager — business logic only; delegates every file operation to
               ProfileStore and never touches the filesystem directly.
"""

import json
import logging
import shutil
import uuid
from pathlib import Path
from typing import Dict, List, Optional

from pydantic import ValidationError

from shared.paths import get_app_data_dir, get_resource_path
from shared.app_config import (
    CampaignConfig,
    CompanyConfig,
    ConfigSection,
    FormSenderConfig,
    PdfConfig,
    SmtpConfig,
)
from shared.atomic_io import read_json_resilient, write_json_atomic, write_text_atomic
from shared.campaign_settings import BACKEND_SES
from shared.ki_intro import PROFILE_KEY as KI_INTRO_PROFILE_KEY
from shared.lead_mode import DEFAULT_LEAD_MODE
from shared.wz_assignment import SECTION_KEY as WZ_SECTION_KEY
from shared.wz_assignment import ERROR_CORRUPT_FILE, WZAssignment, invalid, parse_section

logger = logging.getLogger(__name__)

DEFAULT_APP_TITLE = "Lead Campaign Platform"


class ProfileConfigCorrupt(RuntimeError):
    """A profile.json exists but cannot be parsed, so it must not be written.

    Raised by :meth:`ProfileStore.read_json_for_update` to stop a read-modify-write
    from turning an unreadable file into an almost empty one. The message is shown
    to the user by the Save buttons, so it names the profile and what to restore.

    Args:
        name: Profile whose profile.json is unreadable.
    """

    def __init__(self, name: str) -> None:
        self.profile_name = name
        super().__init__(
            f"profile.json for '{name}' is corrupt — nothing was saved, because "
            f"saving would replace the profile instead of updating it. Restore it "
            f"from the quarantined .corrupt file or from profile.json.bak, then "
            f"try again."
        )


class ProfileUnreadable(RuntimeError):
    """A profile's data cannot be read, so nothing may be sent for it.

    Args:
        name: Profile whose profile.json is missing, damaged or empty.
    """

    def __init__(self, name: str) -> None:
        super().__init__(f"profile.json of '{name}' is missing, damaged or empty. "
                         f"Nothing is sent for this profile.")


#: The sections of profile.json that are mirrored into the main config.
_SECTIONS: Dict[str, type[ConfigSection]] = {
    "sender": FormSenderConfig,
    "smtp": SmtpConfig,
    "campaign": CampaignConfig,
    "pdf_margins": PdfConfig,
}
#: Campaign settings no profile has of its own.
_APP_WIDE = {"followup_reminder_days", "work_hours_start", "work_hours_end"}
#: Campaign settings whose default is not safe for a damaged value: a submitted
#: contact form cannot be taken back.
_WHEN_DAMAGED = {"send_forms_enabled": False}


def _is_profile_id(value: object) -> bool:
    """Can *value* name a profile's tables? None means the legacy base tables."""
    return value is None or isinstance(value, str)


def _merge_section(data: Dict, key: str, values: Dict) -> None:
    """Merge *values*, if any, into a section of profile.json; a damaged one is replaced."""
    if not values:
        return
    section = data.get(key, {})
    if not isinstance(section, dict):
        section = _WHEN_DAMAGED if key == "campaign" else {}
    data[key] = {**section, **values}


def _is_storable(value: object) -> bool:
    """Can config.json hold *value* and a Qt field show it?

    Not a lone surrogate, NaN, infinity or a number beyond 32 bits.
    """
    try:
        json.dumps(value, ensure_ascii=False, allow_nan=False).encode()
    except ValueError:
        return False
    return not isinstance(value, int) or abs(value) < 2**31


def _put(section: ConfigSection, key: str, value: object) -> bool:
    """Set a value of a profile; False when it is damaged or an unexpected null."""
    try:
        section.put(key, value)
    except ValidationError:
        return False
    stored = section.child(key)
    return _is_storable(stored) and (value is not None or stored is None)


def _checked(model: type[ConfigSection], values: Dict, prefix: str = "") -> Dict:
    """Replace every damaged value of a profile section by the setting's default.

    Contact forms are off instead (:data:`_WHEN_DAMAGED`).

    Args:
        model: The settings the section is mirrored into.
        values: The section; keys unknown to *model* are kept.
        prefix: What the log puts before the key.

    Returns:
        The same keys with values that fit; ``null`` counts as damaged.
    """
    section = model()
    for key, value in values.items():
        if not _put(section, key, value):
            logger.warning("Profile value %s%s is not usable; using the default", prefix, key)
            section.put(key, _WHEN_DAMAGED.get(key))
    return {key: section.child(key) for key in values}


def _blank_profile() -> Dict:
    """profile.json of a new profile that copies no other."""
    return {
        "app_title": DEFAULT_APP_TITLE,
        "sender":    {"name": "", "email": "", "phone": "", "company": "", "website": ""},
        "smtp":      {"host": "", "port": 587, "user": "", "password": "",
                      "from_email": "", "from_name": ""},
        "campaign":  {"email_subject": "", "terminlink": "", "pdf_count": 2,
                      "lead_mode": DEFAULT_LEAD_MODE},
        "attachments": [],
    }


def _strip_return_address_header(content: str) -> Optional[str]:
    """Return *content* without its legacy return-address header, or None.

    The header shape is placeholder-free line(s) followed by a blank line —
    what address.txt shipped with before the return address moved into the PDF
    blank letterhead.

    Args:
        content: Full address.txt text.

    Returns:
        The corrected text, or None when there is no header to remove (so the
        caller can skip the write).
    """
    lines = content.splitlines()
    blank_at = next((i for i, ln in enumerate(lines) if not ln.strip()), None)
    if blank_at is None or blank_at == 0:
        return None
    if any("{" in ln for ln in lines[:blank_at]):
        return None
    body = "\n".join(lines[blank_at + 1:]).strip()
    return body + "\n" if body else None

# All template files that live in each profile directory
_ALL_TEMPLATE_FILES = [
    "email_1.txt", "email_2.txt",
    "letter_1.txt", "letter_2.txt",
    "contact_short.txt", "contact_medium.txt", "contact_long.txt", "contact_max.txt",
    "address.txt", "footer.txt",
]


# =============================================================================
# PROFILE STORE  — pure file I/O, no business logic
# =============================================================================

class ProfileStore:
    """Low-level file I/O layer for profile directories.

    All filesystem access for profiles is centralised here.
    ProfileManager uses this as its only I/O dependency, making both
    classes independently testable — ProfileStore via filesystem tests,
    ProfileManager via a mock store.

    Args:
        profiles_dir: Root directory that contains one sub-directory per profile.
    """

    def __init__(self, profiles_dir: Path) -> None:
        self.profiles_dir = profiles_dir

    # ------------------------------------------------------------------
    # Directory helpers
    # ------------------------------------------------------------------

    def profile_dir(self, name: str) -> Path:
        """Return the profile directory path, creating it if it does not exist."""
        pd = self.profiles_dir / name
        pd.mkdir(parents=True, exist_ok=True)
        return pd

    def profile_exists(self, name: str) -> bool:
        """Return True if the profile directory exists."""
        return (self.profiles_dir / name).is_dir()

    def is_profile(self, name: str, profile_id: Optional[str]) -> bool:
        """Is *name* still the profile a run started with?

        Args:
            name: Profile directory name; a rename can give it to another profile.
            profile_id: UUID of the run's profile, None when it had none.
        """
        return self.profile_exists(name) and (
            profile_id is None or profile_id == self.read_json(name).get("id"))

    def list_profiles(self) -> List[str]:
        """Return sorted list of profile names (directory names under profiles_dir)."""
        if not self.profiles_dir.exists():
            return []
        return sorted(d.name for d in self.profiles_dir.iterdir() if d.is_dir())

    # ------------------------------------------------------------------
    # JSON (profile.json)
    # ------------------------------------------------------------------

    def read_json(self, name: str) -> dict:
        """Read profile.json for *name*; return empty dict if missing or corrupt.

        Corruption is never hidden: a bad profile.json is quarantined and, if a
        ``.bak`` exists, transparently recovered. Use :meth:`read_json_status`
        when the caller must know whether an empty result means "missing" (safe
        to create) vs "corrupt" (must NOT be overwritten).
        """
        data, _status = self.read_json_status(name)
        return data

    def read_json_status(self, name: str) -> tuple[dict, str]:
        """Like :meth:`read_json` but also return the read status.

        Status is one of ``ok`` / ``missing`` / ``recovered`` / ``corrupt``
        (see :func:`shared.atomic_io.read_json_resilient`).
        """
        cfg_file = self.profiles_dir / name / "profile.json"
        data, status = read_json_resilient(cfg_file)
        if not isinstance(data, dict):
            logger.error("%s holds no profile, only a single value or a list", cfg_file)
            return {}, "corrupt"
        return data, status

    def read_json_for_update(self, name: str) -> dict:
        """Read profile.json for a read-modify-write, refusing a corrupt file.

        Every ``save_*`` mutator reads the file, replaces one section and writes
        the result back. Reading a corrupt file through :meth:`read_json` hands
        them an empty dict, so the write does not update the profile — it
        replaces it, dropping ``smtp``, ``sender``, ``campaign`` and the ``id``
        every per-profile database table is keyed by. The bad bytes are already
        quarantined by the resilient reader, so the only thing left to lose at
        that point is the profile itself.

        Args:
            name: Profile name.

        Returns:
            The profile data; an empty dict when the file is merely missing,
            which is the normal case for a profile being created.

        Raises:
            ProfileConfigCorrupt: The file exists and could not be parsed. The
                caller must not write; the Save buttons turn this into a message
                that names the profile and the file to restore.
        """
        data, status = self.read_json_status(name)
        if status == "corrupt":
            raise ProfileConfigCorrupt(name)
        return data

    def write_json(self, name: str, data: dict) -> None:
        """Atomically write *data* to profile.json (keeps a .bak of the old file)."""
        cfg_file = self.profile_dir(name) / "profile.json"
        write_json_atomic(cfg_file, data)

    # ------------------------------------------------------------------
    # Text files (address.txt, footer.txt, …)
    # ------------------------------------------------------------------

    def read_text(self, name: str, filename: str) -> str:
        """Read a text file from the profile directory; return '' if missing."""
        path = self.profiles_dir / name / filename
        if path.exists():
            return path.read_text(encoding="utf-8")
        return ""

    def write_text(self, name: str, filename: str, content: str) -> None:
        """Atomically write *content* to *filename* inside the profile directory."""
        write_text_atomic(self.profile_dir(name) / filename, content)

    # ------------------------------------------------------------------
    # Binary / arbitrary files
    # ------------------------------------------------------------------

    def file_path(self, name: str, filename: str) -> Optional[Path]:
        """Return the path to *filename* inside the profile dir, or None if absent."""
        p = self.profiles_dir / name / filename
        return p if p.exists() else None

    def copy_file(self, src: str, name: str, dest_filename: str) -> None:
        """Copy an external file *src* into the profile directory as *dest_filename*."""
        shutil.copy2(src, str(self.profile_dir(name) / dest_filename))

    # ------------------------------------------------------------------
    # Lifecycle
    # ------------------------------------------------------------------

    def delete(self, name: str) -> None:
        """Remove the profile directory and all its contents."""
        pd = self.profiles_dir / name
        if pd.exists():
            shutil.rmtree(str(pd))

    def rename(self, old_name: str, new_name: str) -> None:
        """Rename the profile directory from *old_name* to *new_name*."""
        (self.profiles_dir / old_name).rename(self.profiles_dir / new_name)


# =============================================================================
# PROFILE MANAGER  — business logic, delegates all I/O to ProfileStore
# =============================================================================

class ProfileManager:
    """Create, load, save, delete and apply company profiles.

    Args:
        config: Application ConfigManager instance.
        template_loader: TemplateLoader instance shared with the rest of the app.
        store: Optional ProfileStore override (useful in tests).
    """

    # Lazy per-instance name → UUID cache (see _ids); class-level default keeps
    # instances built without __init__ (tests) working.
    _id_cache: Optional[Dict[str, str]] = None

    def __init__(self, config, template_loader, store: Optional[ProfileStore] = None) -> None:
        self.config = config
        self.template_loader = template_loader
        self._store = store or ProfileStore(get_app_data_dir() / "profiles")
        self._id_cache = {}

        # Guarantee at least one profile exists
        self._ensure_default_profile()

        # One-time correction of address.txt files written before the return
        # address moved into the PDF blank letterhead.
        self._migrate_address_templates()

        # Reload template loader so all profile dirs are visible as template sets
        try:
            self.template_loader.reload()
            active = self.get_active_profile()
            sets = self.template_loader.list_template_sets()
            if active in sets:
                self.template_loader.set_active_set(active)
            elif sets:
                self.template_loader.set_active_set(sets[0])
        except Exception as e:
            logger.warning(f"Could not sync template loader with active profile: {e}")

    # Backward-compatible alias — many callers read .profiles_dir directly
    @property
    def profiles_dir(self) -> Path:
        return self._store.profiles_dir

    # =========================================================================
    # INITIALIZATION
    # =========================================================================

    def _ensure_default_profile(self) -> None:
        """Create 'default' profile from current app state if it doesn't exist."""
        if not self._store.profile_exists("default"):
            try:
                self._init_profile_from_current("default")
                logger.info("✅ Default profile created from current app state")
            except Exception as e:
                logger.warning(f"Could not initialize default profile: {e}")
        elif self._store.list_profiles() == ["default"] and self._config_is_defaults():
            self._restore_default_profile()

    def _config_is_defaults(self) -> bool:
        """Do the values in the main config belong to the 'default' profile?

        They are the active profile's: before profiles existed, the app's own.
        """
        return self.get_active_profile() in ("", "default")

    def _config_values(self) -> Dict:
        """The main config's values a profile keeps, as profile.json sections.

        Contact forms are left out: a profile that never saved the switch has
        them off, and the config cannot tell a saved value from a default.
        """
        settings = self.config.settings
        return {
            "app_title": settings.company.app_title,
            "sender": settings.contact_forms.sender.model_dump(),
            "smtp": settings.smtp.model_dump(),
            "campaign": settings.campaign.model_dump(
                exclude=_APP_WIDE | {"send_forms_enabled"}),
            "pdf_margins": settings.pdf.model_dump(),
        }

    def _restore_default_profile(self) -> None:
        """Give an old 'default' profile the values it never had to save.

        In older installations a value missing from profile.json stayed in the
        main config, which now holds defaults for it. Only while 'default' is the
        only profile and active: then the config holds its values and no
        other firm's. A file that cannot be read is left alone.
        """
        try:
            data = self._store.read_json_for_update("default")
        except ProfileConfigCorrupt as exc:
            logger.warning(f"Default profile not completed: {exc}")
            return
        if not data:
            return
        completed = {**self._config_values(), **data}
        for key, section in self._config_values().items():
            if isinstance(section, dict) and isinstance(data.get(key), dict):
                completed[key] = {**section, **data[key]}
        if completed != data:
            self._store.write_json("default", completed)
            logger.info("Default profile completed with the values of the main config")

    def _migrate_address_templates(self) -> None:
        """Strip the return-address header from every profile's address.txt, once.

        address.txt used to open with the firm's own postal address followed by
        a blank line; the return address now lives in the PDF blank letterhead,
        and the PDF generator prints address.txt verbatim. A profile that still
        carries the header would print somebody else's postal address inside the
        recipient block, so it is rewritten in place — once, since the corrected
        file no longer matches the pattern.

        A header is recognised only as placeholder-free line(s) followed by a
        blank line. Anything else — including a fully static recipient block a
        user wrote — is left untouched.
        """
        for name in self._store.list_profiles():
            try:
                content = self._store.read_text(name, "address.txt")
                fixed = _strip_return_address_header(content)
                if fixed is not None:
                    self._store.write_text(name, "address.txt", fixed)
                    logger.info(
                        f"Migrated address.txt for profile '{name}': "
                        "dropped the legacy return-address header"
                    )
            except OSError as exc:
                logger.warning(f"Could not migrate address.txt for '{name}': {exc}")

    def _init_profile_from_current(self, name: str) -> None:
        """Seed a new profile from the current global config and bundled templates.

        The config's values are copied only when they are the app's own, from
        before profiles existed. While another firm is active they are that
        firm's, and the profile starts blank, as :meth:`create_profile` makes it.
        """
        own = self._config_is_defaults()
        self._store.write_json(name, self._config_values() if own else _blank_profile())

        # Logo – the app's own (user-writable location), else the bundled one
        user_logo = get_app_data_dir() / "assets" / "header_logo.png"
        bundled = get_resource_path("assets/header_logo.png")
        src_logo = user_logo if own and user_logo.exists() else bundled
        if Path(str(src_logo)).exists():
            self._store.copy_file(str(src_logo), name, "header_logo.png")

        # Templates – seed from bundled default (read-only resource)
        bundled_default = self.template_loader.bundled_dir / "default"
        for fname in _ALL_TEMPLATE_FILES + ["signature.html"]:
            src = bundled_default / fname
            if src.exists():
                self._store.copy_file(str(src), name, fname)

    # =========================================================================
    # QUERY
    # =========================================================================

    def list_profiles(self) -> List[str]:
        names = self._store.list_profiles()
        return names or ["default"]

    def get_active_profile(self) -> str:
        return self.config.settings.active_profile

    def load_profile(self, name: str) -> Dict:
        """Return a dict with all profile fields (safe defaults if files missing)."""
        return self._with_defaults(name, self._store.read_json(name))

    def load_profile_for_sending(self, name: str) -> Dict:
        """:meth:`load_profile` for a mail: defaults are no substitute for a profile.

        Returns:
            The profile with its ``id``, None when profile.json holds none.

        Raises:
            ProfileUnreadable: profile.json is missing, damaged without a usable
                ``.bak``, or holds nothing but the id that
                :meth:`get_profile_id` gives a directory without the file.
        """
        loaded = self._store.read_json(name)
        if not loaded.keys() - {"id"} or not _is_profile_id(loaded.get("id")):
            raise ProfileUnreadable(name)
        return {**self._with_defaults(name, loaded), "id": loaded.get("id")}

    def load_profile_for_display(self, name: str) -> Dict:
        """:meth:`load_profile` for the GUI: every value has its setting's type.

        profile.json is not checked when it is read. A missing or damaged value
        is replaced by the setting's default here, never by what the previous
        profile left in the config, and the file stays as it is. Not for
        sending: a default is no substitute for a damaged login.

        Returns:
            The profile with its ``pdf_margins``.
        """
        loaded = self._store.read_json(name)
        data = self._with_defaults(name, loaded)
        data["pdf_margins"] = self.get_pdf_margins(name)
        data["app_title"] = _checked(
            CompanyConfig, {"app_title": data["app_title"]})["app_title"]
        for key, model in _SECTIONS.items():
            if not isinstance(loaded.get(key, {}), dict):
                logger.warning("Profile value %s is not usable; using the defaults", key)
                data[key] = dict.fromkeys(model.model_fields.keys() - _APP_WIDE) | data[key]
            data[key] = {**model().model_dump(exclude=_APP_WIDE),
                         **_checked(model, data[key], f"{key}.")}
        data["attachments"] = [item for item in data["attachments"] if isinstance(item, str)]
        return data

    def switch_damaged_forms_off(self) -> None:
        """Switch contact forms off unless the active profile saved them on.

        For the start of the app: config.json still holds what was mirrored
        there before the profile was damaged, or from the firm shown before.
        A setting the profile never saved, a damaged one and a damaged file
        all mean off.
        """
        key = "send_forms_enabled"
        campaign = self._store.read_json(self.get_active_profile()).get("campaign", {})
        if not isinstance(campaign, dict):
            campaign = {key: None}
        if key not in campaign or not _put(CampaignConfig(), key, campaign[key]):
            self.config.settings.campaign.send_forms_enabled = False

    @staticmethod
    def has_damaged_login(profile: Dict, backend: str) -> bool:
        """Would :meth:`load_profile_for_display` send with another login than *profile*'s?

        Args:
            profile: From :meth:`load_profile_for_sending`.
            backend: Amazon SES (``BACKEND_SES``) uses the sender address only.

        Returns:
            True when a value *backend* sends with is damaged. A null text is an
            empty one; a null port is damaged, as in a campaign.
        """
        section, smtp = SmtpConfig(), profile["smtp"]
        keys = ["from_email", "from_name"]
        if backend != BACKEND_SES:
            keys += ["port", "host", "user", "password"]
        return not all(_put(section, key, smtp[key]) for key in keys
                       if key == "port" or smtp[key] is not None)

    def _with_defaults(self, name: str, loaded: Dict) -> Dict:
        """The profile's fields: *loaded* (profile.json) over the defaults."""
        # Every smtp key apply_profile() mirrors into the global config needs a
        # default here: a key missing from profile.json would otherwise leave
        # the PREVIOUS profile's value standing — e.g. firm A's Silent BCC
        # receiving firm B's followups, or firm A's reply mailbox being read.
        data: Dict = {
            "app_title": DEFAULT_APP_TITLE,
            "sender":    {"name": "", "email": "", "phone": "", "company": "", "website": ""},
            "smtp":      {"host": "", "port": 587, "user": "", "password": "",
                          "from_email": "", "from_name": "", "silent_bcc": [],
                          "imap_host": "", "imap_user": "", "imap_password": ""},
            # lead_mode defaulted here on purpose, not only in create_profile:
            # apply_profile mirrors this section key by key into the global
            # config, so a profile.json written before the setting existed
            # would leave the PREVIOUS profile's mode standing.
            "campaign":  {"email_subject": "", "terminlink": "", "pdf_count": 2,
                          "lead_mode": DEFAULT_LEAD_MODE,
                          # Never saved: off. A submitted form cannot be taken back.
                          **_WHEN_DAMAGED},
            "attachments": [],
            "address":   "",
            "footer":    "",
            "logo_path": "",
        }

        if loaded:
            if "app_title" in loaded:
                data["app_title"] = loaded["app_title"]
            if "sender" in loaded and isinstance(loaded["sender"], dict):
                data["sender"].update(loaded["sender"])
            if "smtp" in loaded and isinstance(loaded["smtp"], dict):
                data["smtp"].update(loaded["smtp"])
            if "campaign" in loaded and isinstance(loaded["campaign"], dict):
                data["campaign"].update(loaded["campaign"])
            if isinstance(loaded.get("attachments"), list):
                data["attachments"] = list(loaded["attachments"])

        data["address"] = self._store.read_text(name, "address.txt")
        data["footer"]  = self._store.read_text(name, "footer.txt")

        logo = self._store.file_path(name, "header_logo.png")
        data["logo_path"] = str(logo) if logo else ""

        return data

    # =========================================================================
    # SAVE (individual sections → profile.json only)
    # =========================================================================

    def save_config(self, name: str, app_title: str, sender: Dict) -> None:
        """Save app_title + sender; preserve smtp/campaign already in profile.json."""
        data = self._store.read_json_for_update(name)
        data["app_title"] = app_title
        data["sender"]    = sender
        self._store.write_json(name, data)

    def save_smtp(self, name: str, smtp: Dict, campaign: Dict) -> None:
        """Save smtp + campaign extras; preserve app_title/sender already in profile.json.

        Both sections are merged instead of replaced, so keys a caller does not
        know about (e.g. ``silent_bcc``, ``imap_port``) are not wiped.
        """
        data = self._store.read_json_for_update(name)
        _merge_section(data, "smtp", smtp)
        _merge_section(data, "campaign", campaign)
        self._store.write_json(name, data)

    def save_campaign_settings(self, name: str, settings: Dict) -> None:
        """Merge campaign timing/delivery settings into profile.json.

        Args:
            name: Profile directory name.
            settings: Dict with keys like letter_1_days_before, delay_between_emails, etc.
        """
        data = self._store.read_json_for_update(name)
        _merge_section(data, "campaign", settings)
        self._store.write_json(name, data)

    def save_attachments(self, name: str, attachments: List[str]) -> None:
        """Persist the firm's chosen static-attachment basenames to profile.json.

        Args:
            name: Profile directory name.
            attachments: Library basenames to attach to campaign emails.
        """
        data = self._store.read_json_for_update(name)
        data["attachments"] = list(attachments)
        self._store.write_json(name, data)

    def get_attachment_paths(self, name: str) -> List[str]:
        """Resolve the firm's static attachments to absolute library paths.

        Missing files (deleted from the shared library) are silently skipped.
        """
        from shared.attachment_library import AttachmentLibrary

        names = self.load_profile(name).get("attachments", [])
        return AttachmentLibrary().resolve(names)

    # Keys that bulk updates must never overwrite (DB identity, visually
    # tuned PDF values). Used by update_profile_fields (Excel import).
    _PROTECTED_KEYS = ("id", "pdf_margins", "pdf_use_blank_overlay")

    def update_profile_fields(self, name: str, updates: Dict) -> None:
        """Merge *updates* into profile.json without touching other keys.

        Section values (dicts) are merged key-by-key into the existing
        section; scalar values replace the top-level key. Protected keys
        (``id``, ``pdf_margins``, ``pdf_use_blank_overlay``) are ignored.

        Args:
            name: Profile directory name.
            updates: e.g. ``{"smtp": {"host": "..."}, "app_title": "..."}``.

        Raises:
            ValueError: If the profile does not exist.
        """
        if not self._store.profile_exists(name):
            raise ValueError(f"Profile '{name}' not found")
        data = self._store.read_json_for_update(name)
        for key, value in updates.items():
            if key in self._PROTECTED_KEYS:
                logger.warning(f"update_profile_fields: ignoring protected key '{key}'")
                continue
            if isinstance(value, dict):
                _merge_section(data, key, value)
            else:
                data[key] = value
        self._store.write_json(name, data)

    def get_template_text(self, name: str, filename: str) -> str:
        """Return the content of a template file inside the profile, or ''.

        Args:
            name: Profile directory name.
            filename: Template file name (e.g. ``email_1.txt``); must be one
                of the known per-profile template files.

        Raises:
            ValueError: If *filename* is not a known template file.
        """
        if filename not in _ALL_TEMPLATE_FILES:
            raise ValueError(f"Not a known template file: {filename!r}")
        return self._store.read_text(name, filename)

    def save_template_text(self, name: str, filename: str, content: str) -> None:
        """Write a template text file into the profile directory.

        Used by the Excel import (template path columns). The active
        profile's campaign generation picks the change up on the next
        apply/reload — callers switching the live profile must re-apply.

        Args:
            name: Profile directory name.
            filename: Template file name (e.g. ``email_1.txt``); must be one
                of the known per-profile template files.
            content: Full template text.

        Raises:
            ValueError: If *filename* is not a known template file.
        """
        if filename not in _ALL_TEMPLATE_FILES:
            raise ValueError(f"Not a known template file: {filename!r}")
        self._store.write_text(name, filename, content)
        logger.info(f"Template '{filename}' updated for profile '{name}'")

    def save_address(self, name: str, content: str) -> None:
        self._store.write_text(name, "address.txt", content)

    def save_footer(self, name: str, content: str) -> None:
        self._store.write_text(name, "footer.txt", content)

    def save_logo(self, name: str, src_path: str) -> None:
        """Copy an external logo file into the profile directory."""
        self._store.copy_file(src_path, name, "header_logo.png")

    def get_pdf_margins(self, name: str) -> Dict:
        """Return the stored PDF margin values for *name*, or an empty dict if not set.

        Args:
            name: Profile display name.
        """
        margins = self._store.read_json(name).get("pdf_margins")
        return margins if isinstance(margins, dict) else {}

    def save_pdf_margins(self, name: str, margins: Dict) -> None:
        """Save PDF margin values (in mm) to the profile's profile.json.

        Args:
            name: Profile display name.
            margins: Dict with keys matching config_template.json ``pdf`` section
                (margin_left_mm, margin_right_mm, margin_top_p1_mm,
                margin_top_p2_mm, margin_bottom_mm, address_gap_mm).
        """
        data = self._store.read_json_for_update(name)
        data["pdf_margins"] = margins
        self._store.write_json(name, data)

    def save_blank_pdf(self, name: str, src_path: str, page_num: int) -> None:
        """Copy a blank PDF letterhead into the profile directory.

        Args:
            name: Profile display name.
            src_path: Source PDF file path selected by the user.
            page_num: 1 for the first-page blank, 2 for the second-and-later blank.
        """
        self._store.copy_file(src_path, name, f"pdf_blank_{page_num}.pdf")

    def get_blank_pdf_path(self, name: str, page_num: int) -> Optional[Path]:
        """Return the path to a stored blank PDF, or None if not uploaded.

        Args:
            name: Profile display name.
            page_num: 1 or 2.
        """
        return self._store.file_path(name, f"pdf_blank_{page_num}.pdf")

    def set_pdf_mode(self, name: str, use_blank: bool) -> None:
        """Persist the pdf_use_blank_overlay flag in profile.json.

        Args:
            name: Profile display name.
            use_blank: True to activate blank overlay mode.
        """
        data = self._store.read_json_for_update(name)
        data["pdf_use_blank_overlay"] = use_blank
        self._store.write_json(name, data)

    # =========================================================================
    # APPLY (activate profile → copy files to live locations)
    # =========================================================================

    def apply_profile(self, name: str) -> Dict:
        """Make *name* the active profile.

        Copies logo + templates to their live locations and updates main config.

        Returns:
            The profile as :meth:`load_profile_for_display` gives it.
        """
        data = self.load_profile_for_display(name)

        # 1) Logo – copy from profile dir to shared assets dir
        logo_src = self._store.file_path(name, "header_logo.png")
        if logo_src:
            assets_dir = get_app_data_dir() / "assets"
            assets_dir.mkdir(parents=True, exist_ok=True)
            shutil.copy2(str(logo_src), str(assets_dir / "header_logo.png"))

        # 2) Templates – switch loader to this profile's template set
        try:
            self.template_loader.reload(name)
            self.template_loader.set_active_set(name)
        except Exception as e:
            logger.warning(f"Could not switch template set to '{name}': {e}")

        # 3) Main config – app title + sender + smtp + campaign + PDF margins
        settings = self.config.settings
        settings.company.app_title = data["app_title"]
        sections = {"sender": settings.contact_forms.sender, "smtp": settings.smtp,
                    "campaign": settings.campaign,
                    # For the PDF generator when no profile is named.
                    "pdf_margins": settings.pdf}
        for key, section in sections.items():
            for setting, value in data[key].items():
                section.put(setting, value)  # unknown keys included
        settings.active_profile = name

        self.config.save()

        logger.info(f"✅ Profile applied: {name}")
        return data

    # =========================================================================
    # CREATE / DELETE / RENAME
    # =========================================================================

    def create_profile(self, name: str) -> None:
        """Create a blank profile: the bundled templates and nothing of another firm.

        No letterhead, logo, login, mailbox, Silent BCC or contact forms: a
        copy of another firm sent the new firm's letters on that firm's
        letterhead and its mails with that firm's login. Until the new firm
        uploads its own letterhead, its letters are refused.

        Args:
            name: The new profile's name.

        Raises:
            ValueError: A profile of that name exists.
        """
        if self._store.profile_exists(name):
            raise ValueError(f"Profile '{name}' already exists")

        self._store.write_json(name, _blank_profile())
        bundled_default = self.template_loader.bundled_dir / "default"
        for fname in _ALL_TEMPLATE_FILES + ["signature.html"]:
            src = bundled_default / fname
            if src.exists():
                self._store.copy_file(str(src), name, fname)

        # Ensure stable UUID is stored now
        self._ensure_profile_id(name)

        # Reload template loader to pick up the new profile dir
        try:
            self.template_loader.reload(name)
        except Exception:
            pass

    def delete_profile(self, name: str) -> None:
        if name == self.get_active_profile():
            raise ValueError("Cannot delete the active profile")
        self._store.delete(name)
        self._ids().pop(name, None)

    def rename_profile(self, old_name: str, new_name: str) -> None:
        """Rename a profile directory.

        DB tables are UUID-based and do not need renaming.

        Raises:
            ValueError: If new_name is empty, already taken, or old_name not found.
        """
        new_name = new_name.strip()
        if not new_name:
            raise ValueError("Profile name cannot be empty")
        if new_name == old_name:
            return
        if self._store.profile_exists(new_name):
            raise ValueError(f"Profile '{new_name}' already exists")
        if not self._store.profile_exists(old_name):
            raise ValueError(f"Profile '{old_name}' not found")

        self._store.rename(old_name, new_name)

        # Move cached UUID — the id travels with the directory
        cache = self._ids()
        if old_name in cache:
            cache[new_name] = cache.pop(old_name)

        # Update active_profile reference in main config if needed
        if self.config.settings.active_profile == old_name:
            self.config.settings.active_profile = new_name
            self.config.save()

        # Reload template sets so the renamed dir is visible
        try:
            self.template_loader.reload()
            active = self.get_active_profile()
            sets = self.template_loader.list_template_sets()
            if active in sets:
                self.template_loader.set_active_set(active)
        except Exception as e:
            logger.warning(f"Could not reload templates after rename: {e}")

        logger.info(f"✅ Profile renamed: {old_name!r} → {new_name!r}")

    # =========================================================================
    # PROFILE ID (stable UUID — used as DB table suffix)
    # =========================================================================

    def get_profile_id(self, name: str) -> str:
        """Return the stable UUID for a profile, creating it if missing."""
        return self._ensure_profile_id(name)

    def get_profile_name_by_id(self, profile_id: str) -> Optional[str]:
        """Return the human-readable name of the profile owning *profile_id*.

        Args:
            profile_id: Stable profile UUID (as stored in profile.json).

        Returns:
            The profile name, or None if no profile has this ID.
        """
        if not profile_id:
            return None
        for name in self.list_profiles():
            if self._ensure_profile_id(name) == profile_id:
                return name
        return None

    def _ids(self) -> Dict[str, str]:
        """Return the name → UUID cache, creating it lazily."""
        if self._id_cache is None:
            self._id_cache = {}
        return self._id_cache

    def _ensure_profile_id(self, name: str) -> str:
        """Read UUID from profile.json (cached); generate and persist if absent."""
        cache = self._ids()
        cached = cache.get(name)
        if cached is not None:
            return cached
        if not self._store.profile_exists(name):
            return name  # Fallback: use name as ID (should not happen normally)
        data, status = self._store.read_json_status(name)
        if "id" not in data:
            # Guard against the historic data-loss bug: never mint a fresh UUID
            # and overwrite profile.json when the file exists but could not be
            # parsed (status "corrupt"). Doing so would blank every setting. The
            # corrupt bytes are already quarantined by the resilient reader; use
            # a transient name-based ID so the app keeps working without writing.
            if status == "corrupt":
                logger.error(
                    "profile.json for '%s' is corrupt and unrecoverable — "
                    "NOT overwriting it; using name as transient ID. "
                    "Restore from the quarantined .corrupt file or a .bak.",
                    name,
                )
                return name
            data["id"] = str(uuid.uuid4())
            self._store.write_json(name, data)
            logger.info(f"Generated profile ID for '{name}': {data['id']}")
        if not _is_profile_id(data["id"]):
            logger.error("Profile value id of '%s' has the wrong type; nothing is sent "
                         "for it until profile.json is restored", name)
            return name
        cache[name] = data["id"]
        return data["id"]

    def fix_duplicate_profile_ids(self) -> list[str]:
        """Detect profiles sharing a UUID and regenerate IDs for the duplicates.

        Returns:
            List of profile names that received a new UUID.
        """
        seen: dict[str, str] = {}   # uuid -> first profile name that owns it
        fixed: list[str] = []

        for name in self.list_profiles():
            if not self._store.profile_exists(name):
                continue
            current_id = self.get_profile_id(name)
            if current_id in seen:
                # Duplicate — give this profile a fresh UUID.
                new_id = str(uuid.uuid4())
                try:
                    data = self._store.read_json_for_update(name)
                except ProfileConfigCorrupt as exc:
                    # One unreadable file must not stop the other profiles from
                    # being repaired, and rewriting it would cost this profile
                    # every setting it has.
                    logger.error("Cannot fix the UUID of '%s': %s", name, exc)
                    continue
                data["id"] = new_id
                self._store.write_json(name, data)
                self._ids()[name] = new_id
                fixed.append(name)
                logger.warning(
                    f"Profile '{name}' shared UUID {current_id!r} with '{seen[current_id]}' "
                    f"— assigned new UUID {new_id!r}"
                )
            else:
                seen[current_id] = name

        return fixed

    # =========================================================================
    # GEMINI API KEY (per-profile)
    # =========================================================================

    # =========================================================================
    # SIGNATURE (per-profile HTML email signature)
    # =========================================================================

    def get_signature(self, name: str) -> str:
        """Return the HTML signature for *name*, or '' if not yet set.

        Args:
            name: Profile display name.
        """
        return self._store.read_text(name, "signature.html")

    def save_signature(self, name: str, html: str) -> None:
        """Persist the HTML signature for *name*.

        Args:
            name: Profile display name.
            html: Full HTML string for the signature.
        """
        self._store.write_text(name, "signature.html", html)
        logger.info(f"Signature saved for profile '{name}'")

    def get_signature_builder(self, name: str):
        """Return a SignatureBuilder instance for *name*.

        Delegates all image management to SignatureBuilder so this module
        does not need to re-implement filename/CID logic.

        Args:
            name: Profile display name.
        """
        from shared.signature_builder import SignatureBuilder
        return SignatureBuilder(profile_name=name)

    # -- convenience wrappers forwarded to SignatureBuilder -------------------

    def list_signature_images(self, name: str) -> list:
        """Return image info list for *name* (see SignatureBuilder.list_images)."""
        return self.get_signature_builder(name).list_images()

    def save_signature_image(self, name: str, src_path: str, index=None) -> dict:
        """Copy *src_path* into the profile as a numbered signature image.

        Args:
            name: Profile display name.
            src_path: Absolute path to the source image.
            index: 1-based slot. None → next free slot.

        Returns:
            Image info dict with keys index, path, name, cid, src.
        """
        return self.get_signature_builder(name).save_image(src_path, index=index)

    def delete_signature_image(self, name: str, index: int) -> bool:
        """Delete signature image at slot *index* for profile *name*.

        Returns:
            True if a file was removed, False if slot was empty.
        """
        return self.get_signature_builder(name).delete_image(index)

    # =========================================================================
    # GEMINI API KEY (per-profile)
    # =========================================================================

    def profile_gemini_keys(self) -> list[tuple[str, str]]:
        """Return the old per-profile Gemini keys, for the LLM entry list.

        No screen sets ``gemini_api_key`` any more; a key a profile still
        carries is appended to the app's entry list at start (labelled with
        the profile's name) instead of replacing the app's keys for that
        profile's letter text.

        Returns:
            ``(profile name, key)`` for every profile with a non-empty key,
            in profile order.
        """
        keys = []
        for name in self._store.list_profiles():
            key = str(self._store.read_json(name).get("gemini_api_key") or "").strip()
            if key:
                keys.append((name, key))
        return keys

    def save_gemini_key(self, name: str, api_key: str) -> None:
        """Persist the Gemini API key into this profile's profile.json.

        Args:
            name: Profile display name.
            api_key: The Gemini API key to store (may be empty string to clear).
        """
        data = self._store.read_json_for_update(name)
        data["gemini_api_key"] = api_key
        self._store.write_json(name, data)
        logger.info(f"Gemini API key updated for profile '{name}'")

    # =========================================================================
    # KI-TEXT INTRO PHRASE (per-profile)
    # =========================================================================

    def get_ki_intro_phrase(self, name: str) -> str:
        """Return this profile's override of the KI-Text opening phrase.

        Returns an empty string when the profile does not override it, which
        is the normal case: the caller then falls back to the global
        ``gemini.intro_phrase`` (see :mod:`shared.ki_intro`). Migration-safe -
        no existing profile.json needs editing.

        Args:
            name: Profile display name.
        """
        value = self._store.read_json(name).get(KI_INTRO_PROFILE_KEY, "")
        return value.strip() if isinstance(value, str) else ""

    def save_ki_intro_phrase(self, name: str, phrase: str) -> None:
        """Persist a per-profile KI-Text opening phrase into profile.json.

        Args:
            name: Profile display name.
            phrase: The phrase to store. An empty string clears the override
                so the profile follows the global setting again.
        """
        data = self._store.read_json_for_update(name)
        data[KI_INTRO_PROFILE_KEY] = (phrase or "").strip()
        self._store.write_json(name, data)
        logger.info(f"KI-Text intro phrase updated for profile '{name}'")

    # =========================================================================
    # WZ 2025 TARGET INDUSTRIES (per-profile)
    # =========================================================================

    def get_wz_assignment(self, name: str) -> WZAssignment:
        """Return the WZ 2025 industries this profile targets.

        Args:
            name: Profile display name.

        Returns:
            The assignment; empty (no restriction, match "primary") when the
            profile has none. Fails closed: a corrupt profile.json or a
            malformed section gives an invalid assignment (``error`` set),
            which excludes every company — never "all industries". That
            includes a file recovered from its ``.bak``: the backup is one
            save behind and may predate the last WZ change. Assigning codes
            in the WZ tab writes a healthy file again.
        """
        data, status = self._store.read_json_status(name)
        if status in ("corrupt", "recovered"):
            logger.error(f"profile.json of '{name}' is corrupt: its WZ industries "
                         "select nothing until it is restored")
            return invalid(ERROR_CORRUPT_FILE)
        return parse_section(data.get(WZ_SECTION_KEY))

    def save_wz_assignment(self, name: str, codes: List[str], match: str) -> WZAssignment:
        """Persist the profile's WZ 2025 target industries.

        Args:
            name: Profile display name.
            codes: Assigned codes of any level; normalised before saving.
            match: ``"primary"`` or ``"any"``.

        Returns:
            The assignment as saved.

        Raises:
            ProfileConfigCorrupt: profile.json exists but cannot be parsed.
            ValueError: *match* is not a known mode, or *codes* is not empty
                but holds no known code (it would save as "all industries").
        """
        assignment = parse_section({"codes": list(codes), "match": match})
        if assignment.match != match:
            raise ValueError(f"Unknown WZ match mode: {match!r}")
        if not assignment.is_valid:
            raise ValueError(f"No known WZ 2025 code among {list(codes)!r}")
        data = self._store.read_json_for_update(name)
        data[WZ_SECTION_KEY] = assignment.to_section()
        self._store.write_json(name, data)
        logger.info(f"WZ assignment saved for profile '{name}': "
                    f"{len(assignment.codes)} codes, match={assignment.match}")
        return assignment

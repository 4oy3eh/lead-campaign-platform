#!/usr/bin/env python3
"""
Loads, migrates and saves config.json.

The settings themselves, with their types and defaults, are declared in
``shared.app_config``.

Read a setting where it is used. A stored value misses later changes::

    if config.settings.followup.sending_enabled:

Change settings in the GUI thread: assign, tell whoever has to know, save
last (a failed save shows a message)::

    mail = config.settings.mail
    mail.imap_host = self.host_input.text().strip()
    mail.watch_enabled = self.watch_checkbox.isChecked()
    self.reply_mailbox_saved.emit()
    save_settings(self, config)  # ui.widgets.settings_group

Assigning checks the type. Widgets deliver the right one; a value from a file
or an import may not, and raises ``ValidationError``, which would end the app
in a Qt slot. Such values are checked first, as ``ProfileManager`` does.
"""

import json
import logging
import sys
import uuid
from typing import Dict, Any, Optional
from pathlib import Path

from pydantic import ValidationError

from shared.app_config import AppConfig, DatabaseConfig, wrong_types
from shared.atomic_io import read_json_report, write_json_atomic
from shared.campaign_settings import MAIL_BACKEND, SILENT_BCC, delivery_credentials
from shared.llm.catalog import default_model
from shared.paths import get_app_data_dir
from shared.retired_ai_categories import SIDE_FILE as RETIRED_AI_SIDE_FILE
from shared.retired_ai_categories import retire_ai_categories

logger = logging.getLogger(__name__)


#: ``database.type`` values that selected the removed SQLite backend.
_SQLITE_TYPES = frozenset({"sqlite", "sqlite3"})


#: Keys of features that no longer exist. Removed once, on load, after
#: main.py has taken its startup backup of config.json.
_STALE_KEYS = (
    # the old work-hours / limits model, superseded by campaign.work_hours_*
    ("campaign", "daily_limit"),
    ("campaign", "work_start_hour"),
    ("campaign", "work_end_hour"),
    ("campaign", "break_after_hours"),
    ("campaign", "break_duration_minutes"),
    ("campaign", "days_before_letter_1"),
    ("campaign", "days_before_letter_2"),
    ("campaign", "work_break_after_hours"),
    ("campaign", "work_break_duration"),
    ("output", "company_ids_file"),
    ("output", "logs_directory"),
    ("contact_forms", "daily_limit"),
    ("contact_forms", "max_retries"),
    ("gemini", "max_retries"),
    ("gemini", "retry_delay"),
    # the Gemini keys, model and timeout: moved into llm.entries / llm.timeout
    # (_move_gemini_keys) just before they are dropped
    ("gemini", "api_key"),
    ("gemini", "api_keys"),
    ("gemini", "model"),
    ("gemini", "timeout"),
    ("email_auto_stop",),   # feature removed
    ("forms_filter",),      # feature removed
    # PostgreSQL is the only backend: no type switch, no SQLite file
    ("database", "type"),
    ("database", "sqlite_path"),
    # profile_ai_matrix and the AI filter tags are retired by
    # shared.retired_ai_categories, which saves them to a side file first.
)

#: The setup wizard used to write the SMTP login as ``smtp.username`` while
#: every other writer used ``smtp.user``; readers carried an ``or`` fallback.
#: Folded into one key on load.
_LEGACY_SMTP_USER = "username"

#: Prefix of the per-profile campaign filter keys before they were namespaced.
_LEGACY_FILTER_PREFIX = "email_filter_"

#: Models Google retires (gemini-2.5-flash-lite, gemini-2.0-flash): a saved one
#: is rewritten on load to the catalog's Gemini default.
_RETIRED_MODELS = frozenset({"gemini-2.5-flash-lite", "gemini-2.0-flash"})
#: Where a model is saved besides the AI entries: (section, key).
_MODEL_KEYS = (("wz", "contacts_model"),)


def migrate_config(config: Dict[str, Any]) -> bool:
    """Bring a loaded config up to the current shape, in place.

    Five things, all information-preserving except the deliberate removals:

    1. A config that still selects SQLite (``database.type``) is logged as
       a warning: the app now connects to the PostgreSQL settings instead.
    2. Keys of removed features (:data:`_STALE_KEYS`, ``database.type`` and
       ``database.sqlite_path`` among them) are dropped, and the setup
       wizard's ``smtp.username`` folds into ``smtp.user``.
    3. A retired Gemini model in ``wz.contacts_model`` or an AI entry
       (:data:`_RETIRED_MODELS`) becomes the catalog default, one log line each.
    5. The old Gemini keys move into the AI entry list once
       (:func:`_move_gemini_keys`), before step 2 drops them. ``main.py`` has
       taken its startup backup, and the save after the move keeps the old
       file as ``config.json.bak``.
    4. The per-profile campaign filters move from 96 top-level
       ``email_filter_<uuid>`` keys into one ``email_filters`` block. The bare
       legacy ``email_filter`` key is left alone - ``SendingTab`` still reads it
       as the fallback for a profile that has never saved its own filters.

    Args:
        config: The config dict, modified in place.

    Returns:
        True when something changed, so the caller knows to persist it.
    """
    changed = False

    db = config.get("database")
    db_type = db.get("type") if isinstance(db, dict) else None
    if isinstance(db_type, str) and db_type.strip().lower() in _SQLITE_TYPES:
        default = DatabaseConfig()
        logger.warning(
            "config.json selected the SQLite backend, which no longer exists: "
            "connecting to PostgreSQL at %s:%s/%s (database.postgres_*) instead",
            db.get("postgres_host", default.postgres_host),
            db.get("postgres_port", default.postgres_port),
            db.get("postgres_database", default.postgres_database),
        )

    changed = _move_gemini_keys(config) or changed
    for path in _STALE_KEYS:
        if len(path) == 1:
            if path[0] in config:
                del config[path[0]]
                changed = True
            continue
        section = config.get(path[0])
        if isinstance(section, dict) and path[1] in section:
            del section[path[1]]
            changed = True

    smtp = config.get("smtp")
    if isinstance(smtp, dict) and _LEGACY_SMTP_USER in smtp:
        # An unknown key is mirrored from profile.json unchecked: a damaged one
        # must not stop this start as a wrong ``smtp.user``.
        if not smtp.get("user") and isinstance(smtp[_LEGACY_SMTP_USER], str):
            smtp["user"] = smtp[_LEGACY_SMTP_USER]
        del smtp[_LEGACY_SMTP_USER]
        changed = True

    changed = _rewrite_retired_models(config) or changed

    legacy = [k for k in config if k.startswith(_LEGACY_FILTER_PREFIX)]
    if legacy:
        filters = config.setdefault("email_filters", {})
        for key in legacy:
            profile_id = key[len(_LEGACY_FILTER_PREFIX):]
            # A namespaced value already written by a newer run wins: it is the
            # one the UI has been reading and writing since.
            filters.setdefault(profile_id, config[key])
            del config[key]
        changed = True

    return changed


def _rewrite_retired_models(config: Dict[str, Any]) -> bool:
    """Replace a retired Gemini model by the catalog default, one log line each.

    Args:
        config: The config dict, modified in place.

    Returns:
        True when a model was rewritten.
    """
    new = default_model("gemini")
    places = [(f"{name}.{key}", config.get(name), key) for name, key in _MODEL_KEYS]
    llm = config.get("llm")
    entries = llm.get("entries") if isinstance(llm, dict) else None
    places += [(f"llm.entries[{number}].model", entry, "model")
               for number, entry in enumerate(entries if isinstance(entries, list) else [], 1)]
    changed = False
    for where, holder, key in places:
        if isinstance(holder, dict) and holder.get(key) in _RETIRED_MODELS:
            logger.info("config: %s %s → %s (Google retires the old model)",
                        where, holder[key], new)
            holder[key] = new
            changed = True
    return changed


def _move_gemini_keys(config: Dict[str, Any]) -> bool:
    """Move the old Gemini keys into ``llm.entries``.

    The first time, ``gemini.api_key`` becomes entry 1 (label "Default"), then
    every ``gemini.api_keys`` key not seen yet with its label, all on
    ``gemini.model`` (a retired one rewritten). When entries exist already, a
    key an older app version wrote into the old fields since is appended as a
    Gemini entry on the catalog default, unless a Gemini entry has it. The old
    fields are dropped afterwards (``_STALE_KEYS``). Only counts are logged.

    Args:
        config: The config dict, modified in place.

    Returns:
        True when entries were added.
    """
    gemini = config.get("gemini")
    if not isinstance(gemini, dict) or not {"api_key", "api_keys"} & gemini.keys():
        return False
    llm = config.get("llm")
    if not isinstance(llm, dict):
        llm = config["llm"] = {}
    existing = [entry for entry in llm.get("entries") or [] if isinstance(entry, dict)]
    model = _old_gemini_model(gemini) if not existing else default_model("gemini")
    seen = {str(entry.get("api_key", "")).strip() for entry in existing
            if entry.get("provider", "gemini") == "gemini"}
    added = []
    for key, label in _old_gemini_keys(gemini):
        if key not in seen:
            seen.add(key)
            added.append({"id": str(uuid.uuid4()), "provider": "gemini", "api_key": key,
                          "model": model, "label": label})
    llm["entries"] = existing + added
    if added:
        logger.info("config: %d Gemini key(s) %s the AI entry list (llm.entries)", len(added),
                    "of an older app version appended to" if existing else "moved into")
    return bool(added)


def _old_gemini_model(gemini: Dict[str, Any]) -> str:
    """``gemini.model`` for the moved keys; a retired or missing one is the catalog default."""
    model = gemini.get("model")
    if isinstance(model, str) and model in _RETIRED_MODELS:
        logger.info("config: gemini.model %s → %s (Google retires the old model)",
                    model, default_model("gemini"))
    if not isinstance(model, str) or not model.strip() or model in _RETIRED_MODELS:
        return default_model("gemini")
    return model


def _old_gemini_keys(gemini: Dict[str, Any]) -> list[tuple[str, str]]:
    """``(key, label)`` of ``gemini.api_key`` ("Default"), then ``gemini.api_keys``; no empty key."""
    pairs = [(gemini.get("api_key"), "Default")]
    listed = gemini.get("api_keys")
    pairs += [(item.get("key"), item.get("label")) for item in
              (listed if isinstance(listed, list) else []) if isinstance(item, dict)]
    return [(key.strip(), label.strip() if isinstance(label, str) else "")
            for key, label in pairs if isinstance(key, str) and key.strip()]


class ConfigError(Exception):
    """config.json cannot be used.

    Args:
        path: The config file.
        message: What is wrong. Names keys and lines, never a value.
    """

    def __init__(self, path: Path, message: str) -> None:
        super().__init__(message)
        self.path = path


class ConfigFileError(ConfigError):
    """The file cannot be opened or is not UTF-8 JSON.

    Args:
        path: The config file.
        line: Where the error is; None when the file could not be opened.
        quarantine: Copy of the damaged file, if one could be made.
    """

    def __init__(self, path: Path, line: int | None, quarantine: Path | None) -> None:
        super().__init__(path, f"{path} could not be opened" if line is None
                         else f"{path} is damaged in line {line}")
        self.line = line
        self.quarantine = quarantine


class ConfigValueError(ConfigError):
    """The file holds values of the wrong type.

    Args:
        path: The config file.
        problems: Key path to expected kind (``shared.app_config.wrong_types``).
    """

    def __init__(self, path: Path, problems: dict[str, str]) -> None:
        listed = ", ".join(f"{key or path.name} (expected: {kind})"
                           for key, kind in problems.items())
        super().__init__(path, f"Wrong type in {path}: {listed}")
        self.problems = problems


def default_config_path() -> Path:
    """The app's own config.json, whatever the current directory is."""
    return get_app_data_dir() / "config.json"


class ConfigReader:
    """Read access to the settings.

    ``settings`` is one object for the lifetime of the instance, and so is
    every section in it: code may hold on to them and sees later changes.
    """

    settings: AppConfig


class ReadOnlyConfig(ConfigReader):
    """The app's config.json for a process of its own, such as the WZ service.

    :class:`ConfigManager` migrates, saves and quarantines the file, which only
    the app may do. Nothing is written here; a file that cannot be used is
    read from its ``.bak``.

    Args:
        path: The config file.

    Raises:
        ConfigError: Neither the file nor its ``.bak`` can be used.
    """

    def __init__(self, path: Path) -> None:
        problems = []
        for candidate in (path, path.with_name(path.name + ".bak")):
            try:
                data = json.loads(candidate.read_text(encoding="utf-8-sig"))
                if isinstance(data, dict):
                    migrate_config(data)  # in memory only: the app writes the file
                self.settings = AppConfig.model_validate(data)
                break
            except ValidationError as exc:
                problems.append(f"wrong type in {candidate}: {', '.join(wrong_types(exc))}")
            except (OSError, ValueError) as exc:
                # The text of a decoding error quotes the file, possibly a password.
                problems.append(f"cannot read {candidate} ({type(exc).__name__})")
        else:
            raise ConfigError(path, "; ".join(problems))
        if problems:
            logger.error("%s; using %s", problems[0], candidate)


class ConfigManager(ConfigReader):
    """The app's config.json.

    Only the GUI thread changes settings; workers read them at any time.

    ``damage`` is set when the file was unreadable and its ``.bak`` is used.

    Raises:
        ConfigError: The file exists but cannot be used. It is left as it is.
    """
    
    def __init__(self, config_file: Optional[str] = None):
        """
        Initialize ConfigManager
        
        Args:
            config_file: Optional path to config file. If None, uses portable location.
        """
        if config_file is None:
            # Portable mode - config.json next to .exe or in the current directory
            if getattr(sys, 'frozen', False):
                # Running as .exe
                exe_dir = Path(sys.executable).parent
                self.config_file = str(exe_dir / "config.json")
            else:
                # Running as script
                self.config_file = "config.json"
        else:
            self.config_file = config_file
            
        self.damage: Optional[ConfigFileError] = None
        self._had_bom = False
        data = self._read()
        # Runs after main.py has taken its startup backup of config.json, so
        # the pre-migration file always has a recovery point. The retired AI
        # categories go to a side file before they leave the config.
        retired = retire_ai_categories(data, self.retired_ai_file())
        migrated = migrate_config(data)
        self.settings = self._validated(data)
        # The standalone scripts parse the file themselves and cannot read a
        # byte order mark, so it is saved without one.
        if migrated or retired or self._had_bom:
            self.save()

    def retired_ai_file(self) -> Path:
        """Side file of the retired AI-category restrictions (next to config.json).

        Returns:
            Path of :data:`shared.retired_ai_categories.SIDE_FILE` in the
            directory of this config file.
        """
        return Path(self.config_file).resolve().parent / RETIRED_AI_SIDE_FILE
    
    def _read(self) -> Dict[str, Any]:
        """Read the file and check it, before anything is migrated or written.

        Returns:
            Saved values in their declared types, defaults for missing and
            ``null`` ones, unknown keys unchanged.

        Raises:
            ConfigFileError: The file is unreadable and has no usable ``.bak``.
            ConfigValueError: A value has the wrong type.
        """
        path = Path(self.config_file)
        read = read_json_report(path)
        self._had_bom = read.had_bom
        damage = ConfigFileError(path, read.error_line, read.quarantine)
        if read.status == "missing":
            logger.info("Config file not found, using defaults: %s", path)
        if read.status == "corrupt":
            raise damage
        if read.status == "recovered":
            self.damage = damage
        return self._validated(read.data).model_dump()

    def _validated(self, data: Dict[str, Any]) -> AppConfig:
        """The settings in *data*; a wrong type in a ``.bak`` reports the damaged file."""
        try:
            return AppConfig.model_validate(data)
        except ValidationError as exc:
            error = self.damage or ConfigValueError(Path(self.config_file), wrong_types(exc))
            raise error from None

    def save(self) -> bool:
        """
        Save config to file
        
        Returns:
            True if successful, False otherwise
        """
        try:
            # Atomic write (temp + fsync + os.replace) with a .bak of the old
            # file, so an interrupted/concurrent write can never leave config.json
            # truncated or empty.
            write_json_atomic(self.config_file, self.settings.model_dump())
            return True
        except Exception:
            logger.exception("Could not save %s", self.config_file)
            return False
    
    # ========================================================================
    # FIRST RUN
    # ========================================================================
    
    def is_first_run(self) -> bool:
        """Check if this is first run"""
        return not self.settings.first_run_completed
    
    # ========================================================================
    # TYPED GETTERS FOR DIFFERENT SECTIONS
    # ========================================================================
    
    def get_smtp_config(self) -> Dict[str, Any]:
        """
        Get SMTP configuration

        The active profile's own ``smtp.silent_bcc`` wins over the global
        ``monitoring.silent_bcc`` list — same precedence as
        ``shared.campaign_run_config.build_smtp_config``, so manual
        followups get the same monitoring copy as campaign emails.

        This is the config for SENDING and carries no reply-mailbox keys:
        reading replies is a different question, answered by
        ``shared.reply_mailbox.resolve_for_profile``. Merging the two into one
        dict is what let two buttons reach different mailboxes.

        Returns:
            Dictionary with SMTP settings for email worker
        """
        smtp = self.settings.smtp
        return {
            'smtp_host':   smtp.host,
            'smtp_port':   smtp.port,
            'smtp_user':   smtp.user,
            'smtp_password': smtp.password,
            'from_email':  smtp.from_email,
            'from_name':   smtp.from_name,
            'silent_bcc':  SILENT_BCC.resolve(
                profile={'smtp': smtp.model_dump()}, config=self.settings
            ),
            # App-wide delivery choice and the SES credentials, same as
            # shared.campaign_run_config.build_smtp_config emits, so the
            # manual-followup path sends over the backend the user selected.
            'backend':     MAIL_BACKEND.resolve(config=self.settings),
            **delivery_credentials(self),
        }
    
    def get_database_config(self) -> Dict[str, Any]:
        """Return the PostgreSQL connection settings as psycopg2-style keys."""
        db = self.settings.database
        return {
            'host': db.postgres_host,
            'port': db.postgres_port,
            'database': db.postgres_database,
            'user': db.postgres_user,
            'password': db.postgres_password,
        }
    
    def get_campaign_settings(self) -> Dict[str, Any]:
        """Get campaign settings for the followup workers.

        Campaign runs build their settings from the firm profile via
        :func:`shared.campaign_run_config.build_campaign_run_config`;
        this global fallback only serves the followup tab and its workers.
        """
        return self.settings.campaign.model_dump(
            include={"delay_between_emails", "email_subject", "terminlink", "pdf_count"}
        )

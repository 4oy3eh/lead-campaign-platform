#!/usr/bin/env python3
"""
Lead Campaign Platform
Main Entry Point with Setup Wizard
PORTABLE VERSION - Windows
"""

import sys
import logging
import uuid as _uuid_mod
from datetime import datetime
from pathlib import Path
import os
from PyQt6.QtWidgets import QApplication, QMessageBox


# ============================================================================
# PORTABLE MODE - everything next to the .exe
# ============================================================================

from config_manager import (
    ConfigError,
    ConfigFileError,
    ConfigManager,
    ConfigValueError,
    default_config_path,
)
from shared.paths import get_app_data_dir, get_resource_path
from shared.i18n import get_i18n, tr
from shared.i18n_keys import K

APP_DATA_DIR = get_app_data_dir()

# Module-level GUI imports — must succeed before main() runs.
# Captured here so a friendly QMessageBox can be shown after QApplication starts.
try:
    from ui.setup_wizard import SetupWizard
    from ui.main_window import MainWindow
    _IMPORT_ERROR: Exception | None = None
except ImportError as _e:
    SetupWizard = MainWindow = None  # type: ignore[assignment,misc]
    _IMPORT_ERROR = _e


# ============================================================================
# LOGGING SETUP
# ============================================================================

def force_utf8_console() -> None:
    """Make stdout/stderr able to carry the emoji this app logs.

    The console handler in :func:`setup_logging` writes to stderr, and Python
    binds stderr to the OS locale encoding (cp1251/cp1252 on a Russian/German
    Windows) whenever it is not attached to a real console — a redirect to a
    file, a pipe, or a launcher passing an inherited handle. Log lines carry
    ✅/⚠️/❌ throughout this codebase, so on such a stream every record hits
    UnicodeEncodeError inside ``logging.StreamHandler.emit``; the handler
    recovers by re-encoding with backslashreplace, and the operator reads
    ``\\u2705 Database connected`` instead of the message. A plain ``print``
    of the same text has no such recovery and raises outright. Reconfiguring
    both streams to UTF-8 keeps them readable in every case.

    Never raises: the app must not fail to start over log cosmetics.
    """
    for stream in (sys.stdout, sys.stderr):
        # pythonw.exe hands the process None for both streams.
        if stream is None or not hasattr(stream, "reconfigure"):
            continue
        try:
            stream.reconfigure(encoding="utf-8", errors="replace")
        except (OSError, ValueError) as exc:
            # A stream that refuses reconfiguration is still usable as-is.
            print(f"Could not switch a console stream to UTF-8: {exc}")


def setup_logging():
    """Setup logging to files"""

    # Create logs directory
    logs_dir = APP_DATA_DIR / "logs"
    logs_dir.mkdir(parents=True, exist_ok=True)
    
    # Main log file
    logging.basicConfig(
        level=logging.INFO,
        format='%(asctime)s %(levelname)s %(message)s',
        handlers=[
            logging.FileHandler(logs_dir / 'app.txt', encoding='utf-8'),
            logging.StreamHandler()
        ]
    )
    
    # Errors only
    error_handler = logging.FileHandler(logs_dir / 'errors.txt', encoding='utf-8')
    error_handler.setLevel(logging.ERROR)
    error_formatter = logging.Formatter('%(asctime)s %(levelname)s %(message)s')
    error_handler.setFormatter(error_formatter)
    logging.getLogger().addHandler(error_handler)


force_utf8_console()
setup_logging()
logger = logging.getLogger(__name__)


def ensure_directory_structure():
    """Ensure all required directories exist"""
    required_dirs = [
        APP_DATA_DIR / "data",
        APP_DATA_DIR / "data" / "pdfs",
        APP_DATA_DIR / "logs",
    ]
    
    for dir_path in required_dirs:
        try:
            dir_path.mkdir(parents=True, exist_ok=True)
            logger.info(f"✅ Directory ensured: {dir_path}")
        except Exception as e:
            logger.warning(f"⚠️ Could not create {dir_path}: {e}")


def _get_or_create_profile_id(profile_dir: Path) -> str:
    """Read or generate a stable UUID for a profile directory at startup.

    ProfileManager is not yet instantiated at this point, so we read
    profile.json directly and write back the new id if missing.
    Returns the profile dir name as fallback if file I/O fails.
    """
    from shared.atomic_io import write_json_atomic
    from shared.profile_manager import ProfileStore
    cfg_file = profile_dir / "profile.json"
    data, status = ProfileStore(profile_dir.parent).read_json_status(profile_dir.name)
    # Never overwrite a corrupt profile.json (that historically blanked settings
    # by minting a fresh UUID over the real data). The resilient reader has
    # already quarantined the bad bytes; fall back to the dir name as a
    # transient id so startup continues without touching the file.
    if status == "corrupt":
        logger.error(
            "profile.json corrupt for '%s' — not overwriting; using name as id",
            profile_dir.name,
        )
        return profile_dir.name
    if "id" not in data:
        data["id"] = str(_uuid_mod.uuid4())
        try:
            write_json_atomic(cfg_file, data)
        except OSError:
            return profile_dir.name
    return data["id"]


def _delivery_problem(config) -> str:
    """Why the active profile could not send yet, or ``''`` when it can.

    Two things the old check got wrong, both of which made it fire on every
    single start of a perfectly configured install:

    - It read ``config["smtp"]``. That section is a MIRROR that
      ``ProfileManager.apply_profile`` only rewrites on a profile switch, so
      after a start with no switch it holds whatever the last session left —
      here an empty login and a stale host, while the profile itself had a
      full set of credentials.
    - It asked about SMTP regardless of the backend. Under Amazon SES the SMTP
      login is not used for sending at all, so its absence is not a problem and
      its presence is not an answer.

    ProfileManager is not instantiated at this point (see
    :func:`_get_or_create_profile_id`), so the active profile is read from disk.

    Args:
        config: The ConfigManager.

    Returns:
        A German sentence naming what is missing, or an empty string.
    """
    from shared.campaign_settings import (
        BACKEND_SES,
        delivery_credentials,
        normalize_mail_backend,
    )
    from shared.profile_manager import ProfileStore

    active = config.settings.active_profile
    smtp = {}
    if active:
        stored = ProfileStore(get_app_data_dir() / "profiles").read_json(active).get("smtp")
        smtp = stored if isinstance(stored, dict) else {}

    backend = normalize_mail_backend(config.settings.delivery.backend)
    if backend == BACKEND_SES:
        credentials = delivery_credentials(config)
        missing = [
            label
            for label, value in (
                ("AWS-Region", credentials.get("aws_region")),
                ("Access Key ID", credentials.get("aws_access_key_id")),
                ("Secret Access Key", credentials.get("aws_secret_access_key")),
                ("Absenderadresse", smtp.get("from_email")),
            )
            if not str(value or "").strip()
        ]
        if missing:
            return (
                "Amazon SES ist als Versandweg gewählt, aber nicht vollständig "
                "eingerichtet.\n\nEs fehlt: " + ", ".join(missing) + "."
            )
        return ""

    missing = [
        label
        for label, value in (
            ("Host", smtp.get("host")),
            ("Benutzername", smtp.get("user") or smtp.get("username")),
            ("Passwort", smtp.get("password")),
            ("Absenderadresse", smtp.get("from_email")),
        )
        if not str(value or "").strip()
    ]
    if missing:
        return (
            f"Die SMTP-Einstellungen des Profils »{active}« sind unvollständig."
            "\n\nEs fehlt: " + ", ".join(missing) + "."
        )
    return ""


def _fix_duplicate_profile_ids(profiles_dir: Path) -> None:
    """Repair profiles that share the same UUID.

    Profiles once copied from another firm inherited its UUID.  When two
    profiles share the same id their per-profile DB tables collide.  Any
    duplicate gets a fresh UUID written back to profile.json immediately so
    _ensure_all_profile_tables can create the correct table on the same run.
    """
    from shared.atomic_io import write_json_atomic
    from shared.profile_manager import ProfileStore
    store = ProfileStore(profiles_dir)
    seen: dict[str, str] = {}  # uuid → first profile name that claimed it
    for profile_dir in sorted(profiles_dir.iterdir()):
        cfg_file = profile_dir / "profile.json"
        if not (profile_dir.is_dir() and cfg_file.exists()):
            continue
        data, status = store.read_json_status(profile_dir.name)
        if status == "corrupt":
            # Do not rewrite a corrupt profile.json (already quarantined).
            logger.error(
                "Skipping duplicate-UUID check for '%s': profile.json corrupt",
                profile_dir.name,
            )
            continue
        uid = data.get("id", "")
        if not isinstance(uid, str):
            continue  # null or damaged: left as it is
        if uid and uid in seen:
            new_id = str(_uuid_mod.uuid4())
            data["id"] = new_id
            try:
                write_json_atomic(cfg_file, data)
                logger.warning(
                    f"Profile '{profile_dir.name}' shared UUID {uid!r} with "
                    f"'{seen[uid]}' — assigned new UUID {new_id!r}"
                )
            except OSError as exc:
                logger.warning(
                    f"Could not rewrite UUID for '{profile_dir.name}': {exc}"
                )
        elif uid:
            seen[uid] = profile_dir.name


def _ensure_all_profile_tables(db_manager, profiles_dir: Path) -> None:
    """Ensure every profile's UUID-named tracking tables exist.

    Called at startup once before MainWindow is created.
    """
    if not profiles_dir.exists():
        db_manager.profile_tables.ensure_profile_tables('default')
        return

    # Repair any profiles sharing a UUID before touching the DB.
    _fix_duplicate_profile_ids(profiles_dir)

    for profile_dir in sorted(profiles_dir.iterdir()):
        if not (profile_dir.is_dir() and (profile_dir / "profile.json").exists()):
            continue
        profile_id = _get_or_create_profile_id(profile_dir)
        try:
            db_manager.profile_tables.ensure_profile_tables(profile_id)
            logger.info(f"  ✅ Profile tables ensured: {profile_dir.name} ({profile_id[:8]}...)")
        except Exception as _pe:
            logger.warning(f"  ⚠️ Profile tables failed for {profile_dir.name}: {_pe}")

    db_manager.profile_tables.drop_orphan_default_tables()


def _set_startup_language(config: ConfigManager | None) -> None:
    """Use the UI language for the dialogs shown before the main window opens.

    The saved preference, else German on a German OS locale, else English:
    the same choice MainWindow makes when it starts.

    Args:
        config: The loaded application configuration; None when it is unusable.
    """
    lang = config.settings.ui.language if config else None
    if not lang:
        from PyQt6.QtCore import QLocale
        lang = "de" if QLocale.system().name().startswith("de") else "en"
    get_i18n().set_language(lang)


#: Text for what a setting must hold (``ConfigValueError.problems``).
_EXPECTED_KINDS = {
    "integer": K.startup.kind_integer,
    "number": K.startup.kind_number,
    "boolean": K.startup.kind_boolean,
    "text": K.startup.kind_text,
    "list": K.startup.kind_list,
    "section": K.startup.kind_section,
}


def _config_error_text(error: ConfigError, backups_dir: Path) -> str:
    """Explain why config.json cannot be used and what to do about it.

    Args:
        error: From ``ConfigManager``.
        backups_dir: Where the startup backups are.

    Returns:
        The translated text; it names keys and kinds, never a value.
    """
    if isinstance(error, ConfigValueError):
        problems = "\n".join(
            tr(K.startup.config_expected, setting=key or error.path.name,
               kind=tr(_EXPECTED_KINDS[kind]))
            for key, kind in error.problems.items()
        )
        return tr(K.startup.config_wrong_type, problems=problems,
                  config_path=error.path, backups_dir=backups_dir)
    if isinstance(error, ConfigFileError) and error.line is not None:
        return tr(K.startup.config_broken, line=error.line, config_path=error.path,
                  backups_dir=backups_dir, copy_path=error.quarantine or "–")
    return tr(K.startup.config_unreadable, config_path=error.path)


def _load_config(config_path: Path) -> ConfigManager | None:
    """Load config.json and set the startup language.

    A file that cannot be used is explained in a dialog. Continuing on the
    ``.bak`` is reported, too.

    Args:
        config_path: Where config.json lives.

    Returns:
        The configuration, or None if the app cannot start.
    """
    try:
        config = ConfigManager(str(config_path))
    except ConfigError as error:
        logger.error("Config file cannot be used: %s", error)
        _set_startup_language(None)
        QMessageBox.critical(None, tr(K.startup.config_error_title),
                             _config_error_text(error, config_path.parent / "backups"))
        return None
    _set_startup_language(config)
    if config.damage:
        logger.warning("Continuing on the backup of the config file: %s", config.damage)
        QMessageBox.warning(
            None,
            tr(K.startup.config_recovered_title),
            tr(K.startup.config_recovered, line=config.damage.line or "–",
               config_path=config_path, copy_path=config.damage.quarantine or "–"),
        )
    return config


def _show_db_unavailable(pg_config: dict, config_path: Path) -> None:
    """Tell the user the database server or database cannot be reached.

    Args:
        pg_config: The connection settings (database, host, port are named).
        config_path: Where config.json lives, named in the dialog.
    """
    QMessageBox.critical(
        None,
        tr(K.startup.db_unavailable_title),
        tr(
            K.startup.db_unavailable,
            database=pg_config["database"],
            host=pg_config["host"],
            port=pg_config["port"],
            config_path=config_path,
        ),
    )


def _connect_database(config: ConfigManager, config_path: Path):
    """Migrate the schema, connect to PostgreSQL, prepare the per-profile tables.

    ``database.migrate.connect_migrated`` brings the schema to the newest
    Alembic revision first, on its own connection (an empty database gets the
    base schema). When the database cannot be used, an error dialog explains
    why.

    Args:
        config: The loaded application configuration (``database`` section).
        config_path: Where config.json lives, named in the error dialog.

    Returns:
        The connected ``Database``, or None if the app cannot start.
    """
    from database.connection import DatabaseBusyError
    from database.migrate import (
        DatabaseUnavailableError,
        MigrationInProgressError,
        connect_migrated,
    )

    pg_config = {**config.get_database_config(), "options": "-c search_path=public"}
    logger.info(f"🔌 Connecting to PostgreSQL: {pg_config['host']}:{pg_config['port']}/{pg_config['database']}")

    try:
        db_manager = connect_migrated(pg_config, get_resource_path("migrations"))
        logger.info("✅ PostgreSQL database connected")

        # Ensure the per-profile tracking tables.
        _ensure_all_profile_tables(db_manager, APP_DATA_DIR / "profiles")
    except DatabaseUnavailableError as e:
        logger.error(f"❌ Database connection failed: {e}")
        _show_db_unavailable(pg_config, config_path)
        return None
    except DatabaseBusyError as e:
        logger.error(f"Database schema upgrade blocked: {e}", exc_info=True)
        busy = (K.startup.db_migrating if isinstance(e, MigrationInProgressError)
                else K.startup.db_busy)
        QMessageBox.critical(None, tr(K.startup.db_busy_title), tr(busy))
        return None
    except Exception as e:
        logger.error(f"Database error: {e}", exc_info=True)
        QMessageBox.critical(None, tr(K.startup.db_error_title), tr(K.startup.db_error, error=str(e)))
        return None
    return db_manager


def main():
    """Main application entry point"""
    
    # ============================================
    # CRITICAL: ENSURE DIRECTORY STRUCTURE FIRST
    # ============================================
    ensure_directory_structure()

    # Snapshot settings (config.json + profiles) BEFORE anything mutates them,
    # so a bad update / crash / corruption always has a recovery point. Skipped
    # automatically when nothing changed since the last launch. Never fatal.
    try:
        from shared.backup_manager import BackupManager
        BackupManager(APP_DATA_DIR).create_startup_backup()
    except Exception as _bk_err:
        logger.warning(f"Startup settings backup skipped: {_bk_err}")

    # ============================================
    
    logger.info("="*60)
    logger.info("Lead Campaign Platform Starting")
    logger.info(f"Started at: {datetime.now().strftime('%Y-%m-%d %H:%M:%S')}")
    logger.info(f"Platform: {sys.platform}")
    logger.info(f"Running as: {'Frozen' if getattr(sys, 'frozen', False) else 'Python script'}")
    logger.info(f"App directory: {APP_DATA_DIR}")
    logger.info("="*60)
    
    # Force Fusion style so Windows light/dark system theme cannot override our QSS.
    # Must be set before QApplication is created on some platforms.
    os.environ.setdefault("QT_QPA_PLATFORM_PLUGIN_PATH", "")
    QApplication.setStyle("Fusion")  # type: ignore[attr-defined]

    # Create application
    app = QApplication(sys.argv)
    app.setApplicationName("Lead Campaign Platform")

    # ── Single-instance guard ─────────────────────────────────────────────────
    # QSharedMemory survives as long as the creating process holds a reference.
    # A second launch finds the segment already allocated → shows dialog & exits.
    from PyQt6.QtCore import QSharedMemory
    _shared_mem = QSharedMemory("LeadCampaignPlatform_SingleInstance_v1")
    if not _shared_mem.create(1):
        QMessageBox.information(
            None,
            "Lead Campaign Platform",
            "Die Anwendung läuft bereits.\nBitte das geöffnete Fenster verwenden.",
        )
        return 0
    # Keep _shared_mem alive for the entire session (do not reassign or del it).
    # ─────────────────────────────────────────────────────────────────────────

    if _IMPORT_ERROR:
        QMessageBox.critical(
            None,
            "Import Error",
            f"Failed to import modules:\n{str(_IMPORT_ERROR)}\n\nPlease install requirements:\npip install -r requirements.txt",
        )
        return 1

    # Load configuration (from app directory)
    config_path = default_config_path()
    config = _load_config(config_path)
    if config is None:
        return 1

    # Apply theme immediately — before any window is shown.
    from ui.theme import ThemeManager
    ThemeManager.instance().apply(config.settings.ui.theme, app)

    # First run? Show setup wizard
    if config.is_first_run():
        logger.info("🔧 First run detected - launching setup wizard")
        
        wizard = SetupWizard(config)
        if wizard.exec() != SetupWizard.DialogCode.Accepted:
            logger.info("Setup wizard cancelled")
            return 0
        
        logger.info("✅ Setup wizard completed")
    
    # Validate configuration — of the ACTIVE PROFILE and of the backend that
    # is actually selected, not of the global smtp mirror.
    delivery_problem = _delivery_problem(config)
    if delivery_problem:
        logger.warning(f"Delivery configuration incomplete: {delivery_problem}")
        QMessageBox.warning(
            None,
            "Konfiguration unvollständig",
            f"{delivery_problem}\n\n"
            "Bitte öffnen Sie die Einstellungen und vervollständigen Sie die "
            "Konfiguration."
        )
    
    # Connect to PostgreSQL, the only database backend.
    db_manager = _connect_database(config, config_path)
    if db_manager is None:
        return 1

    # Create main window
    try:
        window = MainWindow(db_manager, config)
        window.show()
        
        logger.info("✅ Application window opened")
        
    except Exception as e:
        logger.error(f"Failed to create window: {e}", exc_info=True)
        QMessageBox.critical(
            None,
            "Application Error",
            f"Failed to create application window:\n{str(e)}"
        )
        return 1
    
    # Run application
    result = app.exec()
    
    # Cleanup
    if hasattr(db_manager, 'disconnect'):
        db_manager.disconnect()
    logger.info("Application closed")
    logger.info("="*60)
    
    return result


if __name__ == "__main__":
    sys.exit(main())
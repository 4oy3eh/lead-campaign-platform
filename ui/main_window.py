#!/usr/bin/env python3
"""
Main application window with expanding tab bar.

Tabs fill 100% width dynamically and scale with window resize.
Dark theme styling applied via QSS.
"""

from PyQt6.QtWidgets import (
    QApplication, QMainWindow, QWidget, QVBoxLayout, QHBoxLayout, QLabel, QTabWidget,
    QMessageBox, QPushButton, QProgressBar
)
from PyQt6.QtCore import QTimer, Qt
from PyQt6.QtGui import QFont
from datetime import datetime, timedelta
from typing import Any, Callable
import logging
import re
import time

from ui.tabs import (
    DashboardTab, CampaignsTab,
    TrackingTab, SettingsTab, CompanyTab, LogsTab,
    CampaignManagerTab,
)
from ui.tabs.scheduled_campaigns_tab import ScheduledCampaignsTab
from ui.dialogs.schedule_campaign_dialog import ScheduleCampaignDialog
from ui.dialogs.schedule_detail_dialog import ScheduleDetailDialog
from ui.dialogs.reschedule_dialog import RescheduleDialog
from ui.dialogs.org_group_preview_dialog import OrgGroupPreviewDialog
from ui.enrichment_window import EnrichmentWindow
from ui.widgets.language_selector import LanguageSelector
from ui.widgets.settings_group import save_settings
from ui.widgets.wz_service_status import WZServiceStatus
from ui.tabs.wz_tab import WZTab
from shared.campaign_run_config import (
    DEFAULT_EMAIL_SUBJECT,
    CampaignRunConfig,
    build_campaign_run_config,
    resolve_pdf_dir,
)
from workers.template_loader import TemplateLoader
from controllers.campaign_scheduler_service import CampaignSchedulerService
from workers.filter_engine_loader import FilterEngineLoader
from workers.wz_code_loader import WZCodeLoader
from workers.async_runner import AsyncRunner
from workers.profile_table_cache import ProfileTableCache
from workers.sent_history_refresher import SentHistoryRefresher
from workers.worker_base import OwnConnectionError, WorkerBase
from shared.paths import get_app_data_dir, get_resource_path
from controllers.campaign_controller import CampaignController
from controllers.campaign_orchestrator import CampaignOrchestrator
from controllers.scheduled_campaign_controller import ScheduledCampaignController
from controllers.test_release_controller import BASE_PROFILE_KEY, TestReleaseController
from shared.ui_log_handler import UILogHandler
from controllers.ses_account_guard import (
    STOP_BOUNCES,
    STOP_PAUSED,
    STOP_QUOTA,
    STOP_REVIEW,
    GuardLimits,
    SesAccountGuard,
)
from shared import mail_sender, ses_sender
from shared.delivery_outcome import shown_error
from shared.i18n import get_i18n
from shared.i18n_keys import K
from shared.smtp_sender import bcc_copy_target
from shared.campaign_settings import BACKEND_SES
from shared.lead_mode import is_email_only
from shared.lead_mode import normalize as normalize_lead_mode
from shared.profile_manager import ProfileManager, ProfileUnreadable
from database.app_data_cache import AppDataCache
from database.filter_engine import FilterEngine, EngineParams
from controllers.campaign_registry import CampaignRegistry, CampaignSession
from controllers.stats_controller import StatsController
from controllers.profile_wz_controller import ProfileWZController
from ui.theme import ThemeManager

# Configure logging — suppress noisy libraries before app starts
logging.basicConfig(
    level=logging.INFO,
    format='%(asctime)s %(levelname)s %(message)s',
    datefmt='%Y-%m-%d %H:%M:%S'
)
logging.getLogger('urllib3').setLevel(logging.WARNING)
logging.getLogger('httpx').setLevel(logging.WARNING)
logging.getLogger('httpcore').setLevel(logging.WARNING)
logging.getLogger('PIL').setLevel(logging.WARNING)
logging.getLogger('google').setLevel(logging.INFO)
logging.getLogger('requests').setLevel(logging.WARNING)

logger = logging.getLogger(__name__)

# Below this many minutes left before midnight, Start asks for confirmation:
# a campaign lives inside one calendar day, so that is all the time it gets.
_SHORT_WINDOW_MINUTES = 60


class MainWindow(QMainWindow):
    """Main application window. Hosts all tabs, workers, and signal routing."""

    def __init__(self, db_manager, config):
        super().__init__()

        self.db = db_manager
        self.config = config
        self.i18n = get_i18n()

        # Load saved language preference.
        # If no preference is stored yet, auto-detect from the OS locale so
        # a German-Windows client gets German UI out of the box.
        saved_lang = self.config.settings.ui.language
        if not saved_lang:
            from PyQt6.QtCore import QLocale
            sys_name = QLocale.system().name()   # e.g. 'de_DE', 'en_US', 'de_AT'
            saved_lang = 'de' if sys_name.startswith('de') else 'en'
            logger.info(f"Language auto-detected from OS locale '{sys_name}': {saved_lang}")
        self.i18n.set_language(saved_lang)

        # Template loader
        self.template_loader = TemplateLoader()
        self.profile_manager = ProfileManager(self.config, self.template_loader)
        self.profile_manager.switch_damaged_forms_off()  # before the tabs read it

        # Campaign registry — single source of truth for all active sessions
        self.campaign_registry = CampaignRegistry(self)
        # Sessions the SES guard paused, so going on resumes those and no
        # others: one the operator paused by hand stays paused.
        self._ses_guard_paused: set[str] = set()
        self.ses_guard = self._build_ses_guard()

        # Campaign controller — DB queries that don't belong to a single tab
        self.campaign_controller = CampaignController(db_manager, config)

        # Orchestrator — owns worker creation, signal wiring, registry mutations
        self.orchestrator = CampaignOrchestrator(
            db=db_manager,
            config=config,
            profile_manager=self.profile_manager,
            campaign_registry=self.campaign_registry,
            template_loader=self.template_loader,
            parent=self,
        )

        # Launcher — async prep + per-profile queue on top of the orchestrator.
        # Single entry point for manual Start AND scheduler-driven starts, so
        # campaigns of different profiles run in parallel.
        from controllers.campaign_launcher import CampaignLauncher
        self.campaign_launcher = CampaignLauncher(
            self.orchestrator, self.campaign_registry, parent=self
        )
        self.campaign_launcher.email_started.connect(self._on_launcher_email_started)
        self.campaign_launcher.email_failed.connect(self._on_launcher_email_failed)
        self.campaign_launcher.scheduled_ready.connect(self._on_queued_campaign_ready)
        self.campaign_launcher.queue_changed.connect(self._on_campaign_queue_changed)

        # Maintenance: release sends addressed to the test address (Settings tab)
        self.test_release_ctrl = TestReleaseController(db_manager)

        # Scheduled campaigns + followup controllers + background scheduler service
        self.scheduled_ctrl = ScheduledCampaignController(db_manager)
        from controllers.scheduled_followup_controller import ScheduledFollowupController
        self.followup_ctrl = ScheduledFollowupController(db_manager, config=config)
        self._scheduler_service = CampaignSchedulerService(
            self.scheduled_ctrl,
            followup_controller=self.followup_ctrl,
            parent=self,
            followups_enabled=self.followup_sending_enabled,
        )
        # Active FollowupScheduledWorker instances keyed by followup_id
        self._followup_workers: dict[int, object] = {}
        # followup_id → profile_id for the CampaignRegistry session backing the
        # Active-tab card of each running scheduled followup.
        self._followup_session_pids: dict[int, str] = {}
        # Blocked campaigns that could not be filed as missed: the scheduler
        # offers them again every minute, the user is told once.
        self._unfiled_campaigns: set[int] = set()

        # One-time repair: legacy manual followups stored the profile UUID
        # in profile_name — resolve to the readable name for the Schedule tab
        try:
            if self.db.is_connected():
                self.followup_ctrl.normalize_profile_names(self.profile_manager)
        except Exception as _e:
            logger.warning(f"Followup profile_name normalization skipped: {_e}")

        # Level-1 cache: skip redundant DDL on profile switches.
        # Discovers existing profile tables in one query, then ensures new
        # profiles on a background thread. See workers/profile_table_cache.py.
        self._profile_table_cache = ProfileTableCache(parent=self)
        try:
            if self.db.is_connected():
                all_profile_ids = [
                    self.profile_manager.get_profile_id(n)
                    for n in self.profile_manager.list_profiles()
                ]
                self._profile_table_cache.discover(self.db, all_profile_ids)
                _active = self._get_active_profile()
                if _active:
                    _active_id = self.profile_manager.get_profile_id(_active)
                    # If discovery already found the tables, this is an instant no-op.
                    self._profile_table_cache.ensure_if_missing(self.db, _active_id)
        except Exception as _e:
            logger.warning(f"Could not initialise profile table cache: {_e}")

        # Setup UI log handler
        self.ui_log_handler = UILogHandler()
        logging.getLogger().addHandler(self.ui_log_handler)

        # DB Tools / Enrichment window (created lazily on first open)
        self._enrichment_window: EnrichmentWindow | None = None

        # Level-2 cache: session-lifetime cache for the 3 DB slices FilterEngine
        # loads (companies, per-profile sent, cross-profile sent). Explicit
        # invalidation via worker `finished` signals — see _wire_cache_invalidation().
        self._app_cache = AppDataCache()

        # In-memory filter engine (loaded off-thread after DB connect)
        self._filter_engine = FilterEngine(data_cache=self._app_cache)
        self._engine_loader: FilterEngineLoader | None = None
        # Sent history re-read off the GUI thread after a send; a Load waits
        # for it. _engine_load_requests: its request count when the newest
        # full engine load started (only the newest load reports, so a send
        # after that start is read again when it arrives).
        self._sent_history = SentHistoryRefresher(self._filter_engine, lambda: self.db, parent=self)
        self._sent_history.applied.connect(self._on_sent_history_applied)
        self._sent_history.failed.connect(self._on_sent_history_failed)
        self._sent_history.idle.connect(self._on_sent_history_idle)
        self._engine_load_requests = 0
        # (companies the WZ analysis had filled, monotonic time) at the last
        # campaign-data reload; None until the first state read.
        self._wz_refreshed_at: tuple[int, float] | None = None
        # WZ 2025 target industries per profile, and the codes snapshot the
        # campaign filter and the WZ tab share (read off-thread).
        self._wz_ctrl = ProfileWZController(self.profile_manager)
        self._wz_result = None  # last WZCodeLoadResult
        # (verdicts the service reported, monotonic time) at the last WZ read.
        self._wz_codes_read_at: tuple[int | None, float] | None = None
        self._wz_loader = WZCodeLoader(
            lambda: self.db, get_app_data_dir() / "cache",
            lambda: self._filter_engine.company_store, parent=self,
        )
        self._wz_loader.loaded.connect(self._on_wz_codes_loaded)
        self._wz_loader.failed.connect(self._on_wz_codes_failed)
        self._dashboard_runner = AsyncRunner(parent=self)
        # Holds the SES warm-up runner alive until it answers; a runner that
        # goes out of scope takes its pending signal with it.
        self._ses_warmups: set = set()

        # Campaign data
        self.loaded_companies = []
        self.smtp_config = config.get_smtp_config()
        #: Where the active profile's replies are read from, or None when no
        #: mailbox can be opened. Refreshed by :meth:`_refresh_mail_config`.
        self.mailbox = None

        # Setup UI
        self.setWindowTitle(self._get_app_title())
        # 1200 wide because the Settings tab's own tab bar wants 912 px; at
        # 900 it fell back to scroll arrows.
        self.setGeometry(100, 100, 1200, 800)
        self.init_ui()

        # Timers
        self.setup_timers()

        logger.info(f"🚀 Main window initialized (lang: {saved_lang})")

    def init_ui(self):
        """Build the main layout: header, tab widget, status bar, and QSS styling."""
        central_widget = QWidget()
        self.setCentralWidget(central_widget)

        layout = QVBoxLayout()
        central_widget.setLayout(layout)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(0)

        # === HEADER WITH LANGUAGE SELECTOR ===
        header_layout = QHBoxLayout()
        header_layout.setContentsMargins(10, 10, 10, 10)

        # Title
        self.title_label = QLabel()
        title_font = QFont()
        title_font.setPointSize(16)
        title_font.setBold(True)
        self.title_label.setFont(title_font)
        self.title_label.setAlignment(Qt.AlignmentFlag.AlignCenter)
        header_layout.addWidget(self.title_label)

        # Profile name display (read-only — switching is done in Company tab)
        self.profile_header_label = QLabel()
        self._update_profile_header_label()

        # Language selector
        self.lang_selector = LanguageSelector(self.i18n.get_language())
        self.lang_selector.language_changed.connect(self.on_language_changed)

        # DB Tools button — opens EnrichmentDialog (non-modal)
        self.db_tools_btn = QPushButton(
            f"🔧 {self.i18n.t(K.enrichment.db_tools_btn)}"
        )
        self.db_tools_btn.clicked.connect(self._open_enrichment_window)

        # Manual refresh: clears the session-lifetime AppDataCache and
        # re-runs FilterEngineLoader. Needed only when data was changed
        # outside the app (SQL client, second instance, DB restore).
        self.refresh_data_btn = QPushButton("🔄")
        self.refresh_data_btn.setFixedWidth(36)
        self.refresh_data_btn.setToolTip(
            self.i18n.t(K.header.refresh_data_tooltip)
        )
        self.refresh_data_btn.clicked.connect(self._on_manual_refresh_clicked)

        header_layout.addStretch()
        header_layout.addWidget(self.refresh_data_btn)
        header_layout.addWidget(self.db_tools_btn)
        header_layout.addWidget(self.profile_header_label)
        header_layout.addWidget(self.lang_selector)

        layout.addLayout(header_layout)

        # === TAB WIDGET ===
        self.tabs = QTabWidget()

        # Force QTabWidget to expand and fill available width
        self.tabs.setSizePolicy(
            self.tabs.sizePolicy().Policy.Expanding,
            self.tabs.sizePolicy().Policy.Expanding
        )

        layout.addWidget(self.tabs)

        # Create tabs (pass UUID as profile_name so all DB calls use stable ID)
        _active_profile_id = self._get_active_profile_id()
        self.dashboard_tab = DashboardTab(self.db, self.config, profile_name=_active_profile_id)
        self.logs_tab = LogsTab()

        # Unified campaigns tab (Email + Followup + Forms as inner sub-tabs)
        self.campaigns_tab = CampaignsTab(
            db_manager=self.db,
            config=self.config,
            smtp_config=self.smtp_config,
            campaign_settings=self.config.get_campaign_settings(),
            pdf_dir=resolve_pdf_dir(self.config),
            profile_name=_active_profile_id,
            followup_controller=self.followup_ctrl,
        )
        # Shortcut references so all existing signal wiring stays unchanged
        self.sending_tab = self.campaigns_tab.email_tab
        self.followup_tab = self.campaigns_tab.followup_tab
        self.contact_forms_tab = self.campaigns_tab.forms_tab
        self.followup_tab.profile_display_name = self._get_active_profile()

        # WZ-Branchen: assign WZ 2025 industries to profiles on the live tree.
        self.wz_tab = WZTab(self._wz_ctrl)

        self.tracking_tab = TrackingTab(self.db, self.config, profile_name=_active_profile_id)
        self.settings_tab = SettingsTab(self.config)
        # Settings refuses to switch the database while a job runs.
        self.settings_tab.set_running_jobs_check(self._running_jobs)
        # The Test SES button checks the ACTIVE profile's sender, and the
        # only honest source for that is the profile itself.
        self.settings_tab.set_profile_manager(self.profile_manager)
        self.company_tab = CompanyTab(self.config, self.template_loader, self.profile_manager)
        # Read-only handle for the Profile Manager's sent/queued counters.
        self.company_tab.set_db(self.db)
        self.campaign_manager_tab = CampaignManagerTab(self.campaign_registry)
        self.scheduled_campaigns_tab = ScheduledCampaignsTab(
            self.scheduled_ctrl, followup_controller=self.followup_ctrl
        )

        # Connect log handler
        self.ui_log_handler.log_signal.connect(self.logs_tab.append_log)

        # Add tabs (8 main tabs — Templates merged into Company tab)
        self.tabs.addTab(self.dashboard_tab, "")
        self.tabs.addTab(self.campaigns_tab, "")
        self.tabs.addTab(self.wz_tab, "")
        self.tabs.addTab(self.tracking_tab, "")
        self.tabs.addTab(self.campaign_manager_tab, "")
        self.tabs.addTab(self.scheduled_campaigns_tab, "")
        self.tabs.addTab(self.settings_tab, "")
        self.tabs.addTab(self.company_tab, "")
        self.tabs.addTab(self.logs_tab, "")

        # Connect signals
        self.connect_signals()

        # Test Mode locks the contact-forms checkbox — apply the persisted
        # state now so the tab does not open out of sync with the setting.
        self.sending_tab.set_test_mode(self.config.settings.test_mode.enabled)
        # Same reasoning for the profile's lead mode: it locks contact forms
        # and relaxes the website requirement, so it must be applied before
        # the first campaign screen is ever shown.
        self._apply_lead_mode()

        # And the reply mailbox, so the Followup tab knows where answers are
        # read from before the first profile switch rather than after it.
        self._refresh_mail_config()

        # Which senders Amazon SES accepts, so the Company tab can offer the
        # verified domains without sending the user to the profile manager
        # first. One call, off the GUI thread; see _warm_ses_identities.
        self._warm_ses_identities()

        # Status bar — busy indicator (hidden until a background load starts)
        self._busy_bar = QProgressBar()
        self._busy_bar.setRange(0, 0)   # indeterminate / marquee
        self._busy_bar.setMaximumWidth(160)
        self._busy_bar.setMaximumHeight(14)
        self._busy_bar.setTextVisible(False)
        self._busy_bar.hide()
        self._busy_label = QLabel()
        self._busy_label.hide()
        self.statusBar().addPermanentWidget(self._busy_label)
        self.statusBar().addPermanentWidget(self._busy_bar)
        self.statusBar().showMessage("Ready")

        # Pass DB to filter widgets (enables autocomplete + company count)
        self._propagate_db_to_filters()

        # Apply translations
        self.retranslate()

        # Ensure tab bar expands to fill width
        tab_bar = self.tabs.tabBar()
        tab_bar.setExpanding(True)
        tab_bar.setDrawBase(False)

        # Apply current theme and subscribe to future changes
        self._apply_tab_theme(ThemeManager.instance().current_theme)
        ThemeManager.instance().theme_changed.connect(self._apply_tab_theme)

    def _apply_tab_theme(self, theme_name: str) -> None:
        """Re-style header widgets and profile label when the theme changes."""
        c = ThemeManager.instance().colors
        self.db_tools_btn.setStyleSheet(
            f"background-color: {c['bg_header']}; color: {c['text_secondary']};"
            f" font-size: 12px; padding: 4px 10px; border-radius: 4px;"
        )
        self.profile_header_label.setStyleSheet(
            f"color: {c['accent_green']}; font-size: 12px; font-weight: bold; margin-right: 4px;"
        )

    def _update_profile_header_label(self) -> None:
        """Refresh the read-only profile name label in the header."""
        name = self._get_active_profile()
        self.profile_header_label.setText(f"👤 {name}")

    def _get_app_title(self) -> str:
        """Return the active app title from config (set by the active company profile)."""
        return self.config.settings.company.app_title

    def retranslate(self):
        """Update all UI text (window title, tab labels, child tabs) to the current language."""
        i18n = self.i18n

        # Window title + header (uses config, not i18n — set per company profile)
        app_title = self._get_app_title()
        self.setWindowTitle(app_title)

        # Header
        self.title_label.setText(f"📧 {app_title}")
        self.db_tools_btn.setText(
            f"🔧 {i18n.t(K.enrichment.db_tools_btn)}"
        )
        self.lang_selector.update_display()

        # Tab titles with icons (8 main tabs — Templates merged into Company tab)
        tab_labels = [
            f"📊 {i18n.t(K.tabs.dashboard)}",
            f"📤 {i18n.t(K.tabs.campaigns)}",
            f"🏷️ {i18n.t(K.tabs.wz)}",
            f"📊 {i18n.t(K.tabs.tracking)}",
            f"🔄 {i18n.t(K.tabs.campaign_manager)}",
            f"📅 {i18n.t(K.tabs.scheduled)}",
            f"⚙️ {i18n.t(K.tabs.settings)}",
            f"🏢 {i18n.t(K.tabs.company)}",
            f"📋 {i18n.t(K.tabs.logs)}",
        ]

        for i, label in enumerate(tab_labels):
            self.tabs.setTabText(i, label)

        # Retranslate all tabs that support i18n
        for tab in (
            self.dashboard_tab, self.campaigns_tab, self.wz_tab, self.tracking_tab,
            self.campaign_manager_tab, self.settings_tab, self.company_tab,
            self.logs_tab,
        ):
            if hasattr(tab, 'retranslate'):
                tab.retranslate()

        # Retranslate enrichment window if open
        if self._enrichment_window is not None:
            self._enrichment_window.retranslate()

    def on_language_changed(self, lang_code: str):
        """Switch UI language, save preference to config, and retranslate all tabs."""
        logger.info(f"Language changed to: {lang_code}")

        self.i18n.set_language(lang_code)

        self.config.settings.ui.language = lang_code
        self.retranslate()
        self.lang_selector.set_language(lang_code)
        save_settings(self, self.config)

    def connect_signals(self):
        """Wire up signals between tabs and campaign/tracking handlers."""
        self.sending_tab.preview_requested.connect(self.preview_email_campaign)
        self.sending_tab.launch_requested.connect(self._on_launch_requested)
        self.sending_tab.load_requested.connect(self.on_email_load_requested)
        self.sending_tab.settings_saved.connect(self._on_campaign_settings_saved)
        # "Refresh data" must re-read companies, not just the cached snapshot.
        self.sending_tab._filter_widget.refresh_data_requested.connect(self._on_manual_refresh_clicked)
        self.sending_tab._filter_widget.set_held_ids_provider(self._held_company_ids)
        self.sending_tab._filter_widget.review_groups_requested.connect(
            lambda: self._on_review_groups(self.sending_tab._filter_widget)
        )
        self.contact_forms_tab._filter_widget.review_groups_requested.connect(
            lambda: self._on_review_groups(self.contact_forms_tab._filter_widget)
        )

        self.wz_tab.assignments_changed.connect(self._on_wz_assignments_changed)
        # "Bearbeiten…" in either campaign filter opens the WZ tab on this profile.
        self.sending_tab._filter_widget.wz_edit_requested.connect(self._open_wz_tab)
        self.wz_tab.refresh_requested.connect(self._start_wz_codes_load)
        self._refresh_wz_tab_profiles()

        self.contact_forms_tab.send_requested.connect(self._on_forms_send)
        self.contact_forms_tab.auto_stop_triggered.connect(self._on_forms_stop)

        self.tracking_tab.refresh_requested.connect(self.refresh_tracking)
        self.tabs.currentChanged.connect(self._on_tab_changed)

        self.company_tab.smtp_settings_saved.connect(self.on_smtp_settings_saved)
        self.company_tab.profile_list_changed.connect(self.on_profile_list_changed)
        self.company_tab.profile_renamed.connect(self.on_profile_renamed)
        self.company_tab.profile_switched.connect(self._switch_profile)
        # The mode can be changed without switching profiles, so the locks
        # cannot wait for the next _switch_profile to hear about it.
        self.company_tab.lead_mode_changed.connect(
            lambda _mode: self._apply_lead_mode()
        )
        self.settings_tab.test_mode_changed.connect(self.on_test_mode_changed)
        self.settings_tab.database_reconnect_requested.connect(self.on_database_reconnect)
        self.settings_tab.silent_bcc_saved.connect(self.on_silent_bcc_saved)
        # The Company tab's per-firm KI box shows the app-wide phrase as its
        # placeholder; without this it would keep showing the old one until
        # the next profile switch.
        self.settings_tab.gemini_settings_saved.connect(
            self.company_tab._refresh_ki_intro_placeholder
        )
        self.settings_tab.reply_mailbox_saved.connect(self.on_reply_mailbox_saved)
        self.settings_tab.delivery_backend_saved.connect(
            self.on_delivery_backend_saved
        )
        self.settings_tab.release_test_sends_requested.connect(self._on_release_test_sends)
        self.settings_tab.cancel_scheduled_followups_requested.connect(
            self._on_cancel_scheduled_followups
        )

        self.dashboard_tab.refresh_requested.connect(self.refresh_dashboard)

        self.campaign_manager_tab.pause_requested.connect(self._on_campaign_manager_pause)
        self.campaign_manager_tab.stop_requested.connect(self._on_campaign_manager_stop)

        self.followup_tab.worker_started.connect(self._on_followup_worker_started)
        self.followup_tab.worker_stopped.connect(self._on_followup_worker_stopped)

        # Scheduled campaigns tab signals
        self.scheduled_campaigns_tab.cancel_campaign_requested.connect(self._on_cancel_scheduled)
        self.scheduled_campaigns_tab.view_detail_requested.connect(self._on_view_detail)
        self.scheduled_campaigns_tab.reschedule_requested.connect(self._on_reschedule)
        self.scheduled_campaigns_tab.release_test_requested.connect(self._on_release_test_scheduled)
        self.scheduled_campaigns_tab.cancel_followup_requested.connect(
            lambda fid: self.followup_ctrl.cancel(fid)
        )

        # Scheduler service signals
        self._scheduler_service.campaign_due.connect(self._on_campaign_due)
        self._scheduler_service.campaign_timed_out.connect(self._on_campaign_timed_out)
        self._scheduler_service.campaigns_missed.connect(self._on_campaigns_missed)
        self._scheduler_service.followup_due.connect(self._on_followup_due)
        self._scheduler_service.followups_missed.connect(self._on_followups_missed)

        # Orchestrator → UI handlers
        self.orchestrator.email_sent.connect(self._on_email_sent_for)
        self.orchestrator.email_failed.connect(self._on_email_failed_for)
        self.orchestrator.email_finished.connect(self._on_email_finished_for)
        self.orchestrator.email_form_stats.connect(self._on_email_form_stats_for)
        self.orchestrator.forms_progress.connect(self._on_forms_send_progress_for)
        self.orchestrator.forms_status.connect(self._on_forms_send_status_for)
        self.orchestrator.forms_stats_updated.connect(self._on_forms_send_stats_for)
        self.orchestrator.forms_sent.connect(self._on_forms_send_sent_for)
        self.orchestrator.forms_failed.connect(self._on_forms_send_failed_for)
        self.orchestrator.forms_skipped.connect(self._on_forms_send_skipped_for)
        self.orchestrator.forms_finished.connect(self._on_forms_send_finished_for)

    def setup_timers(self):
        """Initialize countdown timer, reply watch, and scheduler."""
        # Wire async runners — results come back on the main thread via signals.
        self._dashboard_runner.result.connect(self._on_dashboard_fetched)

        self.countdown_timer = QTimer()
        self.countdown_timer.timeout.connect(self.update_countdown)
        self.countdown_timer.start(1000)

        # Reply watch. The mailbox used to be read only at the moment a followup
        # went out - for the 18.09. case, 14 days after the answer had arrived
        # and long after it had been taken off the server. A firm marked
        # in_process stays marked, so seeing an answer ONCE is enough forever;
        # what matters is looking while it is still there.
        self._reply_watch_worker = None
        self.reply_watch_timer = QTimer()
        self.reply_watch_timer.timeout.connect(self._start_reply_watch)
        self._apply_reply_watch_settings()

        # The WZ analysis runs as a process of its own for weeks; its state
        # sits in the status bar, and an interrupted one is offered for resuming.
        self._wz_status = WZServiceStatus(lambda: self.db, self)
        self.statusBar().addPermanentWidget(self._wz_status)
        self._wz_status.state_read.connect(self._on_wz_state)
        self._wz_status.state_read.connect(self._maybe_reload_wz_codes)
        self._wz_status.start()
        QTimer.singleShot(1_000, self._warn_retired_ai_categories)

        self._scheduler_service.start()

    # =========================================================================
    # CAMPAIGN LOAD
    # =========================================================================

    def on_email_load_requested(self, limit: int, filters: dict):
        """[Signal: load_requested] Load companies via the filter engine and update sending tab."""
        if self._sent_history.when_fresh(
                "email_load", lambda: self.on_email_load_requested(limit, filters)):
            return  # runs once the history of the last send is in the engine
        try:
            if not self._filter_engine.is_loaded:
                # Engine still loading in background — trigger it if not already running.
                self._propagate_db_to_filters()
                logger.warning("FilterEngine not ready yet — company load will retry after engine loads")
                self.sending_tab.set_loaded(0)
                return

            if not self._filter_engine.is_loaded:
                logger.error("FilterEngine failed to load — cannot load companies")
                self.sending_tab.set_loaded(0)
                return

            # Always recompute with current email params — the engine is shared
            # between email and forms tabs, so the cache may reflect forms context.
            engine_params = EngineParams.from_filter_widget(
                filters,
                campaign_type='email',
                profile_id=self._get_active_profile_id(),
            )
            # The count label reads the held IDs through the same provider, so
            # the number it shows is the number this load returns.
            reserved, locked = self._held_company_ids()
            engine_params.reserved_ids = reserved
            self._filter_engine.recompute_all(engine_params)
            included_ids = self._filter_engine.get_included()
            # Locked IDs (running campaigns) come off before the limit: taken
            # off after it, a limit below the total came back short although
            # enough companies were left.
            if locked:
                before = len(included_ids)
                included_ids = [i for i in included_ids if i not in locked]
                logger.info(f"Campaign lock: excluded {before - len(included_ids)} locked IDs")
            included_ids = included_ids[:limit]
            companies = self.campaign_controller.get_companies_by_ids(included_ids, limit=limit)
            if len(companies) < len(included_ids):
                # The engine counts from a snapshot; rows deleted from the
                # database since then pass the filters but cannot be fetched.
                logger.warning(
                    f"Load: {len(included_ids) - len(companies)} of {len(included_ids)} "
                    f"selected companies no longer exist in the database — the filter "
                    f"snapshot is stale, 'Refresh data' reloads it"
                )
            self.loaded_companies = companies
            self.sending_tab.set_loaded(len(companies))
            # Refresh the label from the same moment, so both numbers agree.
            self.sending_tab._filter_widget.set_engine(self._filter_engine)
            failed_n = self.campaign_controller.count_failed_companies(
                [c['id'] for c in companies],
                profile_name=self._get_active_profile_id(),
            )
            self.sending_tab.set_failed_badge(failed_n)
            logger.info(f"Loaded {len(companies)} companies for email campaign")
        except Exception as e:
            logger.error(f"Failed to load companies: {e}")
            self.sending_tab.set_loaded(0)

    def _open_enrichment_window(self) -> None:
        """Open (or bring to front) the non-modal DB Tools / AI Enricher window."""
        if self._enrichment_window is None:
            self._enrichment_window = EnrichmentWindow(
                db_manager=self.db,
                config=self.config,
                parent=None,  # non-modal: no parent
                profile_id=self._get_active_profile_id(),
            )
            self._enrichment_window.db_changed.connect(self.refresh_dashboard)
            self._enrichment_window.db_changed.connect(
                self._refresh_filter_engine_after_enrichment
            )
            self._enrichment_window.language_changed.connect(self.on_language_changed)
            self._enrichment_window.load_into_campaign.connect(
                self.on_discovery_companies_loaded
            )
            self._enrichment_window.destroyed.connect(
                self._on_enrichment_window_closed
            )
        self._enrichment_window.show()
        self._enrichment_window.raise_()
        self._enrichment_window.activateWindow()

    def _on_enrichment_window_closed(self) -> None:
        """Reset the window reference when the user closes it."""
        self._enrichment_window = None

    def _refresh_filter_engine_after_enrichment(self) -> None:
        """[Signal: EnrichmentWindow.db_changed] Rebuild the filter snapshot.

        The filter engine works from a point-in-time snapshot of ``companies``,
        cached on disk between runs. Enrichment writes email, CEO and industry
        straight to the database, so without this the campaign rules keep
        judging those companies on pre-enrichment data — a company that just
        gained an email and a CEO still gets dropped for having neither, which
        is impossible to work out from the UI.

        Reload is asynchronous; the review step gives it time to finish.
        """
        if not self.db.is_connected():
            return
        try:
            self._app_cache.clear_all()
        except Exception as exc:
            logger.warning(f"Could not clear app cache after enrichment: {exc}")
        self._propagate_db_to_filters()
        self._start_wz_codes_load()
        logger.info("Enrichment changed company data — FilterEngine reload scheduled")

    def on_discovery_companies_loaded(self, company_ids: list) -> None:
        """[Signal: EnrichmentWindow.load_into_campaign] Load a discovery batch.

        Discovery hands over an explicit ID list rather than a filter, so the
        normal campaign rules (already contacted, no email, junk website,
        reserved by a scheduled campaign, locked by another profile's live
        campaign) would be bypassed. They are re-applied here as an
        intersection, and whatever the rules removed is reported — silently
        emailing a company twice would be far worse than a short list.

        Args:
            company_ids: Approved company IDs from the discovery review.
        """
        if not company_ids:
            return
        if self._sent_history.when_fresh(
                "discovery", lambda: self.on_discovery_companies_loaded(company_ids)):
            return  # runs once the history of the last send is in the engine

        requested = list(dict.fromkeys(int(i) for i in company_ids))
        eligible, reasons = self._apply_campaign_rules(requested)

        companies = self.campaign_controller.get_companies_by_ids(
            eligible, limit=len(eligible) or 1
        )
        self.loaded_companies = companies
        self.sending_tab.set_loaded(len(companies))
        try:
            failed_n = self.campaign_controller.count_failed_companies(
                [c['id'] for c in companies],
                profile_name=self._get_active_profile_id(),
            )
            self.sending_tab.set_failed_badge(failed_n)
        except Exception as exc:
            logger.warning(f"Could not compute the failed badge: {exc}")

        dropped = len(requested) - len(companies)
        logger.info(
            f"Discovery batch loaded: {len(companies)} of {len(requested)} "
            f"companies ({dropped} excluded by campaign rules)"
        )
        i18n = self.i18n
        message = i18n.t(K.discovery.loaded_msg).format(n=len(companies), total=len(requested))
        if dropped:
            message += "\n\n" + i18n.t(K.discovery.loaded_dropped).format(n=dropped)
            message += "\n" + self._format_exclusions(requested, companies, reasons)
        QMessageBox.information(
            self, i18n.t(K.discovery.tab_title), message
        )
        self.tabs.setCurrentWidget(self.campaigns_tab)

    def _apply_campaign_rules(self, requested: list) -> list:
        """Filter an externally supplied ID list through the campaign safety rules.

        Only the *safety* rules apply: CEO requirement, sent-history exclusion,
        dedup, junk website, reserved and locked IDs. The user's scoping filters
        (country / PLZ / city / industry / source) describe a different search
        than the one that produced this list and would simply discard it.

        Companies inserted after the filter engine's snapshot was taken are not
        in it yet. Those are passed through untouched — a row created seconds
        ago cannot have send history, cannot be reserved, and its email/junk
        state is what the discovery review already showed the user.

        Args:
            requested: Company IDs to filter.

        Returns:
            Tuple ``(eligible, reasons)`` — the eligible subset in the
            requested order, and ``{company_id: [rule names]}`` explaining the
            ones that were dropped. Falls back to *requested* with no reasons
            when the engine is unavailable.
        """
        if not self._filter_engine.is_loaded:
            logger.warning(
                "FilterEngine not ready — loading the discovery batch unfiltered"
            )
            return requested, {}

        try:
            safety_filters = dict(self.sending_tab.get_filters())
            for scoping_key in (
                "filter_countries", "filter_plz_list", "filter_city_tags",
                "filter_industry_tags", "filter_industry_exclude_tags",
                "filter_source_tags", "filter_wz_codes",
            ):
                safety_filters[scoping_key] = []
            safety_filters["wz_invalid"] = False
            engine_params = EngineParams.from_filter_widget(
                safety_filters,
                campaign_type='email',
                profile_id=self._get_active_profile_id(),
            )
            engine_params.reserved_ids = frozenset(
                self.scheduled_ctrl.get_reserved_company_ids()
            )
            self._filter_engine.recompute_all(engine_params)

            known = self._filter_engine.known_ids(requested)
            included = set(self._filter_engine.get_included())
            locked = self.campaign_registry.get_locked_company_ids()
            eligible = [
                i for i in requested
                if i not in locked and (i not in known or i in included)
            ]

            reasons = self._filter_engine.excluding_rules(
                [i for i in requested if i not in eligible]
            )
            for company_id in requested:
                if company_id in locked:
                    reasons.setdefault(company_id, []).append("locked")

            revived = self._revive_stale_exclusions(reasons, locked)
            if revived:
                eligible = [i for i in requested if i in eligible or i in revived]
            logger.info(f"Discovery batch exclusions: {reasons}")
            return eligible, reasons
        except Exception as exc:
            logger.error(f"Could not apply campaign rules to the discovery batch: {exc}")
            return requested, {}

    #: Rules that depend only on the company's own row, so they can be
    #: re-checked against the live database when the snapshot looks stale.
    _DATA_ONLY_RULES = frozenset({'base_email', 'require_ceo', 'junk_website'})

    def _revive_stale_exclusions(self, reasons: dict, locked: set) -> set:
        """Re-admit companies the snapshot rejected on data the DB has since gained.

        The filter engine reads a point-in-time snapshot, and enrichment writes
        email and CEO straight to the database. Between the two, a company that
        now has both is still judged as having neither. The reload triggered on
        ``db_changed`` closes that window, but a user who clicks Load while it
        is still running would hit exactly the same wall — so exclusions caused
        *only* by row-local rules are verified against the live row.

        Rules involving other companies or history (dedup, sent, reserved) are
        never second-guessed here: they cannot be checked from one row, and
        getting them wrong means emailing someone twice.

        Args:
            reasons: ``{company_id: [rule names]}``; entries are cleared in
                place for companies that turn out to be eligible.
            locked: IDs held by a running campaign — never revived.

        Returns:
            The set of company IDs that should be admitted after all.
        """
        candidates = [
            company_id for company_id, rules in reasons.items()
            if rules and company_id not in locked
            and set(rules) <= self._DATA_ONLY_RULES
        ]
        if not candidates:
            return set()

        try:
            rows = self.campaign_controller.get_companies_by_ids(
                candidates, limit=len(candidates)
            )
        except Exception as exc:
            logger.warning(f"Could not re-check stale exclusions: {exc}")
            return set()

        # base_email covers three conditions, so re-admitting on the e-mail
        # alone would smuggle a website-less company into a campaign that
        # still requires one.
        needs_website = not is_email_only(self.config.settings.campaign.lead_mode)

        revived: set = set()
        for row in rows:
            company_id = int(row['id'])
            rules = set(reasons.get(company_id) or ())
            if 'base_email' in rules:
                if not (row.get('email') or '').strip():
                    continue
                if needs_website and not (row.get('website') or '').strip():
                    continue
            if 'require_ceo' in rules and not (row.get('ceo_name') or '').strip():
                continue
            if 'junk_website' in rules:
                continue  # not exposed on this row shape — trust the snapshot
            revived.add(company_id)
            reasons.pop(company_id, None)
            logger.info(
                f"Company {company_id} was excluded by {sorted(rules)} from a "
                f"stale snapshot but the database disagrees — admitting it"
            )
        return revived

    #: SES guard stop code → the i18n key of the message that explains it.
    _SES_GUARD_TEXTS = {
        STOP_PAUSED: K.ses_guard.paused,
        STOP_QUOTA: K.ses_guard.quota,
        STOP_REVIEW: K.ses_guard.review,
        STOP_BOUNCES: K.ses_guard.bounces,
    }

    #: Filter-engine rule name → the i18n key explaining it to a user.
    _RULE_EXPLANATIONS = {
        # base_email fires on three different things, and saying only "no
        # email address" sent people looking for an address that was there.
        # The e-mail-only variant is picked by _rule_explanation().
        'base_email': K.discovery.rule_base_email,
        'base_email_only': K.discovery.rule_base_email_only,
        'base_forms': K.discovery.rule_no_form,
        'require_ceo': K.discovery.rule_no_ceo,
        'junk_website': K.discovery.rule_junk,
        'skip_this': K.discovery.rule_contacted,
        'skip_any': K.discovery.rule_contacted_any,
        'reserved_ids': K.discovery.rule_reserved,
        'locked': K.discovery.rule_locked,
        'same_website': K.discovery.rule_dup_website,
        'same_organisation': K.discovery.rule_dup_organisation,
        'manual_excluded': K.discovery.rule_manual_excluded,
        'same_email': K.discovery.rule_dup_email,
        'same_ceo': K.discovery.rule_dup_ceo,
        'same_phone': K.discovery.rule_dup_phone,
        'same_address': K.discovery.rule_dup_address,
    }

    def _rule_explanation(self, rule: str) -> str:
        """Return the user-facing reason for one filter-engine rule.

        Args:
            rule: Rule name as the engine reports it.

        Returns:
            Translated explanation; the rule name itself when it has none.
            ``base_email`` resolves to the wording that matches the active
            lead mode, since a website is only a reason to exclude in one.
        """
        if rule == 'base_email' and is_email_only(self.config.settings.campaign.lead_mode):
            rule = 'base_email_only'
        key = self._RULE_EXPLANATIONS.get(rule)
        return self.i18n.t(key) if key else rule

    def _on_review_groups(self, filter_widget) -> None:
        """Open the name-group review dialog for the current filter result.

        Only the companies that currently pass the filters are offered, so the
        user reviews the set they are about to mail rather than the whole DB.

        Args:
            filter_widget: The CampaignFilterWidget that requested the review.
        """
        if self._sent_history.when_fresh(
                "review_groups", lambda: self._on_review_groups(filter_widget)):
            return  # runs once the history of the last send is in the engine
        if self._filter_engine is None or not self._filter_engine.is_loaded:
            QMessageBox.information(
                self,
                self.i18n.t(K.org_group_preview.title),
                self.i18n.t(K.org_group_preview.no_data),
            )
            return
        try:
            included = self._filter_engine.get_included()
            rows = self.campaign_controller.get_companies_by_ids(
                included, limit=len(included) or 1
            )
            candidates = [
                (int(r["id"]), r.get("firma") or r.get("name") or "", r.get("website") or "")
                for r in rows
            ]
            dialog = OrgGroupPreviewDialog(candidates, parent=self)
            if dialog.exec():
                filter_widget.set_manual_excluded_ids(dialog.selected_ids())
                logger.info(
                    "Group review: %d companies excluded by hand",
                    len(dialog.selected_ids()),
                )
        except Exception as exc:
            logger.error(f"Group review failed: {exc}", exc_info=True)
            QMessageBox.warning(
                self,
                self.i18n.t(K.org_group_preview.title),
                str(exc),
            )

    def _format_exclusions(
        self, requested: list, companies: list, reasons: dict
    ) -> str:
        """Render one line per dropped company naming the rule that dropped it.

        "Excluded by the campaign rules" leaves the user guessing between half a
        dozen possibilities; the rule that actually fired is the one thing worth
        showing, and it is what tells them whether to change a filter or accept
        the result.

        Args:
            requested: All company IDs that were asked for.
            companies: The rows that survived.
            reasons: ``{company_id: [rule names]}`` from the filter engine.

        Returns:
            A newline-separated block, capped so the dialog stays readable.
        """
        loaded_ids = {int(c['id']) for c in companies}
        dropped_ids = [i for i in requested if i not in loaded_ids]
        names = self._company_names(dropped_ids)

        lines: list[str] = []
        for company_id in dropped_ids[:12]:
            rules = reasons.get(company_id) or []
            if rules:
                explained = ", ".join(
                    self._rule_explanation(r) for r in rules
                )
            else:
                explained = self.i18n.t(K.discovery.rule_unknown)
            lines.append(f"  • {names.get(company_id, company_id)} — {explained}")
        if len(dropped_ids) > 12:
            lines.append(f"  … +{len(dropped_ids) - 12}")
        return "\n".join(lines)

    def _company_names(self, company_ids: list) -> dict:
        """Return ``{company_id: name}`` for the given IDs.

        Args:
            company_ids: IDs to look up.
        """
        if not company_ids:
            return {}
        try:
            rows = self.campaign_controller.get_companies_by_ids(
                company_ids, limit=len(company_ids)
            )
            return {int(r['id']): r.get('firma') or str(r['id']) for r in rows}
        except Exception as exc:
            logger.warning(f"Could not resolve company names: {exc}")
            return {}

    def _on_wz_state(self, service: dict) -> None:
        """[Signal: WZServiceStatus.state_read] Reload what the WZ analysis filled.

        The analysis writes CEO, e-mail and address into ``companies`` for
        weeks, while the campaign filter works from a snapshot. Once enough
        companies are new (``wz.refresh_after_companies``), or some are new and
        ``wz.refresh_minutes`` have passed, the snapshot is reloaded: not while
        a reload or a modal dialog (e.g. the group review) is open, then at
        the next read.
        """
        from controllers.wz_service_controller import should_refresh

        companies = int(service.get("companies_updated") or 0)
        now = time.monotonic()
        if self._wz_refreshed_at is None or companies < self._wz_refreshed_at[0]:
            self._wz_refreshed_at = (companies, now)  # what the snapshot has
            return
        filled, since = self._wz_refreshed_at
        busy = (QApplication.activeModalWidget() is not None
                or (self._engine_loader is not None and self._engine_loader.is_loading()))
        wz = self.config.settings.wz
        if should_refresh(companies - filled, (now - since) / 60, busy,
                          wz.refresh_after_companies, wz.refresh_minutes):
            logger.info(f"WZ analysis filled {companies - filled} companies: "
                        f"reloading the campaign data")
            self._wz_refreshed_at = (companies, now)
            self._refresh_filter_engine_after_enrichment()

    def _maybe_reload_wz_codes(self, service: dict) -> None:
        """[Signal: WZServiceStatus.state_read] Re-read the WZ codes once the analysis produced new verdicts.

        Throttled by ``wz.codes_refresh_minutes`` (default 10); never while a
        load or a modal dialog is open.
        """
        from controllers.wz_service_controller import analysed_sites, should_reload_wz_codes

        analysed = analysed_sites(service)
        if self._wz_codes_read_at is None:
            self._wz_codes_read_at = (analysed, time.monotonic())
            return
        at_load, since = self._wz_codes_read_at
        if at_load is None:
            self._wz_codes_read_at = (analysed, since)
            return
        busy = (QApplication.activeModalWidget() is not None or self._wz_loader.is_loading()
                or (self._engine_loader is not None and self._engine_loader.is_loading()))
        if should_reload_wz_codes(analysed, at_load, (time.monotonic() - since) / 60,
                                  busy, self.config.settings.wz.codes_refresh_minutes):
            logger.info("WZ analysis produced new verdicts: re-reading the WZ codes")
            self._start_wz_codes_load(analysed)

    def _wz_available(self) -> bool:
        """Whether the WZ tab can read codes: a database is set.

        The one WZ capability check; ``WzStore(self.db)`` serves every WZ
        read, and a database without WZ tables reports its own error.
        """
        return self.db is not None

    def _start_wz_codes_load(self, analysed: int | None = None) -> None:
        """Read the WZ codes snapshot in the background.

        Args:
            analysed: The service's verdict count now, remembered for the
                refresh policy (None keeps the previous figure).
        """
        if not self._wz_available():
            return
        previous = self._wz_codes_read_at[0] if self._wz_codes_read_at else None
        self._wz_codes_read_at = (analysed if analysed is not None else previous,
                                  time.monotonic())
        self.wz_tab.set_loading(True)
        self._wz_loader.start()

    def _on_wz_codes_loaded(self, result) -> None:
        """[Signal: WZCodeLoader.loaded] Hand new WZ codes to the filter."""
        self._wz_result = result
        self._filter_engine.set_wz_store(result.store, result.aligned, result.aligned_store)
        self._refresh_filter_counts()
        self.wz_tab.set_result(result)
        state = "cached, refreshing" if result.stale else "fresh"
        logger.info(f"WZ codes loaded ({state}): {result.counts.companies} analysed companies")

    def _on_wz_codes_failed(self, message: str) -> None:
        """[Signal: WZCodeLoader.failed] Keep the previous codes; say so."""
        self.wz_tab.set_loading(False)
        self.statusBar().showMessage(
            self.i18n.t(K.wz_tree.load_failed)
            .format(error=message), 10_000)

    def _refresh_filter_counts(self) -> None:
        """Recount both campaign filters from the engine's current state."""
        for widget in (self.sending_tab._filter_widget, self.contact_forms_tab._filter_widget):
            try:
                widget.set_engine(self._filter_engine)
            except Exception as exc:  # noqa: BLE001 - one widget must not block the other
                logger.warning(f"Could not refresh a filter count: {exc}")

    def _on_wz_assignments_changed(self, profile_id: str) -> None:
        """[Signal: WZTab.assignments_changed] The active profile's filters follow."""
        if profile_id == self._get_active_profile_id():
            self._apply_wz_assignment()

    def _open_wz_tab(self) -> None:
        """[Signal: wz_edit_requested] Show the WZ tab on the active profile's rows."""
        self.tabs.setCurrentWidget(self.wz_tab)
        self.wz_tab.show_profile(self._get_active_profile_id(), only_profile=True)

    def _refresh_wz_tab_profiles(self) -> None:
        """Give the WZ tab the current profile list (after create/rename/delete)."""
        try:
            self.wz_tab.set_profiles(self._wz_ctrl.profiles(), self._get_active_profile_id())
        except Exception as exc:  # noqa: BLE001 - the tab keeps its old list
            logger.warning(f"Could not refresh the WZ tab's profiles: {exc}")

    def _warn_retired_ai_categories(self) -> None:
        """Once: name the profiles the retired AI categories used to restrict.

        Those profiles select every industry until WZ codes are assigned to
        them; the notice is remembered in ``wz.retired_ai_warning_shown``.
        """
        from shared.retired_ai_categories import restricted_profiles
        if self.config.settings.wz.retired_ai_warning_shown:
            return
        try:
            profiles = self._wz_ctrl.profiles()
            names = restricted_profiles(self.config.retired_ai_file(), profiles)
        except Exception as exc:  # noqa: BLE001 - a notice must not stop the start
            logger.warning(f"Could not read the retired AI categories: {exc}")
            return
        if names:
            body = self.i18n.t(K.wz_tree.retired_ai_body)
            QMessageBox.warning(
                self, self.i18n.t(K.wz_tree.retired_ai_title),
                body.format(profiles="\n".join(f"• {name}" for name in names)))
        self.config.settings.wz.retired_ai_warning_shown = True
        save_settings(self, self.config, quiet=True)

    def _apply_wz_assignment(self) -> None:
        """Push the active profile's WZ target industries into the e-mail filter.

        The contact-forms filter has no WZ row: its load takes the companies
        this profile already e-mailed, chosen through the e-mail filter.
        """
        from shared.wz_assignment import ERROR_UNREADABLE, invalid
        try:
            assignment = self._wz_ctrl.get(self._get_active_profile_id())
        except Exception as exc:  # noqa: BLE001 - fail closed: nothing qualifies
            logger.error(f"Could not read the WZ assignment: {exc}")
            assignment = invalid(ERROR_UNREADABLE)
        self.sending_tab._filter_widget.set_locked_wz(
            list(assignment.codes), assignment.match, assignment.error)

    def _on_manual_refresh_clicked(self) -> None:
        """[Signal: refresh_data_btn.clicked] Full cache wipe + FilterEngine reload.

        For the case where DB state changed outside the app (external SQL
        client, second instance, DB restore/reconnect). Cheap enough to run
        anytime — worst case it re-fetches data that's already fresh.
        """
        if not self.db.is_connected():
            logger.info("Manual refresh skipped: DB not connected")
            return
        try:
            self._app_cache.clear_all()
        except Exception as exc:
            logger.warning(f"Manual refresh: app_cache.clear_all failed: {exc}")
        # Re-run the same path as profile switch — kicks FilterEngineLoader off.
        self._propagate_db_to_filters()
        self._start_wz_codes_load()
        logger.info("Manual refresh: cache cleared, FilterEngine reload scheduled")

    def _on_campaign_settings_saved(self, settings: dict) -> None:
        """Persist campaign timing settings to the active profile."""
        profile_name = self._get_active_profile()
        try:
            save_keys = {
                k: settings[k]
                for k in ("letter_1_days_before", "letter_2_days_before",
                          "letter_1_date", "letter_2_date",
                          "delay_between_emails", "send_forms_enabled")
                if k in settings
            }
            self.profile_manager.save_campaign_settings(profile_name, save_keys)
        except Exception as e:
            logger.warning(f"Could not save campaign settings to profile: {e}")

    def followup_sending_enabled(self) -> bool:
        """Is follow-up sending switched on? The app-wide brake.

        Read live from ``followup.sending_enabled`` rather than cached, so the
        switch takes effect without a restart, and asked by every path that
        could send a follow-up: the scheduler before it offers a due one, this
        window before it starts one, and the Followup tab before its Send
        button does anything.

        It defaults to ON, so an older config.json behaves as before.
        """
        return self.config.settings.followup.sending_enabled

    def _resolve_mailbox(self):
        """The mailbox the ACTIVE profile's replies are read from, or None.

        Resolved here rather than in the tab because this is where the profile
        manager and the app config both live; the tab is handed the answer, so
        there is exactly one resolution point and nothing to drift.
        """
        from shared.reply_mailbox import resolve_for_profile

        try:
            name = self.profile_manager.get_active_profile()
            return resolve_for_profile(self.profile_manager.load_profile(name), self.config)
        except Exception as exc:
            logger.warning(f"Reply mailbox could not be resolved: {exc}")
            return None

    def _refresh_mail_config(self) -> None:
        """Re-read the SMTP config and the reply mailbox, and push both down.

        Four call sites used to write the same pair of assignments by hand; the
        reply mailbox would have made it six. Followups read these, so a change
        that does not reach here only takes effect after a restart.
        """
        from workers.reply_check_worker import groups_for_profile

        self.smtp_config = self.config.get_smtp_config()
        self.mailbox = self._resolve_mailbox()
        self.followup_tab.smtp_config = self.smtp_config
        self.followup_tab.mailbox = self.mailbox
        # The tab has no profile manager; it is handed the question, not the
        # means to answer it. Called inside the worker thread.
        db_key = self.followup_tab.profile_name
        self.followup_tab.reply_groups = (
            lambda: groups_for_profile(self.profile_manager, self.config, db_key)
        )

    def _warm_ses_identities(self) -> None:
        """Fill the Amazon SES identity cache in the background, once.

        The cache in ``shared.ses_identities`` is module-level and shared by
        the Company tab, the profile manager and the Excel export, but nothing
        filled it until the profile manager was opened — so on a fresh start
        the Company tab's domain picker said "no verified domains known" on an
        account with fourteen of them, and sent the user to another window to
        press Refresh. Nothing on the GUI thread may call AWS (984 ms measured,
        the full timeout when the network is down), hence the runner.

        Silent by design: a failure here costs nobody anything the surfaces do
        not already explain. ``load_identity_index`` never raises, logs its own
        error and stores it, and every reader renders the cold state honestly.
        """
        from shared import ses_identities
        from shared.campaign_settings import delivery_credentials
        from ui.widgets.async_probe import start_probe

        credentials = delivery_credentials(self.config)
        if not ses_identities.credentials_complete(credentials):
            return

        def show(_result) -> None:
            # The picker and the verdict both read the cache; the fetch has
            # already written it, so this only has to repaint.
            try:
                self.company_tab._paint_delivery_state()
            except Exception as exc:
                logger.debug(f"SES warm-up: could not repaint the company tab: {exc}")

        start_probe(
            self,
            None,
            lambda: ses_identities.load_identity_index(credentials),
            show,
            self._ses_warmups,
        )

    def on_silent_bcc_saved(self, addresses: list) -> None:
        """[Signal: SettingsTab.silent_bcc_saved] Refresh the cached SMTP config.

        Followups read ``self.smtp_config``, so without this the new global
        monitoring list would only take effect after a restart.
        """
        self._refresh_mail_config()
        logger.info(f"Global Silent BCC updated ({len(addresses)} address(es))")

    # =========================================================================
    # REPLY WATCH (periodic, all profiles)
    # =========================================================================

    def _apply_reply_watch_settings(self) -> None:
        """(Re)arm the reply-watch timer from config, or stop it when disabled."""
        mail = self.config.settings.mail
        minutes = max(1, mail.watch_interval_minutes)
        self.reply_watch_timer.stop()
        if mail.watch_enabled:
            self.reply_watch_timer.start(minutes * 60_000)
            logger.info(f"Reply watch armed: every {minutes} min, all profiles")
        else:
            logger.info("Reply watch disabled in settings")

    def _reply_watch_blocked_by(self) -> str | None:
        """Why this tick must be skipped, or None when it may run.

        Two connections into the same mailbox and two writers on the same rows
        buy nothing: a send already scans the mailbox itself before mailing.
        """
        worker = self._reply_watch_worker
        if worker is not None and worker.isRunning():
            return "previous pass still running"
        # A followup reads the mailbox itself before it sends. An e-mail campaign
        # does not, and it is the moment bounces matter most: rows it adds during
        # a pass only hold the watermark back, see ReplyCheck._advance.
        if any(
            session.campaign_type == "followup"
            for session in self.campaign_registry.get_all_sessions()
        ):
            return "a followup is running"
        # By attribute NAME: renaming one of these without touching this list
        # turns the guard off silently, and two connections into one mailbox
        # write the same rows twice. test_reply_watch pins the pair.
        for attr in ("followup_worker", "imap_worker", "reply_check_worker"):
            running = getattr(getattr(self, "followup_tab", None), attr, None)
            if running is not None and running.isRunning():
                return f"followup tab is busy ({attr})"
        return None

    def _start_reply_watch(self) -> None:
        """[Timer] Read every reply mailbox once and mark the firms that answered."""
        blocked = self._reply_watch_blocked_by()
        if blocked:
            logger.debug(f"Reply watch skipped: {blocked}")
            return
        if self.db is None:
            return

        from workers.reply_check_worker import (
            ReplyCheckWorker,
            groups_for_all_profiles,
        )

        worker = ReplyCheckWorker(
            self.db,
            lambda: groups_for_all_profiles(self.profile_manager, self.config),
            parent=self,
        )
        worker.log.connect(lambda line: logger.info(line))
        worker.error.connect(lambda line: logger.warning(line))
        worker.reply_found.connect(self._on_reply_watch_found)
        worker.check_done.connect(self._on_reply_watch_done)
        worker.bounces_found.connect(self.ses_guard.note_bounced)
        self._reply_watch_worker = worker
        worker.start()

    def _on_reply_watch_found(self, email_sent_id: int, profile_name: str, address: str) -> None:
        """[Signal: ReplyWatchWorker.reply_found] Log one recorded answer."""
        logger.info(
            f"Reply watch: {address or '?'} answered "
            f"(id={email_sent_id}, profile={profile_name or '?'}) - no followup will be sent"
        )

    def _on_reply_watch_done(self, found: int, mailboxes: int) -> None:
        """[Signal: ReplyWatchWorker.check_done] Refresh what the answers changed."""
        self._reply_watch_worker = None
        if not found:
            return
        logger.info(f"Reply watch: {found} answer(s) recorded across {mailboxes} mailbox(es)")
        try:
            if hasattr(self.followup_tab, "on_refresh_list"):
                self.followup_tab.on_refresh_list()
        except Exception as exc:
            logger.warning(f"Reply watch: refresh after {found} answer(s) failed: {exc}")

    # =========================================================================
    # SES ACCOUNT GUARD (one account, every profile)
    # =========================================================================

    def _build_ses_guard(self) -> SesAccountGuard:
        """Create the guard and follow the registry from here on."""
        guard = SesAccountGuard(
            read_state=lambda: ses_sender.read_account_state(self.smtp_config),
            pending_recipients=self._pending_recipients,
            start_bounce_pass=self._start_reply_watch,
            limits=GuardLimits(
                bounce_percent=self.config.settings.delivery.bounce_pause_percent,
                min_sent=self.config.settings.delivery.bounce_pause_min_sent,
            ),
            parent=self,
        )
        guard.stop_required.connect(self._on_ses_guard_stop)
        guard.quota_short.connect(self._on_ses_quota_short)
        self.campaign_registry.session_added.connect(self._on_mail_session_added)
        self.campaign_registry.session_removed.connect(
            lambda _pid: self._sync_ses_guard()
        )
        return guard

    def _mail_sessions(self) -> list:
        """The sessions that send through the SES account."""
        return [
            session
            for session in self.campaign_registry.get_all_sessions()
            if session.campaign_type in ("email", "followup")
        ]

    def _sync_ses_guard(self) -> None:
        """Run the guard exactly while mail goes out over SES."""
        over_ses = (
            mail_sender.backend_of(self.smtp_config or {}) == mail_sender.BACKEND_SES
        )
        active = over_ses and bool(self._mail_sessions())
        if not active:
            self._ses_guard_paused.clear()
        self.ses_guard.set_active(active)

    def _on_mail_session_added(self, profile_id: str) -> None:
        """[Signal: session_added] A session started while the guard is stopped waits.

        Every way of starting a run ends here, scheduled ones included, so a
        stop cannot be walked around by a campaign that happens to fall due.
        """
        self._sync_ses_guard()
        session = self.campaign_registry.get_session(profile_id)
        if session is not None and self.ses_guard.stopped:
            self._pause_for_guard(session)

    def _pause_for_guard(self, session) -> None:
        """Pause one mail session, remembering that the guard did it."""
        if session.campaign_type not in ("email", "followup") or session.is_paused:
            return
        session.worker.pause()
        self.campaign_registry.update_session(session.profile_id, is_paused=True)
        self._ses_guard_paused.add(session.profile_id)

    def _pending_recipients(self) -> int:
        """Recipients still to go, Silent BCC samples included."""
        pending = 0.0
        for session in self._mail_sessions():
            left = max(0, session.total - session.current)
            copies = bcc_copy_target(session.total) * left / max(1, session.total)
            pending += left + copies
        return int(pending)

    def _on_ses_guard_stop(self, code: str, detail: str, can_continue: bool) -> None:
        """[Signal: SesAccountGuard.stop_required] Pause all mail and ask.

        Non-modal, so the run stays stoppable behind it, and the question is
        still there whenever somebody comes back to the machine.
        """
        for session in self._mail_sessions():
            self._pause_for_guard(session)

        box = QMessageBox(self)
        box.setIcon(QMessageBox.Icon.Warning)
        box.setWindowTitle(self.i18n.t(K.ses_guard.title))
        box.setText(self.i18n.t(self._SES_GUARD_TEXTS[code]).format(detail=detail))
        if can_continue:
            go_on = box.addButton(
                self.i18n.t(K.ses_guard.continue_), QMessageBox.ButtonRole.AcceptRole
            )
            go_on.clicked.connect(self._continue_after_ses_guard)
            box.addButton(
                self.i18n.t(K.ses_guard.keep_paused), QMessageBox.ButtonRole.RejectRole
            )
        else:
            box.addButton(QMessageBox.StandardButton.Ok)
        box.setModal(False)
        box.show()

    def _continue_after_ses_guard(self) -> None:
        """The operator takes the decision: resume what the guard paused."""
        logger.warning("SES guard stop overridden by the operator")
        self.ses_guard.release()
        for profile_id in self._ses_guard_paused:
            session = self.campaign_registry.get_session(profile_id)
            if session is not None and session.is_paused:
                session.worker.resume()
                self.campaign_registry.update_session(profile_id, is_paused=False)
        self._ses_guard_paused.clear()

    def _on_ses_quota_short(self, remaining: int, pending: int) -> None:
        """[Signal: SesAccountGuard.quota_short] Say so once; nothing stops yet."""
        QMessageBox.warning(
            self,
            self.i18n.t(K.ses_guard.title),
            self.i18n.t(K.ses_guard.quota_short).format(
                remaining=remaining, pending=pending
            ),
        )

    def on_delivery_backend_saved(self) -> None:
        """[Signal: SettingsTab.delivery_backend_saved] Rebuild the send config.

        ``self.smtp_config`` is a snapshot, and the manual-followup worker is
        handed it directly, so a backend switched here would otherwise only
        take effect after a restart — with campaigns already going out over
        Amazon SES while follow-ups still went over the old relay.
        """
        from shared import ses_identities

        self._refresh_mail_config()

        # The credentials or the region may have changed with the backend, and
        # SES identities are per region — a snapshot taken for the old one
        # would report every profile as broken.
        ses_identities.clear_cache()
        # Without this the Company tab keeps the previous backend's note until
        # a restart; see CompanyTab._paint_delivery_state.
        self.company_tab._paint_delivery_state()
        # ...and refill it for the region now in force, so the domain picker
        # is right by the time the user gets back to the tab.
        self._warm_ses_identities()

        backend = (self.smtp_config or {}).get("backend", "smtp")
        logger.warning(f"Delivery backend now in force for sending: {backend}")

    def on_reply_mailbox_saved(self) -> None:
        """[Signal: SettingsTab.reply_mailbox_saved] Re-resolve the reply mailbox.

        Followups read ``self.smtp_config``, and the Company tab shows the
        app-wide mailbox as the placeholder of its per-firm IMAP fields, so
        without this a freshly entered mailbox would only take effect after a
        restart — while the followup gate keeps refusing in the meantime.
        """
        self._refresh_mail_config()
        self.company_tab._update_imap_placeholders()
        self.company_tab._update_imap_hint()
        self._apply_reply_watch_settings()
        logger.info(
            "App-wide reply mailbox updated: "
            + (f"{self.mailbox.user} ({self.mailbox.source})"
               if self.mailbox else "none")
        )

    def on_smtp_settings_saved(self, smtp_config: dict):
        """Update the in-memory SMTP config when settings tab saves new values."""
        self.smtp_config = smtp_config
        self.followup_tab.smtp_config = smtp_config
        self.mailbox = self._resolve_mailbox()
        self.followup_tab.mailbox = self.mailbox
        app_title = self._get_app_title()
        self.setWindowTitle(app_title)
        self.title_label.setText(f"📧 {app_title}")
        logger.info("SMTP config updated")

    # =========================================================================
    # PROFILE HELPERS
    # =========================================================================

    def _get_active_profile(self) -> str:
        """Return the currently active profile name from config (default: 'default')."""
        return self.config.settings.active_profile or 'default'

    def _get_active_profile_id(self) -> str:
        """Return the stable UUID for the currently active profile."""
        if self.profile_manager is None:
            logger.error("ProfileManager not initialised")
            return ''
        return self.profile_manager.get_profile_id(self._get_active_profile())

    def _switch_profile(self, name: str):
        """Switch the active company profile from the header selector."""
        if not name or name == self._get_active_profile():
            return

        data = self.profile_manager.apply_profile(name)

        self.sending_tab.load_campaign_settings(data.get("campaign", {}))

        self._refresh_mail_config()
        # Keep campaign_settings in sync so terminlink / email_subject always
        # reflect the newly active profile, not the one active at app startup.
        self.followup_tab.campaign_settings = self.config.get_campaign_settings()

        profile_id = self.profile_manager.get_profile_id(name)

        # Cache-guarded DDL: hit → instant no-op; miss → one-time sync DDL
        # (only happens for freshly-created profiles, rare).
        try:
            if self.db.is_connected():
                self._profile_table_cache.ensure_if_missing(self.db, profile_id)
        except Exception as e:
            logger.warning(f"Could not ensure profile tables: {e}")

        # Reset per-tab state before updating profile references
        self.loaded_companies = []
        self.sending_tab.reset_for_profile()
        self.followup_tab.reset_for_profile()
        self.contact_forms_tab.reset_for_profile()

        self.tracking_tab.profile_name = profile_id
        self.tracking_tab.stats_controller.profile_name = profile_id
        self.followup_tab.profile_name = profile_id
        self.followup_tab.profile_display_name = name
        self.contact_forms_tab.profile_name = profile_id
        self.contact_forms_tab.refresh_db_stats()
        self.dashboard_tab.update_profile(profile_id)
        self.refresh_tracking()   # deferred if tab not visible
        self.refresh_dashboard()  # async via _dashboard_runner

        self.company_tab.refresh_for_profile()
        self.company_tab.load_template_sets()

        if self._enrichment_window is not None:
            self._enrichment_window.set_profile_id(profile_id)

        title = self._get_app_title()
        self.setWindowTitle(title)
        self.title_label.setText(f"📧 {title}")
        self._update_profile_header_label()

        # Restore campaign UI state for the newly active profile
        self._restore_campaign_ui_state(profile_id)

        # Update filter widget modes so company count uses the new profile's sent tables
        self._propagate_db_to_filters()

        # Last: the lead mode recomputes the company count, so it runs after
        # the filters already have this profile's engine and sent tables.
        self._apply_lead_mode()

        logger.info(f"✅ Switched to profile: {name}")

    def on_profile_list_changed(self):
        """Refresh profile combo in Company tab and ensure DB tables exist for every profile."""
        profiles = self.profile_manager.list_profiles()
        self.company_tab.refresh_profile_list()
        self._update_profile_header_label()
        self._refresh_wz_tab_profiles()

        # Cache-guarded ensure per profile; hits are instant, only new profiles
        # trigger real DDL. Discovery on connect populates the cache so the
        # common case here is 5 no-ops.
        if self.db.is_connected():
            for name in profiles:
                try:
                    pid = self.profile_manager.get_profile_id(name)
                    self._profile_table_cache.ensure_if_missing(self.db, pid)
                except Exception as e:
                    logger.warning(f"Could not ensure tables for '{name}': {e}")

    def on_profile_renamed(self, old_name: str, new_name: str) -> None:
        """Update Company tab after profile rename (no DB changes needed — tables use UUID)."""
        self.company_tab.refresh_profile_list()
        self._update_profile_header_label()
        self._refresh_wz_tab_profiles()
        logger.info(f"Profile renamed: {old_name!r} → {new_name!r}")

    def on_test_mode_changed(self, enabled: bool, test_email: str):
        """[Signal: test_mode_changed from SettingsTab] Log it and lock contact forms.

        Args:
            enabled: True when Test Mode was just switched on.
            test_email: Address every test email is diverted to.
        """
        mode = "ENABLED" if enabled else "DISABLED"
        logger.info(f"Test Mode: {mode}")
        # A contact form goes to the company's real website — there is no test
        # address to divert it to, so it cannot run in a test campaign.
        self.sending_tab.set_test_mode(enabled)

    def _apply_lead_mode(self) -> None:
        """Push the active profile's lead mode to every tab that follows it.

        Read from the global config rather than from profile.json:
        ``ProfileManager.apply_profile`` mirrors the active profile's campaign
        section there, and that is the same source the Email Campaign tab
        already uses for its per-run defaults.
        """
        mode = normalize_lead_mode(self.config.settings.campaign.lead_mode)
        logger.info(f"Lead mode: {mode}")
        self.sending_tab.set_lead_mode(mode)
        self.contact_forms_tab.set_lead_mode(mode)

    def on_database_reconnect(self, db_config: dict):
        """Disconnect the current DB, connect with *db_config*, and propagate it to all tabs.

        The new database is migrated first, exactly as on start
        (``database.migrate.connect_migrated``), so pointing the app at an
        empty or older database gives it the current schema.

        Args:
            db_config: PostgreSQL settings from the Settings tab (host, port,
                database, user, password).
        """
        try:
            if hasattr(self.db, 'disconnect'):
                self.db.disconnect()

            from database.connection import DatabaseBusyError
            from database.migrate import (
                DatabaseUnavailableError,
                MigrationInProgressError,
                connect_migrated,
            )

            pg_config = {
                "host": db_config.get("host", "localhost"),
                "port": db_config.get("port", 5432),
                "database": db_config.get("database", "lead_campaign"),
                "user": db_config.get("user", "postgres"),
                "password": db_config.get("password", ""),
                "options": "-c search_path=public"
            }

            try:
                new_db = connect_migrated(pg_config, get_resource_path("migrations"))
            except DatabaseUnavailableError as exc:
                logger.error(f"Database reconnect failed: {exc}")
                QMessageBox.critical(self, self.i18n.t(K.common.error), self.i18n.t(K.settings.postgres_failed))
                return
            except DatabaseBusyError as exc:
                logger.error(f"Database schema upgrade blocked: {exc}", exc_info=True)
                busy = (K.startup.db_migrating if isinstance(exc, MigrationInProgressError)
                        else K.startup.db_busy)
                QMessageBox.critical(self, self.i18n.t(K.startup.db_busy_title), self.i18n.t(busy))
                return

            self.db = new_db
            self.orchestrator.set_db(new_db)
            self.campaign_controller.db = new_db
            self.scheduled_ctrl.set_db(new_db)
            self.followup_ctrl.set_db(new_db)
            self.test_release_ctrl.set_db(new_db)
            if self._enrichment_window is not None:
                # The DB Tools window would keep the connection closed above.
                self._enrichment_window.set_db(new_db)

            for tab in [self.dashboard_tab, self.followup_tab,
                        self.tracking_tab, self.contact_forms_tab, self.sending_tab]:
                if hasattr(tab, 'db'):
                    tab.db = new_db
                for attr in ('stats_controller', 'campaign_controller', 'tracking_controller',
                             'followup_controller'):
                    ctrl = getattr(tab, attr, None)
                    if ctrl is not None:
                        ctrl.db = new_db

            # New DB connection → all cached data is stale. Wipe every cache
            # layer before the FilterEngineLoader kicks in for the new DB.
            try:
                self._app_cache.clear_all()
            except Exception as _ce:
                logger.warning(f"AppDataCache clear on reconnect failed: {_ce}")

            profiles = self.profile_manager.list_profiles()
            all_profile_ids = [self.profile_manager.get_profile_id(p) for p in profiles]
            try:
                self._profile_table_cache.clear()
                self._profile_table_cache.discover(new_db, all_profile_ids)
            except Exception as _de:
                logger.warning(f"ProfileTableCache re-discovery failed after reconnect: {_de}")
            for pid in all_profile_ids:
                try:
                    self._profile_table_cache.ensure_if_missing(new_db, pid)
                except Exception as _pe:
                    logger.warning(f"Could not ensure tables for profile '{pid}' after reconnect: {_pe}")

            # ── Full UI refresh (mirrors _switch_profile) ────────────────────
            profile_id = self._get_active_profile_id()

            # Reset per-tab cached state so stale data from the old DB
            # is not shown while the new DB loads its companies.
            self.loaded_companies = []
            try:
                self.sending_tab.reset_for_profile()
            except Exception:
                pass
            try:
                self.contact_forms_tab.reset_for_profile()
            except Exception:
                pass

            # The sent history of the new database comes with the full engine
            # load below (_propagate_db_to_filters).

            # Refresh stats widgets that _propagate_db_to_filters doesn't cover.
            try:
                self.contact_forms_tab.refresh_db_stats()
            except Exception:
                pass
            try:
                self.dashboard_tab.update_profile(profile_id)
            except Exception:
                pass
            try:
                self.company_tab.refresh_for_profile()
            except Exception:
                pass

            self._wz_result = None
            self._filter_engine.set_wz_store(None)
            self._propagate_db_to_filters()
            logger.info(f"✅ Database reconnected: {pg_config['host']}:{pg_config['port']}/{pg_config['database']}")
            self.refresh_dashboard()
            self.refresh_tracking()

        except Exception as e:
            logger.error(f"Database reconnect failed: {e}", exc_info=True)
            QMessageBox.critical(self, self.i18n.t(K.common.error), self.i18n.t(K.settings.db_connect_failed).format(error=e))

    def _propagate_db_to_filters(self) -> None:
        """Kick off a background FilterEngine load; wire filter widgets immediately."""
        profile_id = self._get_active_profile_id()
        display_name = self._get_active_profile()

        # Update per-profile filter key BEFORE set_mode so the filter widget
        # loads the correct saved state for this profile, then the profile's
        # WZ industries are locked on top (_apply_wz_assignment below).
        try:
            self.sending_tab.set_profile_id(profile_id)
        except Exception as exc:
            logger.warning(f"Could not set profile_id on sending_tab: {exc}")

        # Wire up filter widgets with DB and mode right away — they can show
        # autocomplete and accept user input before the engine finishes loading.
        try:
            self.sending_tab._filter_widget.set_db(self.db)
            self.sending_tab._filter_widget.set_mode('email', profile_id, display_name)
            self.sending_tab._filter_widget.set_engine(self._filter_engine)
        except Exception as exc:
            logger.warning(f"Could not set DB on sending filter: {exc}")
        try:
            self.contact_forms_tab._filter_widget.set_db(self.db)
            self.contact_forms_tab._filter_widget.set_mode('forms', profile_id, display_name)
            self.contact_forms_tab._filter_widget.set_engine(self._filter_engine)
        except Exception as exc:
            logger.warning(f"Could not set DB on forms filter: {exc}")

        # Profile Manager counters read through this handle.
        try:
            self.company_tab.set_db(self.db)
        except Exception as exc:
            logger.warning(f"Could not set DB on company_tab: {exc}")

        # The profile's WZ target industries, read-only in both filters.
        self._apply_wz_assignment()
        self.wz_tab.set_available(self._wz_available())

        # Load company data off the main thread to avoid UI freeze.
        if self._engine_loader is not None:
            self._engine_loader.update_params(self.db, profile_id)
        else:
            self._engine_loader = FilterEngineLoader(
                self._filter_engine, self.db, profile_id, parent=self
            )
            self._engine_loader.finished.connect(self._on_engine_loaded)
            self._engine_loader.load_error.connect(self._on_engine_load_failed)
        self._show_busy(self.i18n.t(K.status.loading_companies))
        self._engine_load_requests = self._sent_history.requests
        self._engine_loader.start()
        # The WZ codes do not depend on the profile: read them once, then on
        # the refresh paths (enrichment, manual refresh, reconnect, policy).
        if self._wz_result is None and not self._wz_loader.is_loading():
            self._start_wz_codes_load()

    def _on_engine_loaded(self) -> None:
        """Called (on main thread) after background FilterEngine load completes."""
        self._hide_busy()
        profile_id = self._get_active_profile_id()
        display_name = self._get_active_profile()
        try:
            self.sending_tab._filter_widget.set_mode('email', profile_id, display_name)
            self.sending_tab._filter_widget.set_engine(self._filter_engine)
            self.contact_forms_tab._filter_widget.set_mode('forms', profile_id, display_name)
            self.contact_forms_tab._filter_widget.set_engine(self._filter_engine)
        except Exception as exc:
            logger.warning(f"Could not update filter widgets after engine load: {exc}")
        # load() aligns the WZ codes it knew when it started; codes that
        # arrived during the load (newer, or the first) are aligned now.
        if self._filter_engine.realign_wz_if_stale():
            self._refresh_filter_counts()
        self.wz_tab.set_not_analysed(self._filter_engine.wz_not_analysed())
        if self._sent_history.requests != self._engine_load_requests:
            # A send finished during the load, which may have read the
            # history before it: read it again; a Load keeps waiting.
            self._request_sent_history()
        else:
            self._sent_history.release()

    def _on_engine_load_failed(self, _message: str) -> None:
        """[Signal: FilterEngineLoader.load_error] End the busy state and any wait.

        The engine is then not loaded, and a waiting Load reports that as
        before (nothing loaded).
        """
        self._hide_busy()
        self._sent_history.release()

    def _running_jobs(self) -> list[str]:
        """Name the background jobs that run now; the database may not be switched then.

        A job works on the database it started with: a switch underneath it
        would split its writes, or its results would land in the new one.
        Not listed: the app's own refresh reads (filter engine, stats, sent
        history, WZ state), which the reconnect restarts or supersedes.

        Returns:
            One name per kind of running job (for the log); empty when idle.
        """
        reply_watch = self._reply_watch_worker
        window = self._enrichment_window
        checks = {
            "campaign": (self.campaign_registry.has_active_sessions()
                         or self.campaign_launcher.is_preparing()),
            "scheduled followup": bool(self._followup_workers),
            "reply watch": reply_watch is not None and reply_watch.isRunning(),
            "followup tab": self.followup_tab.is_busy(),
            "export": self.scheduled_campaigns_tab.is_exporting(),
            "WZ codes read": self._wz_loader.is_loading(),
            "WZ analysis": self._wz_status.is_service_alive(),
            "DB tools": window is not None and window.is_busy(),
        }
        return [name for name, running in checks.items() if running]

    def _request_sent_history(self) -> None:
        """Re-read the sent history off the GUI thread; the busy bar shows until it lands."""
        self._show_busy()
        self._sent_history.request()

    def _on_sent_history_applied(self) -> None:
        """[Signal: SentHistoryRefresher.applied] Refresh the filter counts."""
        self.sending_tab._filter_widget.set_engine(self._filter_engine)
        self.contact_forms_tab._filter_widget.set_engine(self._filter_engine)

    def _on_sent_history_idle(self) -> None:
        """[Signal: SentHistoryRefresher.idle] Hide the busy bar, unless a full load shows it."""
        if self._engine_loader is None or not self._engine_loader.is_loading():
            self._hide_busy()

    def _on_sent_history_failed(self, message: str) -> None:
        """[Signal: SentHistoryRefresher.failed] Reload the whole engine instead.

        The engine would otherwise keep the history from before the send.
        The full load shows the busy bar; a waiting Load runs when it ends.

        Args:
            message: Why the read failed.
        """
        logger.warning(f"Sent history read failed ({message}); reloading the filter engine")
        try:
            self._propagate_db_to_filters()
        except Exception:
            logger.exception("Filter engine reload after a failed sent-history read failed")
            # A load it started before the error ends the wait when it lands;
            # released now, a held Load would run on the snapshot from before
            # the send. Without a load, end it here, or the held Loads and the
            # busy bar would stay for good.
            if self._engine_loader is None or not self._engine_loader.is_loading():
                self._sent_history.release()

    def _invalidate_filter_cache(self) -> None:
        """Clear the filter engine's result cache so the next load picks up changed reserved IDs.

        Cheaper than a full reload — company data hasn't changed, only which IDs are reserved.
        The cache is rebuilt automatically on the next recompute_all() call.
        """
        self._filter_engine.invalidate()
        # The reservations just changed — let the count say so now rather
        # than at the next filter edit.
        self.sending_tab._filter_widget.set_engine(self._filter_engine)

    def _held_company_ids(self) -> tuple[frozenset[int], frozenset[int]]:
        """Return the company IDs an email load leaves out beyond the filters.

        A scheduled campaign reserves its companies in the database and a
        running campaign holds its queue in the registry. The Load button and
        the filter count both read this, so the label shows what Load returns.

        Errors propagate: a load that cannot see reservations must fail rather
        than hand out companies another campaign is about to email.

        Returns:
            ``(reserved, locked)`` — reserved IDs go into the filter engine,
            locked IDs are removed from its result afterwards. Kept apart
            because the dedup rules pick a replacement for a company other
            rules exclude; a running campaign's company must not do that.
        """
        reserved = frozenset(int(i) for i in self.scheduled_ctrl.get_reserved_company_ids())
        locked = frozenset(int(i) for i in self.campaign_registry.get_locked_company_ids())
        return reserved, locked

    def _show_busy(self, message: str = "") -> None:
        """Show the status-bar busy indicator with an optional message."""
        if message:
            self._busy_label.setText(message)
            self._busy_label.show()
        self._busy_bar.show()

    def _hide_busy(self) -> None:
        """Hide the status-bar busy indicator and clear its message."""
        self._busy_bar.hide()
        self._busy_label.hide()
        self._busy_label.setText("")

    # =========================================================================
    # CAMPAIGN UI STATE
    # =========================================================================

    def _update_campaign_ui_for_profile(self, profile_id: str) -> None:
        """Lock/unlock tabs based on what campaign (if any) is running for *profile_id*.

        Profile selector is NEVER locked — profile switching is always available.
        """
        session = self.campaign_registry.get_session(profile_id)
        is_email = session is not None and session.campaign_type == 'email'
        is_forms = session is not None and session.campaign_type == 'forms_send'
        is_any = session is not None
        self.sending_tab.set_locked(is_forms)
        self.contact_forms_tab.set_locked(is_email)
        self.settings_tab.set_locked(is_any)
        self.company_tab.set_locked(is_any)

    def _restore_campaign_ui_state(self, profile_id: str) -> None:
        """Sync tab controls to match the running session for *profile_id* (or reset if none)."""
        self._update_campaign_ui_for_profile(profile_id)
        session = self.campaign_registry.get_session(profile_id)
        is_email_running = session is not None and session.campaign_type == 'email'
        self.sending_tab.set_campaign_active(is_email_running)
        if session and session.campaign_type == 'forms_send':
            self.contact_forms_tab.update_progress(session.current, session.total)

    # =========================================================================
    # PROFILE VALIDATION
    # =========================================================================

    def _validate_profile_for_campaign(self, campaign_type: str) -> bool:
        """Check that required profile fields are filled before starting a campaign.

        Shows a QMessageBox with instructions to open the Company tab if fields
        are missing.  Returns True if all required fields are present.

        Args:
            campaign_type: ``'email'`` or ``'forms'``.

        Returns:
            True if validation passes, False if the campaign should be blocked.
        """
        i18n = self.i18n
        missing: list[str] = []

        if campaign_type == 'email':
            smtp = self.smtp_config
            if not smtp.get('smtp_host'):
                missing.append(i18n.t(K.settings.smtp_host))
            if not smtp.get('smtp_user'):
                missing.append(i18n.t(K.settings.smtp_user))
            if not smtp.get('smtp_password'):
                missing.append(i18n.t(K.settings.smtp_password))
            if not smtp.get('from_email'):
                missing.append(i18n.t(K.settings.from_email))

        elif campaign_type == 'forms':
            sender = self.config.settings.contact_forms.sender
            if not sender.name:
                missing.append(i18n.t(K.company.sender_name))
            if not sender.email:
                missing.append(i18n.t(K.company.sender_email))

        if missing:
            QMessageBox.warning(
                self,
                i18n.t(K.common.warning),
                i18n.t(K.campaign.profile_incomplete).format(fields='\n• '.join(missing)),
            )
            return False
        return True

    # =========================================================================
    # EMAIL CAMPAIGN
    # =========================================================================

    def preview_email_campaign(self) -> None:
        """[Button: Preview] Show email 1 + PDF + attachments for one company."""
        if not self.loaded_companies:
            QMessageBox.warning(
                self, self.i18n.t(K.common.warning),
                self.i18n.t(K.campaign.no_companies_warning),
            )
            return
        from ui.widgets.campaign_preview_dialog import CampaignPreviewDialog
        profile_name = self._get_active_profile()
        try:
            run_config = build_campaign_run_config(
                profile_name=profile_name,
                profile_manager=self.profile_manager,
                config_manager=self.config,
                campaign_settings=self.sending_tab.get_settings(),
                campaign_dates=self.sending_tab.campaign_dates,
                send_forms=self.sending_tab.send_forms,
            )
            dialog = CampaignPreviewDialog.from_campaign(
                self, self.orchestrator, run_config, self.loaded_companies[0], self.config
            )
        except Exception as exc:
            logger.error(f"Campaign preview failed: {exc}", exc_info=True)
            QMessageBox.warning(
                self, self.i18n.t(K.common.warning),
                self.i18n.t(K.preview.failed).format(err=exc),
            )
            return
        if dialog is not None:
            dialog.exec()

    def _on_launcher_email_started(self, profile_id: str, sc_id: object) -> None:
        """[Signal: CampaignLauncher.email_started] Finish the launch UI flow.

        Runs synchronously right after worker.start() on the GUI thread, so
        scheduled bookkeeping (mark_started/register_running) lands before
        any worker signal can be processed by the event loop.
        """
        self._hide_busy()
        if sc_id is not None:
            self.scheduled_ctrl.mark_started(int(sc_id))
            self._scheduler_service.register_running(int(sc_id))
            self.scheduled_campaigns_tab.refresh()
            logger.info(f"Scheduled campaign #{sc_id} auto-started (profile {profile_id})")
        if profile_id == self._get_active_profile_id():
            session = self.campaign_registry.get_session(profile_id)
            send_forms = bool(getattr(session.worker, 'send_forms', False)) if session else False
            self.sending_tab.set_campaign_active(True)
            self.sending_tab.show_form_progress(send_forms)
        self._update_campaign_ui_for_profile(profile_id)

    def _on_launcher_email_failed(self, profile_id: str, sc_id: object, error: str) -> None:
        """[Signal: CampaignLauncher.email_failed] Report prep/start failure."""
        self._hide_busy()
        logger.error(f"Campaign launch failed (profile {profile_id}): {error}")
        if sc_id is not None:
            self._scheduled_start_failed(int(sc_id), error)
        else:
            QMessageBox.critical(
                self,
                self.i18n.t(K.common.error),
                self.i18n.t(K.campaign.content_generation_failed).format(error=error),
            )

    def _scheduled_start_failed(self, campaign_id: int, reason: str) -> None:
        """File a campaign that could not start as missed and tell the user why."""
        try:
            self.scheduled_ctrl.mark_missed(campaign_id)
        except Exception as exc:
            logger.warning(f"Could not mark campaign #{campaign_id} missed: {exc}")
            if campaign_id in self._unfiled_campaigns:
                return
            self._unfiled_campaigns.add(campaign_id)
        self.scheduled_campaigns_tab.refresh()
        self._warn_nonmodal(
            self.i18n.t(K.campaign.not_started_title),
            self.i18n.t(K.campaign.not_started_text, id=campaign_id, reason=reason),
        )

    def _file_already_mailed(self, campaign_id: int) -> bool:
        """File the firms an earlier run mailed, so the campaign skips them.

        Args:
            campaign_id: The campaign about to start.

        Returns:
            False when that could not be checked: the campaign is filed missed
            instead of mailing those firms a second time.
        """
        try:
            self.scheduled_ctrl.file_already_mailed(campaign_id)
        except Exception as exc:
            logger.error(f"Auto-start campaign #{campaign_id}: earlier mails unreadable: {exc}")
            self._scheduled_start_failed(campaign_id, str(exc))
            return False
        return True

    def _on_queued_campaign_ready(self, campaign_id: int) -> None:
        """[Signal: CampaignLauncher.scheduled_ready] Retry a queued campaign.

        Re-validates status and time window — while queued, the campaign may
        have been cancelled or its window may have closed (the scheduler
        poll marks those missed).
        """
        campaign = self.scheduled_ctrl.get_by_id(campaign_id)
        if not campaign or campaign.get("status") != "pending":
            return
        if not self.scheduled_ctrl.is_due_now(campaign):
            logger.info(
                f"Queued campaign #{campaign_id} window closed while waiting — skipped"
            )
            return
        logger.info(f"Starting queued scheduled campaign #{campaign_id}")
        self._on_campaign_due(campaign_id)

    # --- per-profile email signal handlers (UI only — registry managed by orchestrator) ---

    def _on_email_sent_for(self, profile_id: str, company: dict) -> None:
        self.ses_guard.note_sent()
        if profile_id == self._get_active_profile_id():
            logger.info(f"Email sent: {company.get('firma', 'Unknown')}")
        # Dual-write: update scheduled campaign company status if applicable
        session = self.campaign_registry.get_session(profile_id)
        if session and session.scheduled_campaign_id is not None:
            cid = company.get("company_id") or company.get("id")
            if cid:
                try:
                    self.scheduled_ctrl.on_company_sent(session.scheduled_campaign_id, int(cid))
                except Exception as _e:
                    logger.warning(f"Scheduled dual-write (sent) failed: {_e}")

    def _on_email_failed_for(self, profile_id: str, company: dict, error: str) -> None:
        if profile_id == self._get_active_profile_id():
            logger.error(f"Email failed: {company.get('firma', 'Unknown')} - {error}")
        # Dual-write: update scheduled campaign company status if applicable
        session = self.campaign_registry.get_session(profile_id)
        if session and session.scheduled_campaign_id is not None:
            cid = company.get("company_id") or company.get("id")
            if cid:
                try:
                    self.scheduled_ctrl.on_company_failed(
                        session.scheduled_campaign_id, int(cid), error
                    )
                except Exception as _e:
                    logger.warning(f"Scheduled dual-write (failed) failed: {_e}")

    def _on_email_form_stats_for(self, profile_id: str, sent: int, skipped: int, failed: int) -> None:
        if profile_id == self._get_active_profile_id():
            self.sending_tab.update_form_stats(sent, skipped, failed)

    def _invalidate_sent_cache(self, profile_id: str) -> None:
        """Drop cached sent-history for *profile_id* + cross-profile UNION.

        Called by every send-worker completion path so the next FilterEngine
        load (or sent-history read) sees the newly-inserted rows.

        Reason for hooking here rather than inside DB managers: workers commit
        from their own DB connections, and we can only reliably observe
        "sent finished" via the worker's Qt signal.
        """
        try:
            self._app_cache.invalidate_sent(profile_id)
        except Exception as exc:
            logger.warning(f"AppDataCache invalidate_sent({profile_id}) failed: {exc}")

    def _on_email_finished_for(self, profile_id: str, stats: dict) -> None:
        stopped_because = stats.get("stopped_because")
        # Cache: fire invalidation FIRST so the sent-history read below misses
        # the cache and fetches the freshly-committed rows from DB.
        self._invalidate_sent_cache(profile_id)
        # Mark scheduled campaign completed and unregister from scheduler
        session = self.campaign_registry.get_session(profile_id)
        if session and session.scheduled_campaign_id is not None:
            sc_id = session.scheduled_campaign_id
            try:
                # Only mark completed if the scheduler hasn't already marked it
                # timed_out (race: worker finishes just after time_end fired).
                current = self.scheduled_ctrl.get_by_id(sc_id)
                current_status = current.get("status") if current else None
                finished_clean = current_status not in (
                    "timed_out", "missed", "cancelled"
                )
                if finished_clean and stopped_because:
                    self.scheduled_ctrl.mark_timed_out(sc_id)
                elif finished_clean:
                    self.scheduled_ctrl.mark_completed(sc_id)
                # Auto-schedule followup (14 days) for companies that were sent.
                # Pass sent_count from worker stats — it's authoritative even if
                # the dual-write to scheduled_campaign_companies failed (deadlock).
                # A run cut short by its own time window counts too: those emails
                # went out for real, and Reschedule only carries the companies
                # that never got one, so nothing else would ever follow them up.
                # The campaign keeps its timed_out status either way.
                if finished_clean or current_status == "timed_out":
                    self._auto_schedule_followup(
                        sc_id, session, sent_count=stats.get("sent", 0)
                    )
            except Exception as _e:
                logger.warning(f"Could not mark scheduled campaign #{sc_id} completed: {_e}")
            self._scheduler_service.unregister_running(sc_id)
            self.scheduled_campaigns_tab.refresh()
            if stopped_because:
                self._warn_nonmodal(
                    self.i18n.t(K.campaign.stopped_title),
                    self.i18n.t(K.campaign.stopped_text, id=sc_id, sent=stats.get("sent", 0),
                                reason=stopped_because),
                )
            if stats.get("left"):  # reserved: no new campaign loads them
                self._warn_nonmodal(
                    self.i18n.t(K.campaign.left_sendable_title),
                    self.i18n.t(K.campaign.left_sendable_text, id=sc_id, left=stats["left"]),
                )
            if stats.get("ai_left"):  # no AI text today: reserved for another day
                self._warn_nonmodal(
                    self.i18n.t(K.campaign.left_sendable_title),
                    self.i18n.t(K.campaign.ai_left_text, id=sc_id, left=stats["ai_left"]),
                )

        # Remove session BEFORE updating UI: orchestrator emits email_finished
        # before calling remove_session (to preserve scheduled_campaign_id above),
        # so we must remove it here ourselves — remove_session is idempotent.
        self.campaign_registry.remove_session(profile_id)
        self._update_campaign_ui_for_profile(profile_id)
        if profile_id == self._get_active_profile_id():
            self.sending_tab.show_form_progress(False)
            self.sending_tab.set_campaign_active(False)
            # Companies just sent must not be reusable without a fresh Load.
            self.loaded_companies = []
            self.sending_tab.set_loaded(0)
            logger.info(
                f"Campaign complete: "
                f"Sent={stats.get('sent', 0)}, "
                f"Failed={stats.get('failed', 0)}, "
                f"AI generated={stats.get('ai_generated', 0)}, "
                f"AI failed={stats.get('ai_failed', 0)}, "
                f"Duration={stats.get('duration', 0):.1f}min"
            )
            self.refresh_dashboard()
            self.refresh_tracking()
            # Re-read the sent history off the GUI thread; the counts follow
            # in _on_sent_history_applied, and a Load waits for it.
            self._request_sent_history()

    # =========================================================================
    # FORMS CAMPAIGN
    # =========================================================================

    def _forms_run_config(self, profile_name: str) -> CampaignRunConfig | None:
        """Settings of a contact-form run, or None after telling why there is none."""
        try:
            return build_campaign_run_config(
                profile_name=profile_name,
                profile_manager=self.profile_manager,
                config_manager=self.config,
                campaign_settings={},
                campaign_dates=self._profile_campaign_dates(profile_name),
                send_forms=False,
            )
        except ProfileUnreadable as exc:
            logger.error(f"Contact forms not started: {exc}")
            QMessageBox.critical(self, self.i18n.t(K.common.error), str(exc))
            return None

    def _on_forms_send(self, companies: list, fast_mode: bool) -> None:
        """[Signal: send_requested] Validate, filter locked IDs, then delegate to orchestrator."""
        if not self._validate_profile_for_campaign('forms'):
            self.contact_forms_tab.on_worker_finished()
            return

        # The tab's controls are greyed in e-mail-only mode, but a grey button
        # is a reminder, not a fence: a stale signal or a keyboard shortcut
        # must not start a form run for a firm that works without websites.
        if is_email_only(self.config.settings.campaign.lead_mode):
            QMessageBox.warning(
                self, self.i18n.t(K.common.warning),
                self.i18n.t(K.forms.locked_email_only),
            )
            self.contact_forms_tab.on_worker_finished()
            return

        profile_name = self._get_active_profile()
        profile_id = self._get_active_profile_id()

        if self.campaign_launcher.is_profile_busy(profile_id):
            QMessageBox.warning(
                self, self.i18n.t(K.common.warning),
                "A campaign is already running for this profile."
            )
            return
        if not companies:
            QMessageBox.warning(self, self.i18n.t(K.common.warning), self.i18n.t(K.campaign.no_companies_warning))
            self.contact_forms_tab.on_worker_finished()
            return

        # Exclude IDs locked by active campaigns in other profiles.
        locked = self.campaign_registry.get_locked_company_ids()
        if locked:
            before = len(companies)
            companies = [
                c for c in companies
                if int(c.get('company_id') or c.get('id') or 0) not in locked
            ]
            if len(companies) < before:
                logger.info(
                    f"Campaign lock: excluded {before - len(companies)} locked companies"
                )

        run_config = self._forms_run_config(profile_name)
        if run_config is None:
            self.contact_forms_tab.on_worker_finished()
            return
        if not self.orchestrator.launch_forms(
            run_config=run_config,
            companies=companies,
            fast_mode=fast_mode,
        ):
            QMessageBox.warning(
                self, self.i18n.t(K.common.warning),
                self.i18n.t(K.forms.locked_test_mode),
            )
            self.contact_forms_tab.on_worker_finished()
            return

        self._update_campaign_ui_for_profile(profile_id)
        self.tabs.setCurrentWidget(self.campaign_manager_tab)

    def _on_forms_stop(self) -> None:
        """[Signal: stop_requested] Stop the forms send worker (registry)."""
        # Forms send in registry
        profile_id = self._get_active_profile_id()
        session = self.campaign_registry.get_session(profile_id)
        if session and session.campaign_type == 'forms_send':
            session.worker.stop()
        else:
            # Nothing running — reset tab controls immediately
            self.contact_forms_tab.on_worker_finished()
            self._update_campaign_ui_for_profile(profile_id)

    # --- per-profile forms send signal handlers (UI only — registry managed by orchestrator) ---

    def _on_forms_send_stats_for(self, profile_id: str, stats: dict) -> None:
        if profile_id == self._get_active_profile_id():
            self.contact_forms_tab.update_stats(stats)

    def _on_forms_send_progress_for(self, profile_id: str, cur: int, tot: int) -> None:
        if profile_id == self._get_active_profile_id():
            self.contact_forms_tab.update_progress(cur, tot)

    def _on_forms_send_status_for(self, profile_id: str, msg: str) -> None:
        if profile_id == self._get_active_profile_id():
            self.contact_forms_tab.set_status(msg)
            self.contact_forms_tab.log(msg)

    def _on_forms_send_sent_for(self, profile_id: str, company: dict) -> None:
        if profile_id == self._get_active_profile_id():
            self.contact_forms_tab.log(f"✅ {company.get('name', '?')}")

    def _on_forms_send_failed_for(self, profile_id: str, company: dict, error: str) -> None:
        if profile_id == self._get_active_profile_id():
            self.contact_forms_tab.log(f"❌ {company.get('name', '?')}: {shown_error(error)}")

    def _on_forms_send_skipped_for(self, profile_id: str, company: dict, reason: str) -> None:
        if profile_id == self._get_active_profile_id():
            self.contact_forms_tab.log(f"⏭ {company.get('name', '?')} ({reason})")

    def _on_forms_send_finished_for(self, profile_id: str) -> None:
        # Cache: fire invalidation FIRST so the sent-history read below misses it.
        self._invalidate_sent_cache(profile_id)
        self._update_campaign_ui_for_profile(profile_id)
        if profile_id == self._get_active_profile_id():
            self.contact_forms_tab.on_worker_finished()
            # Re-read the sent history off the GUI thread (counts follow).
            self._request_sent_history()
            self.refresh_dashboard()

    # =========================================================================
    # CAMPAIGN MANAGER TAB HANDLERS
    # =========================================================================

    def _on_campaign_manager_pause(self, profile_id: str) -> None:
        """[Signal: pause_requested from CampaignManagerTab] Pause or resume any campaign."""
        session = self.campaign_registry.get_session(profile_id)
        if not session:
            return
        if session.is_paused:
            session.worker.resume()
            self.campaign_registry.update_session(profile_id, is_paused=False)
        else:
            session.worker.pause()
            self.campaign_registry.update_session(profile_id, is_paused=True)

    def _on_campaign_manager_stop(self, profile_id: str) -> None:
        """[Signal: stop_requested from CampaignManagerTab] Stop any campaign by profile ID."""
        session = self.campaign_registry.get_session(profile_id)
        if session:
            session.worker.stop()
            # finished signal will drive remove_session + UI cleanup

    # =========================================================================
    # FOLLOWUP CAMPAIGN REGISTRY INTEGRATION
    # =========================================================================

    def _on_followup_worker_started(
        self, worker: object, total: int, profile_id: str
    ) -> None:
        """[Signal: worker_started from FollowupTab] Register followup in CampaignRegistry.

        Args:
            worker:     The FollowupSendWorker that just started.
            total:      Total number of companies in this followup run.
            profile_id: UUID of the profile that owns this campaign.
        """
        profile_name = self._get_active_profile()
        # Wire worker signals with profile_id capture for registry updates
        worker.delay_started.connect(
            lambda secs, pid=profile_id: self._on_worker_delay_started(pid, secs)
        )
        worker.progress.connect(
            lambda cur, tot, pid=profile_id: self.campaign_registry.update_session(
                pid, current=cur, total=tot
            )
        )
        followup_ids = frozenset(
            int(c.get('company_id') or c.get('id') or 0)
            for c in self.followup_tab.companies_data
            if c.get('company_id') or c.get('id')
        )
        session = CampaignSession(
            profile_id=profile_id,
            profile_name=profile_name,
            campaign_type='followup',
            worker=worker,
            total=total,
            company_ids=followup_ids,
        )
        self.campaign_registry.add_session(session)
        self._update_campaign_ui_for_profile(profile_id)

    def _on_followup_worker_stopped(self, profile_id: str) -> None:
        """[Signal: worker_stopped from FollowupTab] Remove followup from CampaignRegistry.

        Args:
            profile_id: UUID of the profile whose followup campaign has ended.
        """
        # Cache: followup writes to emails_sent_<pid>, so this profile's
        # sent-history + the cross-profile UNION are now stale.
        self._invalidate_sent_cache(profile_id)
        self.campaign_registry.remove_session(profile_id)
        self._update_campaign_ui_for_profile(profile_id)

    # =========================================================================
    # SCHEDULED CAMPAIGNS
    # =========================================================================

    # -------------------------------------------------------------------------
    # Snapshot helpers
    # -------------------------------------------------------------------------

    def _capture_text_templates(self, profile_name: str) -> dict:
        """Read all text templates from the profile dir and return as a dict.

        Returns an empty dict on any failure (worker falls back to live disk reads).
        """
        from workers.template_loader import TemplateLoader
        snapshot: dict = {}
        try:
            loader = TemplateLoader()
            snapshot.update(loader.get_all_templates(profile_name))
        except Exception as exc:
            logger.warning(f"Snapshot: could not load text templates for '{profile_name}': {exc}")
        # Freeze address.txt verbatim. get_all_templates() above already read it;
        # this re-read is the fallback for when that call failed. pdf_generator
        # receives the frozen text as address_override and renders the recipient
        # block from it, so a later edit in the Address Block editor cannot reach
        # an already-scheduled campaign — same as every other template.
        try:
            address_path = get_app_data_dir() / "profiles" / profile_name / "address.txt"
            if address_path.exists():
                snapshot["address"] = address_path.read_text(encoding="utf-8")
        except Exception as exc:
            logger.warning(f"Snapshot: could not load address.txt for '{profile_name}': {exc}")
        # HTML signature
        try:
            sig_path = get_app_data_dir() / "profiles" / profile_name / "signature.html"
            if sig_path.exists():
                snapshot["signature_html"] = sig_path.read_text(encoding="utf-8")
        except Exception as exc:
            logger.warning(f"Snapshot: could not load signature.html for '{profile_name}': {exc}")
        return snapshot

    def _copy_binary_assets_to_snapshot(
        self,
        profile_name: str,
        snapshot_dir,
    ) -> None:
        """Copy PDF blanks and signature images from profile dir to snapshot_dir.

        Args:
            profile_name: Human-readable profile directory name.
            snapshot_dir: pathlib.Path of the campaign snapshot directory.
        """
        import shutil
        profile_dir = get_app_data_dir() / "profiles" / profile_name
        snapshot_dir.mkdir(parents=True, exist_ok=True)
        # PDF blanks
        for fname in ("pdf_blank_1.pdf", "pdf_blank_2.pdf"):
            src = profile_dir / fname
            if src.exists():
                shutil.copy2(str(src), str(snapshot_dir / fname))
        # Signature images
        for src in profile_dir.glob("sig_image_*"):
            shutil.copy2(str(src), str(snapshot_dir / src.name))
        logger.info(f"Binary assets copied to snapshot: {snapshot_dir}")

    def _get_snapshot_dir(self, profile_name: str, campaign_id: int):
        """Return the pathlib.Path for a campaign's binary snapshot directory."""
        return (
            get_app_data_dir()
            / "profiles"
            / profile_name
            / "campaign_snapshots"
            / str(campaign_id)
        )

    def _on_launch_requested(self, instant: bool) -> None:
        """[Signal: launch_requested from SendingTab] Create the campaign.

        Both modes take the same path rather than a second launch route: the run
        gets a name, appears in the Scheduled tab, reserves its companies and
        hangs its followups off a real campaign record. The only difference is
        whether its time window is already open.

        Args:
            instant: True when the campaign starts now, False when it is planned.
        """
        self._create_scheduled_campaign(instant=instant)

    def _create_scheduled_campaign(self, instant: bool) -> None:
        """Ask for a name and freeze the loaded companies into a campaign.

        Args:
            instant: True to open the time window now, False to use the date and
                window chosen in the Email Campaign tab.
        """
        company_ids = self._loaded_company_ids()
        if company_ids is None:
            return
        if not self._confirm_email_only_run():
            return
        if instant and not self._confirm_short_window():
            return
        if not instant and not self._validate_time_window():
            return

        # Test vs production is not a per-campaign choice: it follows the
        # global Test Mode setting, both for tagging and for the actual run.
        test_mode = self.config.settings.test_mode.enabled

        vals = self.sending_tab.schedule_values()
        name = self._ask_campaign_name(company_ids, vals, test_mode, instant)
        if name is None:
            return

        # Re-stamp "now" after the dialog rather than before it: naming the
        # campaign takes a moment, and around midnight a stale stamp would
        # create a campaign dated yesterday, which the scheduler marks missed.
        if instant:
            vals = self.sending_tab.schedule_values()

        # The dialog promised "N available (M already reserved by another
        # campaign)" — keep that promise. Reserving them twice means two
        # campaigns mail the same firm.
        try:
            reserved = self.scheduled_ctrl.get_reserved_company_ids()
        except Exception as exc:
            logger.warning(f"Could not re-read reserved companies: {exc}")
            reserved = set()
        taken = [cid for cid in company_ids if cid in reserved]
        if taken:
            company_ids = [cid for cid in company_ids if cid not in reserved]
            logger.warning(
                f"{len(taken)} loaded companies are already reserved by another "
                f"campaign — left out of this one"
            )
            if not company_ids:
                QMessageBox.warning(
                    self,
                    self.i18n.t(K.common.warning),
                    self.i18n.t(K.campaign.all_reserved_elsewhere),
                )
                return

        profile_name = self._get_active_profile()
        try:
            campaign_id = self.scheduled_ctrl.create_campaign(
                profile_id=self._get_active_profile_id(),
                profile_name=profile_name,
                name=name,
                scheduled_date=vals["scheduled_date"],
                time_start=vals["time_start"],
                time_end=vals["time_end"],
                company_ids=company_ids,
                # Frozen here so a later toggle of the tab's checkbox cannot
                # change a run that is already queued.
                send_contact_forms=self.sending_tab.send_forms,
                campaign_settings=self._build_campaign_settings(profile_name, test_mode),
                is_test=test_mode,
            )
        except Exception as e:
            logger.error(f"Could not create scheduled campaign: {e}", exc_info=True)
            QMessageBox.critical(self, self.i18n.t(K.common.error), str(e))
            return

        logger.info(
            f"Scheduled campaign #{campaign_id} created by user"
            f"{' (instant start)' if instant else ''}"
        )
        # Launching with a hand-picked letter date is as deliberate as pressing
        # Save, so the date is kept for the next session too. Without this the
        # tab re-derives it from the day offset on the next start and it walks
        # forward one day per calendar day.
        self.sending_tab.persist_letter_date_pins()
        self._finish_campaign_creation(campaign_id, profile_name, instant)

    def _loaded_company_ids(self) -> list[int] | None:
        """Return the loaded companies' IDs, or None after warning that there are none.

        Returns:
            IDs of every loaded company, or None when nothing is loaded.
        """
        if not self.loaded_companies:
            QMessageBox.warning(
                self,
                self.i18n.t(K.common.warning),
                self.i18n.t(K.campaign.no_companies_warning),
            )
            return None
        return [
            int(c.get("company_id") or c.get("id") or 0)
            for c in self.loaded_companies
            if c.get("company_id") or c.get("id")
        ]

    def _confirm_short_window(self) -> bool:
        """Confirm an instant run that midnight is about to cut short.

        A campaign lives inside one calendar day: at 23:59 the scheduler stops
        the worker and marks the campaign timed_out, whatever is left staying
        reserved for Reschedule. Late in the evening that is minutes away, so
        say how few before the user commits rather than after.

        Returns:
            True to go ahead, False when the user backed out.
        """
        now = datetime.now()
        minutes_left = 23 * 60 + 59 - (now.hour * 60 + now.minute)
        if minutes_left >= _SHORT_WINDOW_MINUTES:
            return True

        answer = QMessageBox.question(
            self,
            self.i18n.t(K.campaign.short_window_title),
            self.i18n.t(K.campaign.short_window_body, minutes=minutes_left),
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            QMessageBox.StandardButton.No,
        )
        return answer == QMessageBox.StandardButton.Yes

    def _validate_time_window(self) -> bool:
        """Check that the scheduled time window is not empty or inverted.

        Returns:
            True when the window is usable, False after warning the user.
        """
        vals = self.sending_tab.schedule_values()
        if vals["time_start"] < vals["time_end"]:
            return True
        QMessageBox.warning(
            self,
            self.i18n.t(K.schedule_dialog.err_time_title),
            self.i18n.t(K.schedule_dialog.err_time_body),
        )
        return False

    def _ask_campaign_name(
        self, company_ids: list[int], vals: dict, test_mode: bool, instant: bool
    ) -> str | None:
        """Confirm the campaign and collect its name.

        Args:
            company_ids: Companies the campaign would reserve, for the preview.
            vals: Date and time window from the Email Campaign tab.
            test_mode: Global Test Mode state, shown read-only in the dialog.
            instant: True when the campaign starts now.

        Returns:
            The campaign name, or None when the user cancelled.
        """
        dates = self.sending_tab.campaign_dates
        dlg = ScheduleCampaignDialog(
            controller=self.scheduled_ctrl,
            company_ids=company_ids,
            summary={
                **vals,
                "letter_1_date": dates["letter_1_date"],
                "letter_2_date": dates["letter_2_date"],
                "pdf_count": self.sending_tab.pdf_count,
            },
            test_mode=test_mode,
            instant=instant,
            parent=self,
        )
        if dlg.exec() != ScheduleCampaignDialog.DialogCode.Accepted:
            return None
        return dlg.get_name()

    def _finish_campaign_creation(
        self, campaign_id: int, profile_name: str, instant: bool
    ) -> None:
        """Snapshot binary assets, refresh the UI, and fire an instant run.

        Args:
            campaign_id: The campaign that was just created.
            profile_name: Display name of its profile.
            instant: True when its time window is already open.
        """
        # Copy binary assets (PDF blanks, sig images) to the snapshot directory
        try:
            snap_dir = self._get_snapshot_dir(profile_name, campaign_id)
            self._copy_binary_assets_to_snapshot(profile_name, snap_dir)
        except Exception as exc:
            logger.warning(f"Could not copy binary assets for campaign #{campaign_id}: {exc}")

        self.scheduled_campaigns_tab.refresh()
        # Clear stale loaded list — reserved IDs now exclude these companies so
        # the user must Load again to get a correct (non-overlapping) list.
        self.loaded_companies = []
        self.sending_tab.set_loaded(0)
        # Only reserved IDs changed — invalidate cache without a full reload.
        self._invalidate_filter_cache()

        if instant:
            # The window is open as of this minute; poll now instead of losing
            # up to a minute waiting for the scheduler's own tick.
            self._scheduler_service.poll_now()

    def _profile_campaign_dates(self, profile_name: str) -> dict:
        """Return letter dates for a run that has no Email Campaign tab behind it.

        Contact-form runs start straight from their own tab, so there are no
        date pickers to read.  The form templates still need the dates, because
        they reference ``{datum_schreiben_1}`` / ``{datum_schreiben_2}`` — and
        a form must name the same day as the letter that reached the same
        company, so a date the firm pinned in the Email Campaign tab wins here
        too. Only without one do the firm's day offsets apply, relative to
        today.

        Args:
            profile_name: Display name of the profile the run belongs to.

        Returns:
            Dict with ``letter_1_date`` and ``letter_2_date`` as ``date``.
        """
        from datetime import date as _date, timedelta as _td
        from ui.tabs.sending_tab import usable_pin
        try:
            profile_campaign = self.profile_manager.load_profile(profile_name).get('campaign', {})
        except Exception as exc:
            logger.warning(f"Could not read campaign section of profile '{profile_name}': {exc}")
            profile_campaign = {}
        today = _date.today()

        def _resolve(index: int, default_days: int) -> "_date":
            pinned = usable_pin(profile_campaign.get(f'letter_{index}_date'))
            if pinned is not None:
                return pinned
            days = int(profile_campaign.get(f'letter_{index}_days_before', default_days))
            return today - _td(days=days)

        return {
            'letter_1_date': _resolve(1, 14),
            'letter_2_date': _resolve(2, 7),
        }

    def _confirm_email_only_run(self) -> bool:
        """Show what a plain-mailing campaign gives up; True when it may start.

        Placed on the single launch path both "start now" and "scheduled" go
        through, so neither can slip past it. In the default lead mode nothing
        is shown and the campaign proceeds untouched.

        Returns:
            True to continue, False when the user cancelled.
        """
        if not is_email_only(self.config.settings.campaign.lead_mode):
            return True

        from ui.dialogs.email_only_warning_dialog import (
            EmailOnlyWarningDialog,
            summarise_email_only_run,
        )
        try:
            templates = self._capture_text_templates(self._get_active_profile())
        except Exception as exc:
            logger.warning(f"Could not read templates for the mode warning: {exc}")
            templates = {}
        summary = summarise_email_only_run(self.loaded_companies, templates)
        dialog = EmailOnlyWarningDialog(summary, self)
        return dialog.exec() == EmailOnlyWarningDialog.DialogCode.Accepted

    def _build_campaign_settings(self, profile_name: str, test_mode: bool) -> dict:
        """Freeze everything a campaign run needs into a settings snapshot.

        Args:
            profile_name: Display name of the profile the campaign belongs to.
            test_mode: Global Test Mode state at the moment of creation.

        Returns:
            Campaign settings dict, stored alongside the campaign row.
        """
        campaign_settings = self.sending_tab.get_settings()
        # Subject and terminlink belong to the firm, not to the app: freeze the
        # profile's own values so a later profile switch cannot rewrite them.
        try:
            profile_campaign = self.profile_manager.load_profile(profile_name).get('campaign', {})
        except Exception as exc:
            logger.warning(f"Could not read campaign section of profile '{profile_name}': {exc}")
            profile_campaign = {}
        campaign_settings['email_subject'] = (
            profile_campaign.get('email_subject') or DEFAULT_EMAIL_SUBJECT
        )
        campaign_settings['terminlink'] = profile_campaign.get('terminlink', '')
        # Same argument for the lead mode: a campaign queued for a firm that
        # does plain mailing must still send plain mail in three days, even if
        # the profile has been switched back meanwhile.
        campaign_settings['lead_mode'] = normalize_lead_mode(
            profile_campaign.get('lead_mode')
        )
        # Freeze the run mode: the campaign starts hours or days from now, and
        # flipping the global Test Mode switch in between must not turn a test
        # run into a real one — nor divert a production run to the test inbox.
        campaign_settings['test_mode'] = test_mode
        campaign_settings['test_email'] = self.config.settings.test_mode.test_email
        # Freeze the letter dates exactly as the Email Campaign tab shows them —
        # the tab is the single source of truth for both Preview and the run.
        dates = self.sending_tab.campaign_dates
        campaign_settings['letter_1_cutoff_date'] = dates['letter_1_date'].isoformat()
        campaign_settings['letter_2_cutoff_date'] = dates['letter_2_date'].isoformat()
        # Freeze text templates at schedule time
        campaign_settings['_templates'] = self._capture_text_templates(profile_name)
        return campaign_settings

    def _on_campaign_due(self, campaign_id: int) -> None:
        """[Signal: campaign_due from CampaignSchedulerService] Auto-start a scheduled campaign."""
        campaign = self.scheduled_ctrl.get_by_id(campaign_id)
        if not campaign:
            logger.error(f"Auto-start: campaign #{campaign_id} not found in DB")
            return

        profile_name = campaign.get("profile_name", "")
        stored_profile_id = campaign.get("profile_id", "")

        # The profile may have been renamed since scheduling — resolve the
        # current name from the stored UUID so config, templates and the
        # snapshot directory are found under the new name.
        if stored_profile_id:
            resolved = self.profile_manager.get_profile_name_by_id(stored_profile_id)
            if resolved and resolved != profile_name:
                logger.info(
                    f"Auto-start campaign #{campaign_id}: profile renamed "
                    f"'{profile_name}' → '{resolved}'"
                )
                profile_name = resolved

        if not profile_name:
            logger.error(f"Auto-start campaign #{campaign_id}: no profile_name")
            return

        profile_id = stored_profile_id or self.profile_manager.get_profile_id(profile_name)

        if self.campaign_launcher.is_profile_busy(profile_id):
            # Queue instead of skip-and-retry: starts the moment the
            # profile's current session ends (see _on_queued_campaign_ready).
            self.campaign_launcher.queue_scheduled(profile_id, campaign_id)
            return

        if not self._file_already_mailed(campaign_id):
            return
        # Load companies from DB (reserved ones for this campaign)
        reserved = self.scheduled_ctrl.get_companies(campaign_id, status="reserved")
        company_ids = [c["company_id"] for c in reserved]
        if not company_ids:
            logger.warning(f"Auto-start campaign #{campaign_id}: no reserved companies")
            self.scheduled_ctrl.mark_completed(campaign_id)
            self._scheduler_service.unregister_running(campaign_id)
            self.scheduled_campaigns_tab.refresh()
            return

        companies = self.campaign_controller.get_companies_by_ids(company_ids)
        if not companies:
            logger.warning(f"Auto-start campaign #{campaign_id}: DB returned no companies")
            return

        # Build campaign_settings: compute letter dates relative to scheduled_date
        from datetime import date as _date, timedelta as _td
        campaign_settings = self.scheduled_ctrl.get_campaign_settings(campaign_id)
        l1 = campaign_settings.get("letter_1_days_before", 14)
        l2 = campaign_settings.get("letter_2_days_before", 7)
        sched_date_str = campaign.get("scheduled_date", _date.today().isoformat())
        try:
            sched_date = _date.fromisoformat(sched_date_str)
        except ValueError:
            sched_date = _date.today()

        def _parse_cutoff(stored: str | None, fallback: "_date") -> "_date":
            if stored:
                try:
                    return _date.fromisoformat(stored)
                except ValueError:
                    pass
            return fallback

        campaign_dates = {
            "letter_1_date": _parse_cutoff(
                campaign_settings.get("letter_1_cutoff_date"),
                sched_date - _td(days=int(l1)),
            ),
            "letter_2_date": _parse_cutoff(
                campaign_settings.get("letter_2_cutoff_date"),
                sched_date - _td(days=int(l2)),
            ),
        }

        # Build a frozen config snapshot from the campaign's own profile so that
        # the current active profile cannot contaminate this run.
        snap_dir = self._get_snapshot_dir(profile_name, campaign_id)
        snapshot_dir_str = str(snap_dir) if snap_dir.exists() else None
        try:
            run_config = build_campaign_run_config(
                profile_name=profile_name,
                profile_manager=self.profile_manager,
                config_manager=self.config,
                campaign_settings=campaign_settings,
                campaign_dates=campaign_dates,
                send_forms=bool(campaign.get("send_contact_forms")),
                snapshot_dir=snapshot_dir_str,
            )
        except ProfileUnreadable as exc:
            logger.error(f"Auto-start campaign #{campaign_id}: {exc}")
            self._scheduled_start_failed(campaign_id, str(exc))
            return
        except Exception as e:
            logger.error(
                f"Auto-start campaign #{campaign_id}: cannot build run config"
                f" for '{profile_name}': {e}"
            )
            return

        # What "configured" means depends on the backend. Amazon SES does not
        # use the SMTP login at all - under it those fields survive only as the
        # reply mailbox - so demanding smtp_user there would refuse to start a
        # campaign that is perfectly able to send, and say "SMTP not
        # configured" about a setting SES never reads.
        if run_config.smtp.get("backend") == BACKEND_SES:
            required = ("from_email", "aws_region",
                        "aws_access_key_id", "aws_secret_access_key")
            transport = "Amazon SES"
        else:
            required = ("smtp_host", "smtp_user", "smtp_password", "from_email")
            transport = "SMTP"
        missing = [key for key in required if not run_config.smtp.get(key)]
        if missing:
            logger.error(
                f"Auto-start campaign #{campaign_id}: {transport} not configured "
                f"for '{profile_name}' - missing {', '.join(missing)}"
            )
            return

        # Async launch: mark_started + register_running happen in
        # _on_launcher_email_started, synchronously after worker.start() on
        # the GUI thread — before any worker signal can be processed, so an
        # instantly-finishing worker still sees the campaign registered.
        # Failure path (prep or start) → _on_launcher_email_failed → missed.
        if not self.campaign_launcher.launch_email(
            run_config, companies, scheduled_campaign_id=campaign_id
        ):
            # Lost a race with another start for this profile — queue it.
            self.campaign_launcher.queue_scheduled(profile_id, campaign_id)
            return
        logger.info(
            f"Scheduled campaign #{campaign_id} preparation started for '{profile_name}'"
        )

    def _on_campaign_timed_out(self, campaign_id: int) -> None:
        """[Signal: campaign_timed_out from CampaignSchedulerService] Stop running campaign."""
        campaign = self.scheduled_ctrl.get_by_id(campaign_id)
        if not campaign:
            return
        # Don't overwrite a campaign that already finished cleanly.
        if campaign.get("status") in ("completed", "cancelled", "missed"):
            self._scheduler_service.unregister_running(campaign_id)
            return
        # The stored UUID, not the name: after a rename the name no longer
        # resolves, the session is not found and the worker keeps sending
        # past the end of its window while the DB already says timed_out.
        profile_id = campaign.get("profile_id") or self.profile_manager.get_profile_id(
            campaign.get("profile_name", "")
        )
        session = self.campaign_registry.get_session(profile_id)
        # Only this campaign's own run — never another session of the profile
        # (e.g. a followup card or a later campaign).
        if session and session.scheduled_campaign_id == campaign_id:
            try:
                session.worker.stop()
            except Exception as _e:
                logger.warning(f"Could not stop worker for campaign #{campaign_id}: {_e}")
        self.scheduled_ctrl.mark_timed_out(campaign_id)
        self._scheduler_service.unregister_running(campaign_id)
        self.scheduled_campaigns_tab.refresh()
        logger.info(f"Scheduled campaign #{campaign_id} timed out and stopped")

    def _on_campaigns_missed(self, campaigns: list) -> None:
        """[Signal: campaigns_missed from CampaignSchedulerService] Log + refresh."""
        for c in campaigns:
            logger.warning(
                f"Scheduled campaign #{c.get('id')} '{c.get('name')}' marked as "
                f"{c.get('status')} (was {c.get('scheduled_date')})"
            )
            # A missed campaign can no longer wait in the launcher queue.
            self.campaign_launcher.drop_queued(int(c.get("id", 0)))
        # Status changed in DB without user action — reflect it immediately.
        self.scheduled_campaigns_tab.refresh()

    def _on_campaign_queue_changed(self) -> None:
        """[Signal: queue_changed from CampaignLauncher] Update queued UI.

        Renders passive 'queued' cards in the Campaign Manager tab and the
        amber 'queued' status in the Scheduled tab.
        """
        ids = self.campaign_launcher.queued_campaign_ids()
        info = []
        for cid in ids:
            c = self.scheduled_ctrl.get_by_id(cid)
            if c:
                info.append({
                    "id": cid,
                    "name": c.get("name", ""),
                    "profile_name": c.get("profile_name", ""),
                })
        self.campaign_manager_tab.set_queued(info)
        self.scheduled_campaigns_tab.set_queued_ids(set(ids))

    def _on_followups_missed(self, followups: list) -> None:
        """[Signal: followups_missed from CampaignSchedulerService] Log + refresh."""
        for fu in followups:
            logger.warning(
                f"Scheduled followup #{fu.get('id')} (profile "
                f"'{fu.get('profile_name')}') marked {fu.get('status')} — was due "
                f"{fu.get('scheduled_date')}. Use Reschedule to re-activate."
            )
        self.scheduled_campaigns_tab.refresh()

    def _auto_schedule_followup(
        self, campaign_id: int, session, sent_count: int = 0
    ) -> None:
        """Create a scheduled followup (+14 days) for a completed campaign.

        Only created if the campaign has at least one company with status='sent'
        and no followup already exists for this campaign.  Test campaigns never
        get one.

        Args:
            campaign_id: ID of the completed scheduled campaign.
            session: CampaignSession for this profile.
            sent_count: Authoritative sent count from worker stats. Used as
                primary check; DB is queried only as fallback (the dual-write
                can silently fail under a deadlock, leaving the DB count at 0).
        """
        try:
            if self.followup_ctrl.followup_exists_for_campaign(campaign_id):
                logger.info(
                    f"Followup already exists for campaign #{campaign_id}, skipping auto-create"
                )
                return

            # If the worker reported sent > 0, trust it — the DB dual-write may
            # have failed (deadlock) so get_companies() could return empty.
            if sent_count == 0:
                db_sent = self.scheduled_ctrl.get_companies(campaign_id, status="sent")
                sent_count = len(db_sent)

            if sent_count == 0:
                logger.info(
                    f"Campaign #{campaign_id} has no sent companies — no followup scheduled"
                )
                return

            campaign = self.scheduled_ctrl.get_by_id(campaign_id)
            if not campaign:
                return

            # A test campaign gets no followup. It would fire ~14 days later
            # and read the live Test Mode switch, which by then may well say
            # production — a test run must not be able to grow into a real
            # send. Test campaigns are undone via Release anyway.
            if campaign.get("is_test"):
                logger.info(
                    f"Campaign #{campaign_id} is a test run — no followup scheduled"
                )
                return

            profile_id = campaign.get("profile_id", "")
            profile_name = campaign.get("profile_name", "")

            from datetime import date as _date
            followup_id = self.followup_ctrl.create_from_campaign(
                campaign_id=campaign_id,
                profile_id=profile_id,
                profile_name=profile_name,
                base_date=_date.today(),
                days_offset=14,
                # Inherit the campaign's send-window start so the followup
                # goes out at the same time of day the user chose originally
                time_start=campaign.get("time_start") or None,
            )
            logger.info(
                f"Auto-scheduled followup #{followup_id} for campaign #{campaign_id} "
                f"(profile='{profile_name}', +14 days)"
            )
            self.scheduled_campaigns_tab.refresh()
        except Exception as exc:
            logger.warning(f"Could not auto-schedule followup for campaign #{campaign_id}: {exc}")

    def _on_followup_due(self, followup_id: int) -> None:
        """[Signal: followup_due from CampaignSchedulerService] Start a scheduled followup."""
        from workers.followup_scheduled_worker import FollowupScheduledWorker
        from workers.worker_base import wait_and_release

        followup = self.followup_ctrl.get_by_id(followup_id)
        if not followup:
            logger.error(f"Followup #{followup_id} not found in DB")
            return

        if followup_id in self._followup_workers:
            logger.warning(f"Followup #{followup_id} already running — skipping")
            return

        # The brake. The scheduler already stops offering due followups while it
        # is off, so this is the belt to those braces - and it must come before
        # mark_started, so the row is left pending rather than consumed.
        if not self.followup_sending_enabled():
            logger.info(
                f"Followup #{followup_id} not started: follow-up sending is "
                f"switched off in Settings"
            )
            self._scheduler_service.unregister_followup_running(followup_id)
            return

        campaign_id = followup["campaign_id"]
        profile_id = followup["profile_id"]
        profile_name = followup["profile_name"]

        # Belt and braces for rows created before test campaigns stopped
        # spawning followups: never let a test run send a second email, which
        # would go out under whatever Test Mode says today, not back then.
        if campaign_id:
            parent = self.scheduled_ctrl.get_by_id(campaign_id)
            if parent and parent.get("is_test"):
                logger.info(
                    f"Followup #{followup_id} belongs to test campaign "
                    f"#{campaign_id} — cancelling instead of sending"
                )
                self.followup_ctrl.cancel(followup_id)
                self.scheduled_campaigns_tab.refresh()
                return

        # The up-front decision: without a reply mailbox nobody can tell who
        # already answered, so nothing is sent (the ben@neuwerk.example case of
        # 18.09.2026). Filed failed with the reason; Reschedule after setup.
        problem = self._followup_reply_problem(profile_id, profile_name)
        if problem:
            self.followup_ctrl.mark_failed(followup_id, reason=problem)
            self._scheduler_service.unregister_followup_running(followup_id)
            self.scheduled_campaigns_tab.refresh()
            self._warn_nonmodal(
                self.i18n.t(K.followup.reply_mailbox_missing_title),
                self.i18n.t(
                    K.followup.scheduled_blocked_text,
                    id=followup_id,
                    profile=profile_name or profile_id,
                    reason=problem,
                ),
            )
            return

        # One followup at a time, app-wide. It was once one per profile, which
        # is not enough: every profile sends through the same relay account and
        # reads the same mailbox, so followups of different profiles running side
        # by side still mean concurrent SMTP on one login and concurrent IMAP on
        # one mailbox; three follow-ups running side by side that way once went
        # out at three times the configured rate. And a queue held back by the brake for a
        # week becomes due together the day after it is released, so this is what
        # drains it one at a time instead of all at once.
        #
        # Leave this one pending; the next poll offers it again.
        running = [fid for fid in self._followup_workers if fid != followup_id]
        if running:
            logger.info(
                f"Followup #{followup_id} waits: followup "
                f"#{running[0]} is still running"
            )
            self._scheduler_service.unregister_followup_running(followup_id)
            return

        raw_ids = followup.get("email_sent_ids")
        if raw_ids:
            import json as _json
            try:
                email_sent_ids = _json.loads(raw_ids)
                if not isinstance(email_sent_ids, list):
                    logger.error(f"Followup #{followup_id}: email_sent_ids is not a list after JSON parse — treating as manual abort")
                    email_sent_ids = []
            except Exception as _e:
                logger.error(f"Followup #{followup_id}: failed to parse email_sent_ids JSON: {_e}")
                email_sent_ids = []
        else:
            email_sent_ids = None

        delay_seconds = followup.get("delay_seconds")

        self.followup_ctrl.mark_started(followup_id)
        self._scheduler_service.register_followup_running(followup_id)

        worker = FollowupScheduledWorker(
            followup_id=followup_id,
            campaign_id=campaign_id,
            profile_id=profile_id,
            profile_name=profile_name,
            config=self.config,
            db=self.db,
            email_sent_ids=email_sent_ids,
            delay_seconds=delay_seconds,
        )
        worker.log.connect(lambda msg, fid=followup_id: logger.info(f"Followup #{fid}: {msg}"))
        worker.finished_stats.connect(self._on_followup_worker_finished)
        worker.error.connect(self._on_followup_worker_error)

        # Show the scheduled followup as a live card in the Active tab, exactly
        # like an email (email_1) or manual followup campaign. CampaignManagerTab
        # reads only from CampaignRegistry, so without a session it stays hidden.
        # Skip only if the profile already has an active session (avoids
        # clobbering a concurrent campaign that shares the registry's per-profile
        # key); the followup still runs, just without its own card.
        if not self.campaign_registry.is_profile_running(profile_id):
            worker.progress.connect(
                lambda cur, tot, pid=profile_id: self.campaign_registry.update_session(
                    pid, current=cur, total=tot
                )
            )
            worker.log.connect(
                lambda msg, pid=profile_id: self.campaign_registry.update_session(
                    pid, status_text=msg
                )
            )
            session = CampaignSession(
                profile_id=profile_id,
                profile_name=profile_name or profile_id,
                campaign_type="followup",
                worker=worker,
            )
            self.campaign_registry.add_session(session)
            self._followup_session_pids[followup_id] = profile_id
        else:
            logger.warning(
                f"Profile '{profile_name or profile_id}' already has an active "
                f"campaign — scheduled followup #{followup_id} runs without an "
                f"Active-tab card"
            )

        # Safe disposal: hold the worker alive until its QThread truly stops
        # (built-in finished). The on_released callback runs on the GUI thread on
        # every exit path (completion, error, or Stop mid-IMAP) and removes the
        # Active card + worker refs, so nothing leaks or stays stuck.
        wait_and_release(
            worker,
            on_released=lambda fid=followup_id: self._cleanup_followup_session(fid),
        )

        self._followup_workers[followup_id] = worker
        worker.start()
        self.scheduled_campaigns_tab.refresh()
        logger.info(
            f"Scheduled followup #{followup_id} started for campaign #{campaign_id} "
            f"profile='{profile_name}'"
        )

    def _on_followup_worker_finished(
        self, followup_id: int, sent: int, failed: int
    ) -> None:
        """[Signal: FollowupScheduledWorker.finished] Mark followup completed."""
        # Cache: scheduled followup writes to emails_sent_<pid>. Look up which
        # profile this followup belonged to and invalidate its sent-history.
        pid = self._followup_session_pids.get(followup_id)
        if pid:
            self._invalidate_sent_cache(pid)
        worker = self._followup_workers.get(followup_id)
        # A stopped run is not complete: its remaining firms are still at
        # sent_1. Filed as 'failed' it keeps its Reschedule button, and a
        # retry skips everyone who already got the followup (now sent_2).
        complete = worker is None or worker.ran_to_completion()
        try:
            if complete:
                self.followup_ctrl.mark_completed(followup_id, sent=sent, failed=failed)
            else:
                logger.warning(
                    f"Scheduled followup #{followup_id} stopped before the end "
                    f"(sent={sent}, failed={failed}) — marked failed for Reschedule"
                )
                why = ("follow-up sending was switched off" if worker.stopped_by_brake
                       else worker.stopped_because or "stopped before the end")
                self.followup_ctrl.mark_failed(
                    followup_id, sent=sent, failed=failed,
                    reason=f"{why} — Reschedule sends the rest",
                )
        except Exception as exc:
            logger.warning(f"Could not mark followup #{followup_id} finished: {exc}")
        self._scheduler_service.unregister_followup_running(followup_id)
        self._followup_workers.pop(followup_id, None)
        self.scheduled_campaigns_tab.refresh()
        logger.info(f"Scheduled followup #{followup_id} finished: sent={sent}, failed={failed}")
        if worker is not None and worker.stopped_by_brake:
            self._warn_nonmodal(
                self.i18n.t(K.followup.sending_off_title),
                self.i18n.t(
                    K.followup.scheduled_stopped_text, id=followup_id,
                    profile=worker.profile_name, sent=sent, failed=failed,
                ),
            )
        elif worker is not None and worker.stopped_because:
            self._warn_nonmodal(
                self.i18n.t(K.followup.problem_title),
                self.i18n.t(
                    K.followup.scheduled_problem_text, id=followup_id,
                    profile=worker.profile_name, sent=sent, reason=worker.stopped_because,
                ),
            )

    def _on_followup_worker_error(self, followup_id: int, message: str) -> None:
        """[Signal: FollowupScheduledWorker.error] Mark followup failed."""
        try:
            self.followup_ctrl.mark_failed(followup_id, reason=message)
        except Exception as exc:
            logger.warning(f"Could not mark followup #{followup_id} failed: {exc}")
        self._scheduler_service.unregister_followup_running(followup_id)
        self._followup_workers.pop(followup_id, None)
        logger.error(f"Scheduled followup #{followup_id} error: {message}")
        self.scheduled_campaigns_tab.refresh()

    def _followup_reply_problem(self, profile_id: str, profile_name: str) -> str | None:
        """Is the reply mailbox of this followup's profile set up?

        Resolves the profile like ``_on_campaign_due`` (the UUID survives a
        rename) and asks ``reply_mailbox_problem`` about its SMTP section.

        Returns:
            None when the followup may run, else the reason it may not.
        """
        from shared.reply_mailbox import mailbox_problem

        name = profile_name
        if profile_id:
            resolved = self.profile_manager.get_profile_name_by_id(profile_id)
            if resolved:
                name = resolved
        try:
            profile_data = self.profile_manager.load_profile(name)
        except Exception as exc:
            return f"profile '{name}' could not be read: {exc}"
        return mailbox_problem(profile_data, self.config)

    def _warn_nonmodal(self, title: str, text: str) -> None:
        """Show a warning that does not block the event loop.

        Used from scheduler callbacks: a modal box would freeze the poll and
        every running campaign's UI updates until someone clicks OK.
        """
        box = QMessageBox(QMessageBox.Icon.Warning, title, text,
                          QMessageBox.StandardButton.Ok, self)
        box.setAttribute(Qt.WidgetAttribute.WA_DeleteOnClose)
        box.open()

    def _cleanup_followup_session(self, followup_id: int) -> None:
        """[QThread.finished] Drop the Active-tab card and worker refs.

        Runs once when the worker thread has fully stopped, on every exit path
        (normal completion, error, or Stop during the IMAP phase where
        finished_stats may not fire). Removing the CampaignRegistry session here
        makes CampaignManagerTab destroy the card automatically.

        Args:
            followup_id: The scheduled followup whose worker just finished.
        """
        self._followup_workers.pop(followup_id, None)
        pid = self._followup_session_pids.pop(followup_id, None)
        if pid:
            self.campaign_registry.remove_session(pid)

    def _on_view_detail(self, campaign_id: int) -> None:
        """[Signal: view_detail_requested from ScheduledCampaignsTab] Open detail dialog."""
        campaign = self.scheduled_ctrl.get_by_id(campaign_id)
        profile_name = campaign.get("profile_name", "") if campaign else ""
        dlg = ScheduleDetailDialog(
            controller=self.scheduled_ctrl,
            campaign_id=campaign_id,
            profile_name=profile_name,
            parent=self,
        )
        dlg.exec()
        self.scheduled_campaigns_tab.refresh()
        # Block writes 'blocked' rows into the profile's sent history — drop
        # the cached history so the next Load leaves those firms out.
        profile_id = (campaign or {}).get("profile_id")
        if profile_id:
            self._invalidate_sent_cache(profile_id)
            if profile_id == self._get_active_profile_id():
                self._request_sent_history()
        # Reserved IDs changed — invalidate cache without a full reload.
        self._invalidate_filter_cache()

    def _on_reschedule(self, campaign_id: int) -> None:
        """[Signal: reschedule_requested from ScheduledCampaignsTab] Open reschedule dialog."""
        dlg = RescheduleDialog(
            controller=self.scheduled_ctrl,
            campaign_id=campaign_id,
            parent=self,
        )
        if dlg.exec() != RescheduleDialog.DialogCode.Accepted:
            return
        vals = dlg.get_values()
        try:
            new_id = self.scheduled_ctrl.reschedule_remaining(
                original_campaign_id=campaign_id,
                new_date=vals["scheduled_date"],
                new_time_start=vals["time_start"],
                new_time_end=vals["time_end"],
            )
            logger.info(f"Campaign #{campaign_id} rescheduled → new campaign #{new_id}")
        except Exception as e:
            QMessageBox.critical(self, self.i18n.t(K.common.error), str(e))
            return

        # Copy binary snapshot from original campaign to the new one.
        orig_campaign = self.scheduled_ctrl.get_by_id(campaign_id) or {}
        # The directory moved if the profile was renamed since.
        orig_profile = (
            self.profile_manager.get_profile_name_by_id(orig_campaign.get("profile_id") or "")
            or orig_campaign.get("profile_name", "")
        )
        if orig_profile:
            try:
                import shutil
                old_snap = self._get_snapshot_dir(orig_profile, campaign_id)
                new_snap = self._get_snapshot_dir(orig_profile, new_id)
                if old_snap.exists() and not new_snap.exists():
                    shutil.copytree(str(old_snap), str(new_snap))
                    logger.info(f"Binary snapshot copied: {old_snap} → {new_snap}")
            except Exception as exc:
                logger.warning(f"Could not copy snapshot for rescheduled campaign: {exc}")

        self.scheduled_campaigns_tab.refresh()

    def _on_cancel_scheduled(self, campaign_id: int) -> None:
        """[Signal: cancel_campaign_requested from ScheduledCampaignsTab] Cancel campaign."""
        try:
            self.scheduled_ctrl.mark_cancelled(campaign_id)
        except Exception as e:
            logger.error(f"Could not cancel campaign #{campaign_id}: {e}")
        # Cancelled campaigns must not fire later from the launcher queue.
        self.campaign_launcher.drop_queued(campaign_id)
        self.scheduled_campaigns_tab.refresh()
        self._invalidate_filter_cache()

    def _on_release_test_scheduled(self, campaign_id: int) -> None:
        """[Signal: release_test_requested] Full undo of a test campaign."""
        try:
            deleted = self.scheduled_ctrl.release_test_campaign(campaign_id)
            logger.info(
                f"Test campaign #{campaign_id} released: {deleted} emails_sent rows deleted"
            )
        except Exception as e:
            logger.error(f"Could not release test campaign #{campaign_id}: {e}", exc_info=True)
            QMessageBox.critical(self, self.i18n.t(K.common.error), str(e))
            return
        self.scheduled_campaigns_tab.refresh()
        self._invalidate_filter_cache()

    def _profile_label_for_key(self, profile_key: str) -> str:
        """Return a readable profile name for a sent-table profile key.

        Args:
            profile_key: Sanitised profile UUID as used in table names, or
                ``'__base__'`` for the legacy non-profile table.

        Returns:
            The profile display name, or the key itself when unresolvable.
        """
        if profile_key == BASE_PROFILE_KEY:
            return self.i18n.t(K.settings.release_legacy_profile)
        try:
            for name in self.profile_manager.list_profiles():
                uuid = self.profile_manager.get_profile_id(name)
                if re.sub(r'[^a-z0-9]', '_', (uuid or '').lower()).strip('_') == profile_key:
                    return name
        except Exception as exc:
            logger.debug(f"Could not resolve profile key '{profile_key}': {exc}")
        return profile_key

    def _on_release_test_sends(self, email: str) -> None:
        """[Signal: release_test_sends_requested] Delete all sends to *email*.

        Test-mode emails are recorded like real sends and therefore exclude
        their companies from future campaigns. Deleting those rows (in every
        profile) makes the companies selectable again.

        Args:
            email: Recipient address entered in the Settings tab.
        """
        i18n = self.i18n

        # A running campaign writes from its own DB connection — deleting rows
        # underneath it would race with in-flight inserts.
        if self.campaign_registry.has_active_sessions():
            QMessageBox.warning(
                self,
                i18n.t(K.common.warning),
                i18n.t(K.settings.release_blocked_running),
            )
            return

        try:
            counts = self.test_release_ctrl.preview(email)
        except ValueError:
            QMessageBox.warning(
                self,
                i18n.t(K.common.warning),
                i18n.t(K.settings.release_invalid_email),
            )
            return
        except Exception as exc:
            logger.error(f"Release preview for '{email}' failed: {exc}", exc_info=True)
            QMessageBox.critical(self, i18n.t(K.common.error), str(exc))
            return

        total = sum(counts.values())
        if not total:
            QMessageBox.information(
                self,
                i18n.t(K.common.info),
                i18n.t(K.settings.release_none_found).format(email=email),
            )
            return

        breakdown = "\n".join(
            f"  • {self._profile_label_for_key(key)}: {n}"
            for key, n in sorted(counts.items(), key=lambda kv: -kv[1])
        )
        reply = QMessageBox.question(
            self,
            i18n.t(K.settings.release_confirm_title),
            i18n.t(K.settings.release_confirm_body).format(total=total, email=email, breakdown=breakdown),
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            QMessageBox.StandardButton.No,
        )
        if reply != QMessageBox.StandardButton.Yes:
            return

        self._show_busy(i18n.t(K.settings.release_group))
        try:
            deleted = self.test_release_ctrl.release(email)
        except Exception as exc:
            logger.error(f"Release of sends to '{email}' failed: {exc}", exc_info=True)
            QMessageBox.critical(self, i18n.t(K.common.error), str(exc))
            return
        finally:
            self._hide_busy()

        self._refresh_after_release()

        QMessageBox.information(
            self,
            i18n.t(K.common.success),
            i18n.t(K.settings.release_done).format(count=sum(deleted.values()), email=email),
        )

    def _on_cancel_scheduled_followups(self) -> None:
        """[Signal: cancel_scheduled_followups_requested] Cancel every pending follow-up.

        For when the reply matching cannot be trusted: nobody can say which
        firms already answered, so nothing scheduled may go out. Only rows
        still 'pending' are cancelled - sent, missed and failed ones stay as
        history, and a follow-up running right now is left alone - the
        confirmation says so when there is one.
        """
        i18n = self.i18n
        try:
            pending = self.followup_ctrl.get_pending()
            running = self.followup_ctrl.get_all(["running"])
        except Exception as exc:
            logger.error(f"Reading scheduled follow-ups failed: {exc}", exc_info=True)
            QMessageBox.critical(self, i18n.t(K.common.error), str(exc))
            return

        if not pending:
            QMessageBox.information(
                self,
                i18n.t(K.common.info),
                i18n.t(K.settings.followup_cancel_all_none),
            )
            return

        dates = sorted(str(fu.get("scheduled_date") or "") for fu in pending)

        def _de(iso: str) -> str:
            y, _, rest = iso.partition("-")
            m, _, d = rest.partition("-")
            return f"{d}.{m}.{y}" if d else iso

        body = i18n.t(K.settings.followup_cancel_all_confirm_body).format(count=len(pending), first=_de(dates[0]), last=_de(dates[-1]))
        if running:
            body += "\n\n" + i18n.t(K.settings.followup_cancel_all_running).format(count=len(running))
        reply = QMessageBox.question(
            self,
            i18n.t(K.settings.followup_cancel_all_confirm_title),
            body,
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            QMessageBox.StandardButton.No,
        )
        if reply != QMessageBox.StandardButton.Yes:
            return

        try:
            cancelled = self.followup_ctrl.cancel_all_pending()
        except Exception as exc:
            logger.error(f"Cancelling all scheduled follow-ups failed: {exc}", exc_info=True)
            QMessageBox.critical(self, i18n.t(K.common.error), str(exc))
            return

        self.scheduled_campaigns_tab.refresh()
        QMessageBox.information(
            self,
            i18n.t(K.common.success),
            i18n.t(K.settings.followup_cancel_all_done).format(count=len(cancelled)),
        )

    def _refresh_after_release(self) -> None:
        """Drop every sent-history cache layer after rows were deleted.

        Without this the FilterEngine keeps its old masks and the released
        companies stay hidden until the next app start.
        """
        try:
            self._app_cache.invalidate_sent(None)
        except Exception as exc:
            logger.warning(f"AppDataCache invalidate_sent(None) failed: {exc}")
        self._request_sent_history()
        self._invalidate_filter_cache()
        self.refresh_dashboard()
        self.refresh_tracking()

    # =========================================================================
    # TIMER SIGNAL HANDLERS
    # =========================================================================

    def _on_worker_delay_started(self, profile_id: str, seconds: int) -> None:
        """Worker is sleeping before next send — store next_send_at in registry."""
        next_send_at = datetime.now() + timedelta(seconds=seconds)
        self.campaign_registry.update_session(profile_id, next_send_at=next_send_at)

    def _on_worker_rate_limit_started(self, profile_id: str, seconds: int) -> None:
        """Worker hit a 429 rate limit — store rate_limit_until in registry."""
        rate_limit_until = datetime.now() + timedelta(seconds=seconds)
        self.campaign_registry.update_session(profile_id, rate_limit_until=rate_limit_until)

    def _on_worker_rate_limit_ended(self, profile_id: str) -> None:
        """429 wait is over — clear rate_limit_until in registry."""
        self.campaign_registry.update_session(profile_id, rate_limit_until=None)

    # =========================================================================
    # TRACKING & STATS
    # =========================================================================

    def _on_tab_changed(self, index: int) -> None:
        """Load stale data when user switches to a tab that needs a refresh."""
        if self.tabs.widget(index) is self.tracking_tab:
            if self.tracking_tab.property("needs_refresh"):
                self.tracking_tab.setProperty("needs_refresh", False)
                self.tracking_tab.load_history()
        elif self.tabs.widget(index) is self.dashboard_tab:
            self.refresh_dashboard()

    def _off_thread_stats(self, work) -> Callable[[], Any]:
        """Wrap *work* so it queries through a thread-private stats controller.

        ``AsyncRunner`` hands the callable to a ``QThreadPool`` thread, and the
        GUI thread's psycopg2 connection may not be used from there: psycopg2
        corrupts the protocol, and a failed read rolls back, which
        on that shared connection can discard an uncommitted GUI-thread
        transaction — a campaign's company reservations, for instance. The
        background query therefore opens its own connection, builds its own
        controller on it, and closes it again.

        The profile name is read here, on the GUI thread, so the background
        query never reads state the user can change underneath it.

        Args:
            work: Receives a :class:`StatsController`; returns whatever should
                reach the result slot.

        Returns:
            A zero-argument callable for :meth:`AsyncRunner.run`.
        """
        profile_name = self.dashboard_tab.stats_controller.profile_name
        config = self.config

        def _run():
            try:
                own = WorkerBase.open_own_db(self.db)
            except OwnConnectionError as exc:
                logger.warning(f"Stats refresh skipped, no own DB connection: {exc}")
                return None
            try:
                return work(StatsController(own, config, profile_name=profile_name))
            finally:
                own.disconnect()

        return _run

    def refresh_tracking(self):
        """Reload tracking history — deferred if the tab is not visible."""
        tracking_index = self.tabs.indexOf(self.tracking_tab)
        if self.tabs.currentIndex() == tracking_index:
            self.tracking_tab.load_history()
        else:
            # Mark as stale; load on next tab activation.
            self.tracking_tab.setProperty("needs_refresh", True)

    def refresh_dashboard(self):
        """Trigger a stats refresh on the dashboard tab off the main thread."""
        def _fetch(ctrl):
            cross = ctrl.get_dashboard_stats_all_profiles()
            single = ctrl.get_dashboard_stats()
            return (cross, single)
        self._dashboard_runner.run(self._off_thread_stats(_fetch))

    def _on_dashboard_fetched(self, result: object) -> None:
        """Apply dashboard stats (arrives on main thread from AsyncRunner)."""
        if result is None:
            return  # No private connection was available; cards keep their values.
        try:
            cross, single = result
            self.dashboard_tab.apply_stats(cross, single)
        except Exception as exc:
            logger.warning(f"Could not apply dashboard stats: {exc}")

    def update_countdown(self):
        """Countdown display is handled by CampaignManagerTab — no-op kept for timer compat."""

    # =========================================================================
    # WINDOW CLOSE GUARD
    # =========================================================================

    def closeEvent(self, event) -> None:
        """Prompt before closing if campaigns are still running."""
        if self.campaign_registry.has_active_sessions():
            count = len(self.campaign_registry.get_all_sessions())
            i18n = self.i18n
            reply = QMessageBox.question(
                self,
                i18n.t(K.campaign_manager.close_warning_title),
                i18n.t(K.campaign_manager.close_warning_body).format(count=count),
                QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            )
            if reply != QMessageBox.StandardButton.Yes:
                event.ignore()
                return
            for s in self.campaign_registry.get_all_sessions():
                try:
                    s.worker.stop()
                    s.worker.wait()
                except Exception:
                    pass
        self.countdown_timer.stop()
        self.ses_guard.set_active(False)
        self.reply_watch_timer.stop()
        worker = self._reply_watch_worker
        if worker is not None and worker.isRunning():
            # It only reads mail and marks answered rows, so it is safe to cut
            # short; an unfinished pass leaves its UID watermark unsaved and is
            # simply redone next time.
            worker.stop()
            worker.wait(5000)
        self._scheduler_service.stop()
        # A full WZ read takes 30-50 s: cancel it (its query is cancelled on
        # the server, later steps are skipped) and wait until the thread has
        # ended, so Qt never destroys a running QThread.
        self._wz_loader.cancel()
        self._wz_loader.wait(None)
        # A filter engine load cannot be cancelled; it ends within seconds.
        # Closing during rapid reloads used to destroy its running thread.
        if self._engine_loader is not None:
            self._engine_loader.wait(None)
        event.accept()

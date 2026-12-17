#!/usr/bin/env python3
"""
Contact forms tab — loads companies itself and controls Sender worker.

Layout (2 blocks):
  Step 1 — Prepare : filter / load companies, DB overview
  Step 2 — Send    : configure delays & letter-date filters, launch Send

Pause/Stop controls live exclusively in CampaignManagerTab (Active tab).
After clicking Start/FastSend, MainWindow navigates to the Active tab.
"""

from datetime import date
import logging

from PyQt6.QtWidgets import (
    QWidget, QVBoxLayout, QHBoxLayout, QLabel, QPushButton,
    QGroupBox, QFormLayout,
    QCheckBox, QTimeEdit, QMessageBox, QSizePolicy, QScrollArea,
)
from PyQt6.QtCore import pyqtSignal, QTimer, QTime

from controllers.campaign_controller import CampaignController
from shared.i18n import get_i18n
from shared.i18n_keys import K
from shared.lead_mode import allows_contact_forms
from ui.widgets.campaign_filter_widget import CampaignFilterWidget
from ui.widgets.settings_group import save_settings
from ui.theme import ThemeManager

logger = logging.getLogger(__name__)


def _btn_orange() -> str:
    c = ThemeManager.instance().colors
    return (
        f"background-color: {c['accent_orange']}; color: white;"
        " font-size: 14px; padding: 10px; font-weight: bold;"
    )


def _btn_grey() -> str:
    c = ThemeManager.instance().colors
    return (
        f"background-color: {c['bg_secondary']}; color: {c['text_disabled']};"
        " font-size: 14px; padding: 10px;"
    )


class ContactFormsTab(QWidget):
    """Contact form campaign tab.

    Loads companies from DB, then emits send_requested so MainWindow
    creates and starts the ContactFormSender worker.

    Pause/Resume/Stop controls are in CampaignManagerTab (Active tab).
    After Start, MainWindow navigates to Active tab automatically.

    Signals:
        send_requested(list, bool): Start ContactFormSender; bool = fast_mode.
        auto_stop_triggered(): Auto-stop time reached.
    """

    send_requested      = pyqtSignal(list, bool)
    auto_stop_triggered = pyqtSignal()

    def __init__(self, db_manager, config, profile_name: str = None):
        super().__init__()
        self.db           = db_manager
        self.config       = config
        self.i18n         = get_i18n()
        self.profile_name = profile_name

        self.campaign_controller = CampaignController(db_manager, config)

        self._companies: list = []
        self._auto_stop_emitted_today: date | None = None
        # Three independent reasons the launch controls can be off; applied
        # together by _apply_enabled() so none of them clears another.
        self._running: bool = False
        self._locked: bool = False
        self._email_only: bool = False

        self.init_ui()
        self._setup_auto_stop_timer()

    # =========================================================================
    # UI BUILD
    # =========================================================================

    def init_ui(self) -> None:
        """Build layout: Step 1 (Prepare) → Step 2 (Send), scrollable."""
        outer = QVBoxLayout()
        outer.setContentsMargins(0, 0, 0, 0)
        self.setLayout(outer)

        scroll = QScrollArea()
        scroll.setWidgetResizable(True)
        scroll.setFrameShape(QScrollArea.Shape.NoFrame)
        outer.addWidget(scroll)

        container = QWidget()
        layout = QVBoxLayout(container)
        layout.setSpacing(8)
        scroll.setWidget(container)

        layout.addWidget(self._build_step1())
        layout.addWidget(self._build_step2())
        layout.addStretch()

        self.retranslate()

    def _build_step1(self) -> QGroupBox:
        """Step 1: filter companies, view DB stats."""
        self.step1_group = QGroupBox()
        box = QVBoxLayout()
        self.step1_group.setLayout(box)

        # No WZ row: the load below takes the companies this profile already
        # e-mailed (the e-mail filter applied the WZ industries then).
        self._filter_widget = CampaignFilterWidget(show_wz=False)
        self._filter_widget.set_limit_range(10, 1000, 300)
        self._filter_widget.load_requested.connect(
            lambda _limit, _filters: self.on_load()
        )
        box.addWidget(self._filter_widget)

        self.db_stats_label = QLabel()
        self.db_stats_label.setStyleSheet("font-size: 12px;")
        self.db_stats_label.setWordWrap(True)
        box.addWidget(self.db_stats_label)

        self.refresh_db_stats()
        return self.step1_group

    def _build_step2(self) -> QGroupBox:
        """Step 2: configure send settings and launch fast send.

        Letter-date spinboxes removed — dates come from emails_sent records.
        Slow 'Send with inline-prepare' button removed — only fast send remains.
        """
        self.step2_group = QGroupBox()
        form = QFormLayout()
        self.step2_group.setLayout(form)

        # Auto-stop: checkbox + time + countdown label inline
        self.cf_auto_stop_checkbox = QCheckBox()
        self.cf_auto_stop_time_edit = QTimeEdit()
        self.cf_auto_stop_time_edit.setTime(QTime(18, 0))
        self.cf_auto_stop_time_edit.setDisplayFormat("HH:mm")
        self.cf_auto_stop_countdown_label = QLabel()
        self.cf_auto_stop_countdown_label.setStyleSheet(
            f"color: {ThemeManager.instance().color('accent_orange')}; font-size: 12px; font-weight: bold;"
        )
        self.cf_auto_stop_countdown_label.setVisible(False)
        auto_stop_row = QHBoxLayout()
        auto_stop_row.addWidget(self.cf_auto_stop_checkbox)
        auto_stop_row.addWidget(self.cf_auto_stop_time_edit)
        auto_stop_row.addWidget(self.cf_auto_stop_countdown_label)
        auto_stop_row.addStretch()
        self.cf_auto_stop_label = QLabel()
        form.addRow(self.cf_auto_stop_label, auto_stop_row)

        self.cf_auto_stop_checkbox.stateChanged.connect(self._update_cf_auto_stop_countdown)
        self.cf_auto_stop_time_edit.timeChanged.connect(self._update_cf_auto_stop_countdown)

        # Fast-send button (only mode now)
        _exp = QSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)
        self.fast_send_btn = QPushButton()
        self.fast_send_btn.clicked.connect(self._on_fast_send)
        self.fast_send_btn.setSizePolicy(_exp)
        self.fast_send_btn.setStyleSheet(_btn_orange())
        form.addRow(self.fast_send_btn)

        # Running hint
        self._running_hint = QLabel()
        self._running_hint.setStyleSheet(
            f"color: {ThemeManager.instance().color('accent_yellow')}; font-size: 12px; font-weight: bold;"
        )
        self._running_hint.setVisible(False)
        form.addRow(self._running_hint)

        return self.step2_group

    # =========================================================================
    # AUTO-STOP TIMER
    # =========================================================================

    def _setup_auto_stop_timer(self) -> None:
        # Restore persisted triggered-today date so restarts don't re-fire the stop.
        saved = self.config.settings.forms_auto_stop.triggered_date
        if saved:
            try:
                self._auto_stop_emitted_today = date.fromisoformat(saved)
            except ValueError:
                self._auto_stop_emitted_today = None

        self._auto_stop_timer = QTimer()
        self._auto_stop_timer.timeout.connect(self._check_auto_stop)
        self._auto_stop_timer.start(60_000)

    def _check_auto_stop(self) -> None:
        if not self.cf_auto_stop_checkbox.isChecked():
            return
        today = date.today()
        if self._auto_stop_emitted_today == today:
            return
        now = QTime.currentTime()
        target = self.cf_auto_stop_time_edit.time()
        if now >= target:
            self._auto_stop_emitted_today = today
            self.config.settings.forms_auto_stop.triggered_date = str(today)
            self.auto_stop_triggered.emit()
            save_settings(self, self.config, quiet=True)
        self._update_cf_auto_stop_countdown()

    def _update_cf_auto_stop_countdown(self) -> None:
        """Refresh the countdown label."""
        if not self.cf_auto_stop_checkbox.isChecked():
            self.cf_auto_stop_countdown_label.setVisible(False)
            return
        self.cf_auto_stop_countdown_label.setVisible(True)
        today = date.today()
        if self._auto_stop_emitted_today == today:
            self.cf_auto_stop_countdown_label.setText(
                self.i18n.t(K.forms.auto_stop_triggered)
            )
            return
        now = QTime.currentTime()
        target = self.cf_auto_stop_time_edit.time()
        now_mins    = now.hour() * 60 + now.minute()
        target_mins = target.hour() * 60 + target.minute()
        diff = target_mins - now_mins
        if diff <= 0:
            diff += 24 * 60
        hours, mins = divmod(diff, 60)
        if hours:
            text = self.i18n.t(K.forms.auto_stop_countdown_hm).format(hours=hours, mins=f"{mins:02d}")
        else:
            text = self.i18n.t(K.forms.auto_stop_countdown_m).format(mins=mins)
        self.cf_auto_stop_countdown_label.setText(text)

    # =========================================================================
    # LOAD
    # =========================================================================

    def on_load(self) -> None:
        """Load companies that received an email but not yet a contact form."""
        try:
            limit = self._filter_widget.get_limit()
            companies = self.campaign_controller.get_companies_for_forms_fast(
                profile_name=self.profile_name,
                limit=limit,
                test_address=self.config.settings.test_mode.test_email,
            )
            self._companies = companies
            self._filter_widget.set_loaded_text(
                self.i18n.t(K.forms.loaded_count_fast, count=len(companies))
            )
            logger.info(f"Loaded {len(companies)} companies for forms fast mode")
        except Exception as exc:
            logger.error(f"Load failed: {exc}")
            self._filter_widget.set_loaded_text(f"❌ {exc}")
        finally:
            self.refresh_db_stats()

    def refresh_db_stats(self) -> None:
        """Load and display summary statistics from the contact_forms DB table."""
        try:
            stats   = self.campaign_controller.get_contact_forms_stats(self.profile_name)
            total   = stats.get('total',   0) or 0
            ready   = stats.get('ready',   0) or 0
            no_form = stats.get('no_form', 0) or 0
            captcha = stats.get('captcha', 0) or 0
            js_only = stats.get('js_only', 0) or 0
            sent    = stats.get('sent',    0) or 0
            self.db_stats_label.setText(
                f"📊 Total: {total}   ✅ Ready: {ready}   ❌ No form: {no_form}\n"
                f"🔒 Captcha: {captcha}   ⚙️ JS-only: {js_only}   📨 Ever sent: {sent}"
            )
        except Exception as exc:
            logger.error(f"Failed to refresh DB stats: {exc}")
            self.db_stats_label.setText("📊 —")

    # =========================================================================
    # BUTTON HANDLERS
    # =========================================================================

    def _on_fast_send(self) -> None:
        """[Button: Send Ready] Fast-send contact forms for companies that received an email."""
        if not self._companies:
            logger.warning("No companies loaded for fast send")
            return
        count = len(self._companies)
        reply = QMessageBox.question(
            self,
            self.i18n.t(K.campaign.confirm_start_title),
            self.i18n.t(K.campaign.confirm_start_forms).format(count=count),
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            QMessageBox.StandardButton.No,
        )
        if reply != QMessageBox.StandardButton.Yes:
            return
        self._set_running_state()
        self.send_requested.emit(self._companies, True)

    # =========================================================================
    # STATE HELPERS
    # =========================================================================

    def _set_running_state(self) -> None:
        """Disable launch buttons and show running hint."""
        self._filter_widget.setEnabled(False)
        self._running = True
        self._apply_enabled()
        self._running_hint.setVisible(True)

    def _apply_enabled(self) -> None:
        """Enable or disable the launch controls from every reason at once.

        Three independent things can block this tab — a running worker, an
        email campaign holding the controls, and a profile in e-mail-only mode
        — and each of them used to write ``setEnabled`` on its own, so whichever
        lifted last re-enabled the button while another reason still stood.
        """
        blocked = self._running or self._locked or self._email_only
        self._filter_widget.setEnabled(not blocked)
        self.step2_group.setEnabled(not blocked)
        self.fast_send_btn.setEnabled(not blocked)
        self.fast_send_btn.setStyleSheet(_btn_grey() if blocked else _btn_orange())
        self.fast_send_btn.setToolTip(
            self.i18n.t(K.forms.locked_email_only) if self._email_only else ""
        )

    def set_lead_mode(self, mode: str) -> None:
        """Lock the whole tab when the profile does not work with websites.

        Args:
            mode: A value from :mod:`shared.lead_mode`.
        """
        self._email_only = not allows_contact_forms(mode)
        self._apply_enabled()

    # =========================================================================
    # PUBLIC SLOTS (called by MainWindow)
    # =========================================================================

    def on_worker_finished(self) -> None:
        """Reset all controls to idle state when a worker finishes or stops.

        The list goes too: its firms got their forms, so the next run starts with Load.
        """
        self._companies = []
        self._filter_widget.set_loaded_text(self.i18n.t(K.forms.not_loaded))
        self._running = False
        self._apply_enabled()
        self._running_hint.setVisible(False)
        self._restore_button_texts()
        self.refresh_db_stats()

    def update_progress(self, current: int, total: int) -> None:
        """No-op: progress is displayed in Active tab via CampaignRegistry."""

    def on_company_started(self, name: str, website: str) -> None:
        """No-op: per-company status is displayed in Active tab."""

    def update_stats(self, stats: dict) -> None:
        """No-op: stats are displayed in Active tab via CampaignRegistry."""

    def set_status(self, text: str) -> None:
        """No-op: status text is displayed in Active tab."""

    def log(self, message: str) -> None:
        """Forward message to module logger."""
        logger.info(message)

    def _restore_button_texts(self) -> None:
        """Restore button labels to their default text."""
        self.fast_send_btn.setText(
            f"⚡ {self.i18n.t(K.forms.fast_send)}"
        )

    def reset_for_profile(self) -> None:
        """Reset all dynamic state when the active profile changes."""
        self._companies = []
        self._filter_widget.set_loaded_text(
            self.i18n.t(K.forms.not_loaded)
        )
        self._running_hint.setVisible(False)
        self._restore_button_texts()

    def set_locked(self, blocked: bool) -> None:
        """Disable/enable launch controls while an email campaign is running."""
        self._locked = blocked
        self._apply_enabled()

    # Backward-compatible aliases for existing main_window.py calls
    def set_controls_running(self) -> None:
        self._set_running_state()

    def set_controls_paused(self) -> None:
        """No-op: pause is managed in Active tab."""

    def set_controls_stopped(self) -> None:
        self.on_worker_finished()

    # =========================================================================
    # RETRANSLATE
    # =========================================================================

    def retranslate(self) -> None:
        """Update all labels and button text to the current language."""
        i18n = self.i18n

        self._filter_widget.retranslate()

        self.step1_group.setTitle(i18n.t(K.forms.step1_title))
        self.step2_group.setTitle(i18n.t(K.forms.step2_title))

        self.cf_auto_stop_label.setText(i18n.t(K.sending.auto_stop))
        self._update_cf_auto_stop_countdown()

        self._running_hint.setText(
            i18n.t(K.sending.campaign_active_hint)
        )

        self._restore_button_texts()

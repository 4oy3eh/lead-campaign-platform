#!/usr/bin/env python3
"""
Settings tab – Database, Test Mode, Browser Setup, and AI Matrix configuration.

SMTP settings have been moved to the Company tab.
"""

from PyQt6.QtWidgets import (
    QWidget, QVBoxLayout, QHBoxLayout, QLabel, QPushButton,
    QGroupBox, QFormLayout, QLineEdit, QCheckBox, QComboBox,
    QMessageBox,
    QPlainTextEdit, QTabWidget, QScrollArea, QApplication,
)
from PyQt6.QtCore import QTimer, pyqtSignal
import logging
from collections.abc import Callable

from shared.campaign_settings import (
    BACKEND_SES,
    BACKEND_SMTP,
    MAIL_BACKEND,
    delivery_credentials,
)
from shared.ki_intro import DEFAULT_KI_INTRO
from shared.i18n import get_i18n
from shared.i18n_keys import K
from shared.llm.client import make_llm
from shared.playwright_setup import is_chromium_installed, PlaywrightInstallWorker
from shared.smtp_sender import normalize_bcc
from ui.widgets.async_probe import start_probe
from ui.widgets.llm_entry_table import LlmEntryTable
from ui.widgets.no_scroll_spinbox import NoScrollSpinBox
from ui.widgets.settings_group import (
    ALL_FIRMS,
    SettingsGroup,
    hint_label,
    save_button,
    save_settings,
)
from ui.theme import ThemeManager
from database.connection import Database
from workers.mailbox_probe_worker import probe_smtp

logger = logging.getLogger(__name__)


class SettingsTab(QWidget):
    """Database, test mode, browser setup and appearance settings."""

    test_mode_changed = pyqtSignal(bool, str)
    #: The PostgreSQL connection settings were saved: reconnect with them.
    database_reconnect_requested = pyqtSignal(dict)
    silent_bcc_saved = pyqtSignal(list)
    #: The global Gemini block changed. The Company tab's per-firm KI box
    #: shows the global phrase as its placeholder, so it has to hear about it.
    gemini_settings_saved = pyqtSignal()   # global monitoring addresses
    #: The app-wide reply mailbox changed. The Company tab shows it as the
    #: placeholder of its per-firm IMAP fields, and followups read the
    #: cached SMTP config, so both have to hear about it.
    reply_mailbox_saved = pyqtSignal()
    #: The delivery backend or its AWS credentials changed. MainWindow caches
    #: the send config, so it has to rebuild it before the next send.
    delivery_backend_saved = pyqtSignal()
    release_test_sends_requested = pyqtSignal(str)   # recipient address to release
    #: Cancel every follow-up still scheduled. Count, confirmation and the
    #: cancel itself are MainWindow's, like release_test_sends_requested.
    cancel_scheduled_followups_requested = pyqtSignal()

    def __init__(self, config):
        super().__init__()
        self.config = config
        self.i18n = get_i18n()
        self._profile_mgr = None   # set later via set_profile_manager()
        #: In-flight probes, held until they answer (see ui.widgets.async_probe).
        self._probes: set = set()
        #: True while the last write of the Test Mode settings failed.
        self._save_failed = False
        #: Names the background jobs running now (set by the main window).
        self._running_jobs: Callable[[], list[str]] = list
        self.init_ui()

    def set_running_jobs_check(self, running_jobs: Callable[[], list[str]]) -> None:
        """Let *running_jobs* decide whether the database may be switched now.

        Args:
            running_jobs: Returns the names of the background jobs running
                now; while it is not empty, Save and reconnect refuses.
        """
        self._running_jobs = running_jobs

    def init_ui(self):
        """Build layout: inner tab widget with Database, Test Mode, Browser, AI Matrix tabs."""
        outer = QVBoxLayout()
        outer.setContentsMargins(0, 0, 0, 0)
        self.setLayout(outer)

        self._inner_tabs = QTabWidget()
        outer.addWidget(self._inner_tabs)

        # Build each inner tab as a scrollable page
        self._inner_tabs.addTab(self._build_db_page(), "")
        self._inner_tabs.addTab(self._build_test_mode_page(), "")
        self._inner_tabs.addTab(self._build_delivery_page(), "")
        self._inner_tabs.addTab(self._build_reply_page(), "")
        self._inner_tabs.addTab(self._build_ki_page(), "")
        self._inner_tabs.addTab(self._build_browser_page(), "")
        self._inner_tabs.addTab(self._build_appearance_page(), "")

        self.retranslate()

    def _wrap_scroll(self, widget: QWidget) -> QScrollArea:
        """Wrap a widget in a frameless scroll area."""
        scroll = QScrollArea()
        scroll.setWidgetResizable(True)
        scroll.setFrameShape(QScrollArea.Shape.NoFrame)
        scroll.setWidget(widget)
        return scroll

    def _build_db_page(self) -> QWidget:
        """Database settings page."""
        page = QWidget()
        layout = QVBoxLayout(page)

        # ── DATABASE ──────────────────────────────────────────────────────────
        self.db_group = QGroupBox()
        db_layout = QVBoxLayout()
        self.db_group.setLayout(db_layout)

        # PostgreSQL container
        database = self.config.settings.database
        self.postgres_container = QWidget()
        postgres_layout = QFormLayout()
        self.postgres_container.setLayout(postgres_layout)

        self.pg_host_input = QLineEdit(database.postgres_host)
        self.pg_host_label = QLabel()
        postgres_layout.addRow(self.pg_host_label, self.pg_host_input)

        self.pg_port_input = NoScrollSpinBox()
        self.pg_port_input.setRange(1, 65535)
        self.pg_port_input.setValue(database.postgres_port)
        self.pg_port_label = QLabel()
        postgres_layout.addRow(self.pg_port_label, self.pg_port_input)

        self.pg_database_input = QLineEdit(database.postgres_database)
        self.pg_database_label = QLabel()
        postgres_layout.addRow(self.pg_database_label, self.pg_database_input)

        self.pg_user_input = QLineEdit(database.postgres_user)
        self.pg_user_label = QLabel()
        postgres_layout.addRow(self.pg_user_label, self.pg_user_input)

        self.pg_password_input = QLineEdit(database.postgres_password)
        self.pg_password_input.setEchoMode(QLineEdit.EchoMode.Password)
        self.pg_password_label = QLabel()
        postgres_layout.addRow(self.pg_password_label, self.pg_password_input)

        self.pg_plaintext_warn = QLabel()
        self.pg_plaintext_warn.setWordWrap(True)
        _c = ThemeManager.instance().colors
        self.pg_plaintext_warn.setStyleSheet(
            f"background-color: {_c['warning_bg']}; padding: 4px 8px; color: {_c['warning_text']};"
            " border-radius: 3px; font-size: 11px;"
        )
        self.pg_plaintext_warn.setVisible(bool(self.pg_password_input.text()))
        postgres_layout.addRow("", self.pg_plaintext_warn)
        self.pg_password_input.textChanged.connect(
            lambda t: self.pg_plaintext_warn.setVisible(bool(t))
        )

        db_layout.addWidget(self.postgres_container)

        db_buttons_layout = QHBoxLayout()
        self.test_db_btn = QPushButton()
        self.test_db_btn.clicked.connect(self.test_database_connection)
        db_buttons_layout.addWidget(self.test_db_btn)

        self.save_db_btn = QPushButton()
        self.save_db_btn.clicked.connect(self.save_and_reconnect_database)
        self.save_db_btn.setStyleSheet(
            f"background-color: {ThemeManager.instance().color('accent_blue')}; color: white;"
            " font-weight: bold; padding: 8px; border-radius: 4px;"
        )
        db_buttons_layout.addWidget(self.save_db_btn)
        db_layout.addLayout(db_buttons_layout)

        layout.addWidget(self.db_group)
        layout.addStretch()
        return self._wrap_scroll(page)

    def _build_test_mode_page(self) -> QWidget:
        """Test mode settings page."""
        page = QWidget()
        layout = QVBoxLayout(page)

        # ── TEST MODE ─────────────────────────────────────────────────────────
        self.test_mode_group = QGroupBox()
        test_mode_layout = QVBoxLayout()
        self.test_mode_group.setLayout(test_mode_layout)

        test_mode = self.config.settings.test_mode
        checkbox_layout = QHBoxLayout()
        self.test_mode_checkbox = QCheckBox()
        self.test_mode_checkbox.setChecked(test_mode.enabled)
        self.test_mode_checkbox.toggled.connect(self.on_test_mode_toggled)
        self.test_mode_label = QLabel()
        checkbox_layout.addWidget(self.test_mode_checkbox)
        checkbox_layout.addWidget(self.test_mode_label)
        checkbox_layout.addStretch()
        test_mode_layout.addLayout(checkbox_layout)

        test_email_layout = QFormLayout()
        self.test_email_input = QLineEdit(test_mode.test_email)
        self.test_email_label = QLabel()
        test_email_layout.addRow(self.test_email_label, self.test_email_input)
        test_mode_layout.addLayout(test_email_layout)

        self.test_mode_info = QLabel()
        self.test_mode_info.setWordWrap(True)
        _c2 = ThemeManager.instance().colors
        self.test_mode_info.setStyleSheet(
            f"background-color: {_c2['warning_bg2']}; padding: 5px 8px; color: {_c2['warning_text2']};"
            " border-radius: 3px; font-size: 11px;"
        )
        self.test_mode_info.setVisible(self.test_mode_checkbox.isChecked())
        test_mode_layout.addWidget(self.test_mode_info)

        self.test_email_input.textChanged.connect(
            lambda _text: self._auto_save_test_mode(typing=True))

        # ── RELEASE TEST SENDS ────────────────────────────────────────────────
        # Test emails are recorded like real sends, which permanently excludes
        # the companies from future campaigns. This deletes those records.
        self.release_group = QGroupBox()
        release_layout = QVBoxLayout()
        self.release_group.setLayout(release_layout)

        release_form = QFormLayout()
        self.release_email_input = QLineEdit(test_mode.test_email)
        self.release_email_label = QLabel()
        release_form.addRow(self.release_email_label, self.release_email_input)
        release_layout.addLayout(release_form)

        self.release_hint = QLabel()
        self.release_hint.setWordWrap(True)
        self.release_hint.setStyleSheet("font-size: 11px;")
        release_layout.addWidget(self.release_hint)

        self.release_btn = QPushButton()
        self.release_btn.clicked.connect(self._on_release_clicked)
        _c3 = ThemeManager.instance().colors
        self.release_btn.setStyleSheet(
            f"background-color: {_c3['warning_bg']}; color: {_c3['warning_text']};"
            " font-weight: bold; padding: 8px; border-radius: 4px;"
        )
        release_layout.addWidget(self.release_btn)

        # ── SILENT BCC (global default for every firm) ────────────────────────
        self.silent_bcc_group = QGroupBox()
        silent_bcc_layout = QVBoxLayout()
        self.silent_bcc_group.setLayout(silent_bcc_layout)

        bcc_form = QFormLayout()
        self.silent_bcc_input = QLineEdit(
            ", ".join(normalize_bcc(self.config.settings.monitoring.silent_bcc))
        )
        self.silent_bcc_label = QLabel()
        bcc_form.addRow(self.silent_bcc_label, self.silent_bcc_input)
        silent_bcc_layout.addLayout(bcc_form)

        self.silent_bcc_hint = QLabel()
        self.silent_bcc_hint.setWordWrap(True)
        self.silent_bcc_hint.setStyleSheet("font-size: 11px;")
        silent_bcc_layout.addWidget(self.silent_bcc_hint)

        self.silent_bcc_save_btn = QPushButton()
        self.silent_bcc_save_btn.clicked.connect(self._save_silent_bcc)
        silent_bcc_layout.addWidget(self.silent_bcc_save_btn)

        layout.addWidget(self.test_mode_group)
        layout.addWidget(self.release_group)
        layout.addWidget(self.silent_bcc_group)
        layout.addStretch()
        return self._wrap_scroll(page)

    def _on_release_clicked(self) -> None:
        """Ask the main window to release all sends to the entered address.

        The tab performs no DB work itself — count, confirmation and deletion
        are handled by MainWindow via ``release_test_sends_requested``.
        """
        email = self.release_email_input.text().strip()
        if not email or "@" not in email:
            QMessageBox.warning(
                self,
                self.i18n.t(K.common.warning),
                self.i18n.t(K.settings.release_invalid_email),
            )
            return
        self.release_test_sends_requested.emit(email)

    def _save_silent_bcc(self) -> None:
        """Persist the global Silent BCC list and notify the main window."""
        addresses = normalize_bcc(self.silent_bcc_input.text())
        self.config.settings.monitoring.silent_bcc = addresses
        # Reflect the cleaned list back so the user sees what was actually stored.
        self.silent_bcc_input.setText(", ".join(addresses))
        self.silent_bcc_saved.emit(addresses)
        logger.info(f"Global Silent BCC changed: {addresses or 'none'}")
        if save_settings(self, self.config):
            QMessageBox.information(
                self,
                self.i18n.t(K.common.success),
                self.i18n.t(K.settings.silent_bcc_saved),
            )

    def _build_reply_page(self) -> QWidget:
        """The app-wide reply mailbox — where every firm's answers are read.

        App-wide because that is the real setup: all profiles send through one
        relay account and every firm address is an alias forwarded into its
        mailbox. Stating it once here replaces filling the same login into ~100
        profiles by hand, which is why no profile had it and the reply check
        read nothing. A firm whose answers really do arrive somewhere else
        overrides this in its own IMAP fields on the Company tab.
        """
        page = QWidget()
        layout = QVBoxLayout(page)

        # The brake, first on the page: while it is off nothing follows up, so
        # it must be the first thing read and the first thing noticed.
        self.followup_brake_group = SettingsGroup(ALL_FIRMS)
        brake_layout = QVBoxLayout()
        self.followup_brake_group.setLayout(brake_layout)

        self.followup_send_checkbox = QCheckBox()
        self.followup_send_checkbox.setChecked(self.config.settings.followup.sending_enabled)
        self.followup_send_checkbox.toggled.connect(self._save_followup_brake)
        brake_layout.addWidget(self.followup_send_checkbox)

        self.followup_brake_hint = hint_label()
        brake_layout.addWidget(self.followup_brake_hint)

        # Next to the brake because it answers the same worry from the other
        # side: the brake keeps the queue, this throws it away - for when
        # nobody can say which firms already answered.
        self.followup_cancel_all_btn = QPushButton()
        self.followup_cancel_all_btn.clicked.connect(
            self.cancel_scheduled_followups_requested.emit
        )
        _c = ThemeManager.instance().colors
        self.followup_cancel_all_btn.setStyleSheet(
            f"background-color: {_c['warning_bg']}; color: {_c['warning_text']};"
            " font-weight: bold; padding: 8px; border-radius: 4px;"
        )
        brake_layout.addWidget(self.followup_cancel_all_btn)

        self.followup_cancel_all_hint = hint_label()
        brake_layout.addWidget(self.followup_cancel_all_hint)

        self.reply_group = SettingsGroup(ALL_FIRMS)
        reply_layout = QVBoxLayout()
        self.reply_group.setLayout(reply_layout)

        # How often the mailbox is read. This is the setting that matters most:
        # an answer that is taken off the server before any check has seen it
        # cannot be found afterwards by any means, so the interval is really
        # "how long a reply may sit unnoticed".
        mail = self.config.settings.mail
        self.reply_watch_checkbox = QCheckBox()
        self.reply_watch_checkbox.setChecked(mail.watch_enabled)
        reply_layout.addWidget(self.reply_watch_checkbox)

        watch_form = QFormLayout()
        self.reply_interval_spin = NoScrollSpinBox()
        self.reply_interval_spin.setRange(1, 240)
        self.reply_interval_spin.setValue(mail.watch_interval_minutes)
        self.reply_interval_label = QLabel()
        watch_form.addRow(self.reply_interval_label, self.reply_interval_spin)
        reply_layout.addLayout(watch_form)

        self.reply_watch_hint = hint_label()
        reply_layout.addWidget(self.reply_watch_hint)

        self.reply_mailbox_label = QLabel()
        self.reply_mailbox_label.setStyleSheet("font-weight: bold; margin-top: 10px;")
        reply_layout.addWidget(self.reply_mailbox_label)

        reply_form = QFormLayout()
        self.reply_host_input = QLineEdit(mail.imap_host)
        self.reply_host_label = QLabel()
        reply_form.addRow(self.reply_host_label, self.reply_host_input)

        self.reply_user_input = QLineEdit(mail.imap_user)
        self.reply_user_label = QLabel()
        reply_form.addRow(self.reply_user_label, self.reply_user_input)

        self.reply_pass_input = QLineEdit(mail.imap_password)
        self.reply_pass_input.setEchoMode(QLineEdit.EchoMode.Password)
        self.reply_pass_label = QLabel()
        reply_form.addRow(self.reply_pass_label, self.reply_pass_input)
        reply_layout.addLayout(reply_form)

        self.reply_hint = hint_label()
        reply_layout.addWidget(self.reply_hint)

        self.reply_save_btn = save_button()
        self.reply_save_btn.clicked.connect(self._save_reply_mailbox)
        reply_layout.addWidget(self.reply_save_btn)

        layout.addWidget(self.followup_brake_group)
        layout.addWidget(self.reply_group)
        layout.addStretch()
        return self._wrap_scroll(page)

    def _save_followup_brake(self, enabled: bool) -> None:
        """[Signal: toggled] Persist the brake at once - no Save button.

        A switch that stops every follow-up must take effect the moment it is
        clicked. Making it wait for a Save press would leave the two states
        disagreeing exactly while someone is trying to stop mail going out.
        """
        self.config.settings.followup.sending_enabled = enabled
        self._paint_followup_brake()
        logger.warning(
            "Follow-up sending switched %s by the user",
            "ON" if enabled else "OFF - nothing will follow up, scheduled ones wait",
        )
        save_settings(self, self.config)

    def _paint_followup_brake(self) -> None:
        """Colour the hint so an active brake is visible, not just readable."""
        enabled = self.followup_send_checkbox.isChecked()
        i18n = self.i18n
        self.followup_brake_hint.setText(
            i18n.t(K.settings.followup_send_hint)
            if enabled else
            i18n.t(K.settings.followup_send_off_hint)
        )
        colours = ThemeManager.instance().colors
        self.followup_brake_hint.setStyleSheet(
            f"color: {colours['text_placeholder']}; font-size: 11px;"
            if enabled else
            f"color: {colours['warning_text']}; font-size: 11px; font-weight: bold;"
        )

    def _save_reply_mailbox(self) -> None:
        """Persist the app-wide reply mailbox and notify the main window.

        Stored under ``mail``, never under ``smtp``: ``apply_profile`` mirrors
        the active profile's whole ``smtp`` section into the config, so a value
        there would be wiped by the next profile switch.
        """
        mail = self.config.settings.mail
        mail.imap_host = self.reply_host_input.text().strip()
        mail.imap_user = self.reply_user_input.text().strip()
        mail.imap_password = self.reply_pass_input.text()
        mail.watch_enabled = self.reply_watch_checkbox.isChecked()
        mail.watch_interval_minutes = self.reply_interval_spin.value()
        self.reply_host_input.setText(mail.imap_host)
        self.reply_user_input.setText(mail.imap_user)
        self.reply_mailbox_saved.emit()
        watch = f"every {mail.watch_interval_minutes} min" if mail.watch_enabled else "off"
        logger.info(
            f"Reply settings changed: watch {watch}, mailbox "
            f"{mail.imap_user or 'the SMTP login'} on {mail.imap_host or 'the SMTP host'}"
        )
        if save_settings(self, self.config):
            QMessageBox.information(
                self,
                self.i18n.t(K.common.success),
                self.i18n.t(K.settings.reply_saved),
            )

    def _build_delivery_page(self) -> QWidget:
        """How outgoing mail leaves the app — SMTP, or the Amazon SES API.

        App-wide with no per-firm override, and that is the point: an AWS key
        authorises the whole account rather than one mailbox, so every profile
        shares one set of credentials and one switch moves them all together.

        This does NOT replace the firms' own SMTP fields on the Company tab.
        Under SES those stop being used for sending but keep being the reply
        mailbox (``shared.reply_mailbox``, rung 3), which is why the hint says
        so and why the Company tab's "Test SMTP" button still probes them.
        """
        page = QWidget()
        layout = QVBoxLayout(page)

        self.delivery_group = SettingsGroup(ALL_FIRMS)
        delivery_layout = QVBoxLayout()
        self.delivery_group.setLayout(delivery_layout)

        backend_form = QFormLayout()
        self.delivery_backend_combo = QComboBox()
        # The stored value rides in userData so the visible labels can be
        # translated without changing what lands in config.json.
        self.delivery_backend_combo.addItem("", BACKEND_SMTP)
        self.delivery_backend_combo.addItem("", BACKEND_SES)
        stored = MAIL_BACKEND.resolve(config=self.config.settings)
        self.delivery_backend_combo.setCurrentIndex(
            max(self.delivery_backend_combo.findData(stored), 0)
        )
        self.delivery_backend_label = QLabel()
        backend_form.addRow(self.delivery_backend_label, self.delivery_backend_combo)
        delivery_layout.addLayout(backend_form)

        self.delivery_backend_hint = hint_label()
        self.delivery_backend_hint.setWordWrap(True)
        delivery_layout.addWidget(self.delivery_backend_hint)

        # Connected only after the initial index is in place, so building the
        # page does not look like the user flipping the switch.
        self.delivery_backend_combo.currentIndexChanged.connect(
            self._save_delivery_backend
        )

        self.delivery_aws_label = QLabel()
        self.delivery_aws_label.setStyleSheet("font-weight: bold; margin-top: 10px;")
        delivery_layout.addWidget(self.delivery_aws_label)

        aws_form = QFormLayout()
        stored_creds = delivery_credentials(self.config)

        self.aws_region_input = QLineEdit(stored_creds["aws_region"])
        self.aws_region_label = QLabel()
        aws_form.addRow(self.aws_region_label, self.aws_region_input)

        self.aws_key_input = QLineEdit(stored_creds["aws_access_key_id"])
        self.aws_key_label = QLabel()
        aws_form.addRow(self.aws_key_label, self.aws_key_input)

        self.aws_secret_input = QLineEdit(stored_creds["aws_secret_access_key"])
        self.aws_secret_input.setEchoMode(QLineEdit.EchoMode.Password)
        self.aws_secret_label = QLabel()
        aws_form.addRow(self.aws_secret_label, self.aws_secret_input)

        self.aws_confset_input = QLineEdit(stored_creds["aws_configuration_set"])
        self.aws_confset_label = QLabel()
        aws_form.addRow(self.aws_confset_label, self.aws_confset_input)
        delivery_layout.addLayout(aws_form)

        self.delivery_aws_hint = hint_label()
        self.delivery_aws_hint.setWordWrap(True)
        delivery_layout.addWidget(self.delivery_aws_hint)

        button_row = QHBoxLayout()
        self.delivery_save_btn = save_button()
        self.delivery_save_btn.clicked.connect(self._save_delivery_credentials)
        button_row.addWidget(self.delivery_save_btn)
        self.test_ses_btn = QPushButton()
        self.test_ses_btn.clicked.connect(self._test_ses)
        button_row.addWidget(self.test_ses_btn)
        button_row.addStretch()
        delivery_layout.addLayout(button_row)

        layout.addWidget(self.delivery_group)
        layout.addStretch()
        return self._wrap_scroll(page)

    def _save_delivery_backend(self, index: int) -> None:
        """[Signal: currentIndexChanged] Persist the backend at once.

        No Save button, for the same reason as the follow-up brake: a switch
        that redirects every outgoing mail must take effect when it is
        clicked, not when someone remembers to confirm it. Leaving the two
        states disagreeing is exactly how a campaign goes out over the
        transport the user thought they had just turned off.
        """
        backend = self.delivery_backend_combo.itemData(index) or BACKEND_SMTP
        self.config.settings.delivery.backend = backend
        self._paint_delivery_backend()
        self.delivery_backend_saved.emit()
        logger.warning("Delivery backend switched to %s by the user", backend)
        save_settings(self, self.config)

    def _save_delivery_credentials(self) -> None:
        """Persist the AWS credentials and notify the main window.

        Stored under ``delivery``, never under ``smtp``: ``apply_profile``
        mirrors the active profile's whole ``smtp`` section into the config, so
        a value there would be wiped by the next profile switch.
        """
        delivery = self.config.settings.delivery
        delivery.aws_region = self.aws_region_input.text().strip()
        delivery.aws_access_key_id = self.aws_key_input.text().strip()
        delivery.aws_secret_access_key = self.aws_secret_input.text().strip()
        delivery.aws_configuration_set = self.aws_confset_input.text().strip()

        # Write the cleaned values back so the user sees what was stored.
        self.aws_region_input.setText(delivery.aws_region)
        self.aws_key_input.setText(delivery.aws_access_key_id)
        self.aws_secret_input.setText(delivery.aws_secret_access_key)
        self.aws_confset_input.setText(delivery.aws_configuration_set)

        self.delivery_backend_saved.emit()
        key_id = delivery.aws_access_key_id
        logger.info(
            f"Amazon SES credentials changed: region {delivery.aws_region or '(none)'}, "
            f"key {key_id[:4] + '...' if key_id else '(none)'}, "
            f"configuration set {delivery.aws_configuration_set or '(none)'}"
        )
        if save_settings(self, self.config):
            QMessageBox.information(
                self,
                self.i18n.t(K.common.success),
                self.i18n.t(K.settings.delivery_saved),
            )

    def _paint_delivery_backend(self) -> None:
        """Colour the hint so an active SES backend is visible, not just read."""
        i18n = self.i18n
        is_ses = self.delivery_backend_combo.currentData() == BACKEND_SES
        self.delivery_backend_hint.setText(
            i18n.t(K.settings.delivery_ses_hint)
            if is_ses else
            i18n.t(K.settings.delivery_smtp_hint)
        )
        colours = ThemeManager.instance().colors
        self.delivery_backend_hint.setStyleSheet(
            f"color: {colours['warning_text']}; font-size: 11px; font-weight: bold;"
            if is_ses else
            f"color: {colours['text_placeholder']}; font-size: 11px;"
        )

    def _ses_probe_config(self) -> dict:
        """The send config the SES probe runs against.

        ``from_email`` comes from the global ``smtp`` mirror, which
        ``apply_profile`` fills from the active profile — so the probe checks
        the identity of the profile the user is actually looking at, which is
        the question that matters with 86 sender domains.
        """
        return {
            "backend": BACKEND_SES,
            "from_email": self._active_from_email(),
            "aws_region": self.aws_region_input.text().strip(),
            "aws_access_key_id": self.aws_key_input.text().strip(),
            "aws_secret_access_key": self.aws_secret_input.text().strip(),
            "aws_configuration_set": self.aws_confset_input.text().strip(),
        }

    def _test_ses(self) -> None:
        """[Button: Test SES] Ask SES whether this profile could send.

        Checks what actually decides the outcome: is the account allowed to
        send, is the active profile's sender a verified identity, and does the
        sandbox still restrict who may receive. Nothing is sent.
        """
        # Snapshot before queueing: the user may keep typing while it runs.
        config = self._ses_probe_config()
        recipient = None
        test_mode = self.config.settings.test_mode
        if test_mode.enabled:
            recipient = test_mode.test_email.strip() or None
        sender = config["from_email"]
        start_probe(
            self,
            self.test_ses_btn,
            lambda: probe_smtp(config, recipient),
            lambda result: self._show_ses_result(result, sender),
            self._probes,
        )

    def _show_ses_result(self, result, sender: str) -> None:
        """[AsyncRunner] Report what the Amazon SES probe found."""
        i18n = self.i18n
        if result.ok:
            QMessageBox.information(
                self,
                i18n.t(K.common.success),
                i18n.t(K.settings.ses_test_ok).format(
                           sender=sender or "?"),
            )
            return
        # A refused sender is the expected answer while the 86 domains are
        # still being verified, so it is a warning rather than an error.
        if result.sender_rejected:
            QMessageBox.warning(
                self, i18n.t(K.common.warning), result.error
            )
            return
        QMessageBox.critical(
            self,
            i18n.t(K.common.error),
            f"{i18n.t(K.settings.connection_failed)}:"
            f"\n\n{result.error}",
        )

    def _build_ki_page(self) -> QWidget:
        """Gemini settings — the app-wide half of the KI-Text feature.

        Moved here from the Company tab, where it was the one global block on
        an otherwise per-firm page and read as a per-firm setting. A firm's own
        override of the opening phrase stays on the Company tab, next to the
        rest of that firm's settings.
        """
        page = QWidget()
        layout = QVBoxLayout(page)

        # ── API keys, model, opening phrase ──────────────────────────────
        self.gemini_group = SettingsGroup(ALL_FIRMS)
        gemini_layout = QVBoxLayout()
        self.gemini_group.setLayout(gemini_layout)

        # The ordered AI entry list (provider, key, model); its status column
        # shows what the running list is doing with each saved entry.
        self.llm_table = LlmEntryTable(
            lambda: make_llm(self.config.settings).entries.statuses())
        gemini_layout.addWidget(self.llm_table)
        self._llm_status_timer = QTimer(self)
        self._llm_status_timer.timeout.connect(self.llm_table.refresh_status)
        self._llm_status_timer.start(5000)

        intro_row = QHBoxLayout()
        self.gemini_intro_label = QLabel()
        self.gemini_intro_input = QLineEdit()
        self.gemini_intro_reset_btn = QPushButton()
        self.gemini_intro_reset_btn.clicked.connect(
            lambda: self.gemini_intro_input.setText(DEFAULT_KI_INTRO)
        )
        intro_row.addWidget(self.gemini_intro_label)
        intro_row.addWidget(self.gemini_intro_input, 1)
        intro_row.addWidget(self.gemini_intro_reset_btn)
        gemini_layout.addLayout(intro_row)

        self.gemini_intro_hint = hint_label()
        gemini_layout.addWidget(self.gemini_intro_hint)

        # The privacy filter (shared/llm/pii.py): on by default.
        self.privacy_filter_checkbox = QCheckBox()
        gemini_layout.addWidget(self.privacy_filter_checkbox)
        self.privacy_filter_info = hint_label()
        gemini_layout.addWidget(self.privacy_filter_info)

        action_row = QHBoxLayout()
        action_row.addStretch()
        self.save_gemini_btn = save_button()
        self.save_gemini_btn.clicked.connect(self._save_gemini_settings)
        action_row.addWidget(self.save_gemini_btn)
        gemini_layout.addLayout(action_row)

        layout.addWidget(self.gemini_group)

        # ── Night batch ──────────────────────────────────────────────────
        # These drive the unattended enrichment run and had no UI at all;
        # changing them meant editing config.json by hand.
        self.batch_group = SettingsGroup(ALL_FIRMS)
        batch_form = QFormLayout()
        self.batch_group.setLayout(batch_form)

        self.batch_hint = hint_label()
        batch_form.addRow(self.batch_hint)

        self.batch_limit_input = NoScrollSpinBox()
        self.batch_limit_input.setRange(1, 1_000_000)
        self.batch_limit_label = QLabel()
        batch_form.addRow(self.batch_limit_label, self.batch_limit_input)

        self.batch_workers_input = NoScrollSpinBox()
        self.batch_workers_input.setRange(1, 64)
        self.batch_workers_label = QLabel()
        batch_form.addRow(self.batch_workers_label, self.batch_workers_input)

        self.batch_rpm_input = NoScrollSpinBox()
        self.batch_rpm_input.setRange(0, 10_000)
        self.batch_rpm_label = QLabel()
        batch_form.addRow(self.batch_rpm_label, self.batch_rpm_input)

        self.recheck_days_input = NoScrollSpinBox()
        self.recheck_days_input.setRange(1, 3650)
        self.recheck_days_label = QLabel()
        batch_form.addRow(self.recheck_days_label, self.recheck_days_input)

        batch_btn_row = QHBoxLayout()
        batch_btn_row.addStretch()
        self.save_batch_btn = save_button()
        self.save_batch_btn.clicked.connect(self._save_batch_settings)
        batch_btn_row.addWidget(self.save_batch_btn)
        batch_form.addRow("", batch_btn_row)

        layout.addWidget(self.batch_group)
        layout.addStretch()

        self._load_gemini_settings()
        return self._wrap_scroll(page)

    # =========================================================================
    # GEMINI (app-wide)
    # =========================================================================

    def _load_gemini_settings(self) -> None:
        """Fill the AI entry table, the opening phrase, the privacy filter and the batch settings."""
        self.llm_table.load(self.config.settings.llm.entries)
        self.privacy_filter_checkbox.setChecked(self.config.settings.llm.privacy_filter)
        gemini = self.config.settings.gemini
        self.gemini_intro_input.setText(gemini.intro_phrase)
        self.batch_limit_input.setValue(gemini.batch_limit)
        self.batch_workers_input.setValue(gemini.parallel_workers)
        self.batch_rpm_input.setValue(gemini.requests_per_minute)
        self.recheck_days_input.setValue(self.config.settings.enrichment.recheck_days)

    def _save_gemini_settings(self) -> None:
        """Persist the AI entry list, the opening phrase and the privacy filter switch.

        A row without key or model, or a repeated entry, is selected and
        named instead; nothing is saved then.
        """
        problem = self.llm_table.problem()
        if problem is not None:
            row, text = problem
            self.llm_table.select(row)
            QMessageBox.warning(self, self.i18n.t(K.settings.llm_group), text)
            return
        self.config.settings.llm.entries = self.llm_table.entries()
        self.config.settings.llm.privacy_filter = self.privacy_filter_checkbox.isChecked()
        gemini = self.config.settings.gemini
        # An emptied field means "back to the built-in phrase", not "no
        # opening at all" - the prompt always needs something to start with.
        gemini.intro_phrase = self.gemini_intro_input.text().strip() or DEFAULT_KI_INTRO
        self.gemini_intro_input.setText(gemini.intro_phrase)
        self.gemini_settings_saved.emit()
        saved = save_settings(self, self.config)
        self.llm_table.refresh_status()
        if saved:
            QMessageBox.information(
                self, self.i18n.t(K.common.success),
                f"✅ {self.i18n.t(K.settings.settings_saved)}"
            )

    def _save_batch_settings(self) -> None:
        """Persist the unattended enrichment run's knobs."""
        gemini = self.config.settings.gemini
        gemini.batch_limit = self.batch_limit_input.value()
        gemini.parallel_workers = self.batch_workers_input.value()
        gemini.requests_per_minute = self.batch_rpm_input.value()
        self.config.settings.enrichment.recheck_days = self.recheck_days_input.value()
        if save_settings(self, self.config):
            QMessageBox.information(
                self, self.i18n.t(K.common.success),
                f"✅ {self.i18n.t(K.settings.settings_saved)}"
            )

    def _build_browser_page(self) -> QWidget:
        """Browser / Playwright setup page."""
        page = QWidget()
        layout = QVBoxLayout(page)

        # ── BROWSER SETUP (Playwright) ─────────────────────────────────────────
        self.browser_group = QGroupBox()
        browser_layout = QVBoxLayout()
        self.browser_group.setLayout(browser_layout)

        status_row = QHBoxLayout()
        self.browser_status_label = QLabel()
        self.browser_status_value = QLabel()
        status_row.addWidget(self.browser_status_label)
        status_row.addWidget(self.browser_status_value)
        status_row.addStretch()
        browser_layout.addLayout(status_row)

        self.browser_desc_label = QLabel()
        self.browser_desc_label.setWordWrap(True)
        self.browser_desc_label.setStyleSheet("color: gray; font-size: 11px;")
        browser_layout.addWidget(self.browser_desc_label)

        btn_row = QHBoxLayout()
        self.browser_install_btn = QPushButton()
        self.browser_install_btn.setFixedWidth(240)
        self.browser_install_btn.clicked.connect(self._install_playwright)
        btn_row.addWidget(self.browser_install_btn)
        btn_row.addStretch()
        browser_layout.addLayout(btn_row)

        self.browser_output = QPlainTextEdit()
        self.browser_output.setReadOnly(True)
        self.browser_output.setFixedHeight(100)
        self.browser_output.setVisible(False)
        browser_layout.addWidget(self.browser_output)

        self._playwright_worker: PlaywrightInstallWorker | None = None
        self._update_browser_status()

        layout.addWidget(self.browser_group)
        layout.addStretch()
        return self._wrap_scroll(page)

    def set_profile_manager(self, manager) -> None:
        """Wire the profile manager, used to read the active sender.

        Args:
            manager: ProfileManager instance.
        """
        self._profile_mgr = manager

    def _active_from_email(self) -> str:
        """The From address of the profile currently selected.

        Read from the profile itself, never from ``config["smtp"]``. That
        section is a MIRROR that ``ProfileManager.apply_profile`` rewrites on a
        profile switch, so after a start with no switch it holds whatever the
        last session left — on the customer's machine an empty From address and
        a stale host, which made "Test SES" report that the profile had no
        sender at all while the profile plainly did.

        Returns:
            The address, or ``''`` when there is genuinely none.
        """
        manager = self._profile_mgr
        if manager is not None:
            try:
                data = manager.load_profile(manager.get_active_profile())
                address = str((data.get("smtp") or {}).get("from_email") or "")
                if address.strip():
                    return address.strip()
            except Exception as exc:
                logger.warning(f"Could not read the active profile's sender: {exc}")
        return self.config.settings.smtp.from_email.strip()

    # =========================================================================
    # LOCK / UNLOCK
    # =========================================================================

    def set_locked(self, blocked: bool):
        self.db_group.setEnabled(not blocked)
        self.test_mode_group.setEnabled(not blocked)
        self.release_group.setEnabled(not blocked)
        self.silent_bcc_group.setEnabled(not blocked)
        self.browser_group.setEnabled(not blocked)

    # =========================================================================
    # TRANSLATIONS
    # =========================================================================

    def _build_appearance_page(self) -> QWidget:
        """Appearance settings page (color theme selector)."""
        page = QWidget()
        layout = QVBoxLayout(page)

        self._appearance_group = QGroupBox()
        group_layout = QFormLayout()
        self._appearance_group.setLayout(group_layout)

        self._theme_label = QLabel()
        self._theme_combo = QComboBox()
        self._theme_combo.addItem("", "dark")
        self._theme_combo.addItem("", "light")

        # Set current selection from config
        idx = self._theme_combo.findData(self.config.settings.ui.theme)
        if idx >= 0:
            self._theme_combo.setCurrentIndex(idx)

        self._theme_combo.currentIndexChanged.connect(self._on_theme_changed)
        group_layout.addRow(self._theme_label, self._theme_combo)

        layout.addWidget(self._appearance_group)
        layout.addStretch()
        return self._wrap_scroll(page)

    def _on_theme_changed(self, _index: int) -> None:
        """Apply selected theme immediately and persist to config."""
        theme_name = self._theme_combo.currentData()
        if not theme_name:
            return
        app = QApplication.instance()
        ThemeManager.instance().apply(theme_name, app)
        self.config.settings.ui.theme = theme_name
        save_settings(self, self.config)

    def retranslate(self):
        i18n = self.i18n

        # Inner tab labels
        self._inner_tabs.setTabText(0, f"🗄️ {i18n.t(K.settings.tab_database)}")
        self._inner_tabs.setTabText(1, f"🧪 {i18n.t(K.settings.tab_test_mode)}")
        self._inner_tabs.setTabText(2, f"📤 {i18n.t(K.settings.tab_delivery)}")
        self._inner_tabs.setTabText(3, f"📬 {i18n.t(K.settings.tab_reply)}")
        self._inner_tabs.setTabText(4, f"🤖 {i18n.t(K.settings.tab_ki)}")
        self._inner_tabs.setTabText(5, f"🌐 {i18n.t(K.settings.tab_browser)}")
        self._inner_tabs.setTabText(6, f"🎨 {i18n.t(K.settings.tab_appearance)}")

        # The follow-up brake, app-wide
        self.followup_brake_group.retitle(
            f"🛑 {i18n.t(K.settings.followup_send_group)}"
        )
        self.followup_send_checkbox.setText(
            i18n.t(K.settings.followup_send_enabled)
        )
        self._paint_followup_brake()
        self.followup_cancel_all_btn.setText(
            f"🗑 {i18n.t(K.settings.followup_cancel_all_btn)}"
        )
        self.followup_cancel_all_hint.setText(
            i18n.t(K.settings.followup_cancel_all_hint)
        )

        # Reply mailbox, app-wide
        self.reply_group.retitle(f"📬 {i18n.t(K.settings.reply_group)}")
        self.reply_watch_checkbox.setText(
            i18n.t(K.settings.reply_watch_enabled)
        )
        self.reply_interval_label.setText(
            f"{i18n.t(K.settings.reply_watch_interval)}:"
        )
        self.reply_watch_hint.setText(i18n.t(K.settings.reply_watch_hint))
        self.reply_mailbox_label.setText(
            i18n.t(K.settings.reply_mailbox_section)
        )
        self.reply_host_label.setText(f"{i18n.t(K.settings.imap_host)}:")
        self.reply_user_label.setText(f"{i18n.t(K.settings.imap_user)}:")
        self.reply_pass_label.setText(f"{i18n.t(K.settings.imap_password)}:")
        self.reply_host_input.setPlaceholderText(
            i18n.t(K.settings.reply_host_ph)
        )
        self.reply_user_input.setPlaceholderText(
            i18n.t(K.settings.reply_user_ph)
        )
        self.reply_hint.setText(i18n.t(K.settings.reply_hint))
        self.reply_save_btn.setText(f"💾 {i18n.t(K.common.save)}")

        # Delivery backend, app-wide
        self.delivery_group.retitle(
            f"📤 {i18n.t(K.settings.delivery_group)}"
        )
        self.delivery_backend_label.setText(
            f"{i18n.t(K.settings.delivery_backend)}:"
        )
        self.delivery_backend_combo.setItemText(
            0, i18n.t(K.settings.delivery_backend_smtp)
        )
        self.delivery_backend_combo.setItemText(
            1, i18n.t(K.settings.delivery_backend_ses)
        )
        self.delivery_aws_label.setText(
            i18n.t(K.settings.aws_credentials_section)
        )
        self.aws_region_label.setText(
            f"{i18n.t(K.settings.aws_region)}:"
        )
        self.aws_key_label.setText(
            f"{i18n.t(K.settings.aws_access_key_id)}:"
        )
        self.aws_secret_label.setText(
            f"{i18n.t(K.settings.aws_secret_access_key)}:"
        )
        self.aws_confset_label.setText(
            f"{i18n.t(K.settings.aws_configuration_set)}:"
        )
        self.aws_region_input.setPlaceholderText(
            i18n.t(K.settings.aws_region_ph)
        )
        self.aws_confset_input.setPlaceholderText(
            i18n.t(K.settings.aws_configuration_set_ph)
        )
        self.delivery_aws_hint.setText(i18n.t(K.settings.aws_credentials_hint))
        self.delivery_save_btn.setText(f"💾 {i18n.t(K.common.save)}")
        self.test_ses_btn.setText(f"🔌 {i18n.t(K.settings.test_ses)}")
        # Writes the backend hint and its colour, so it must run after the
        # labels above and whenever the language changes.
        self._paint_delivery_backend()

        # Gemini, app-wide
        self.gemini_group.retitle(f"🤖 {i18n.t(K.settings.llm_group)}")
        self.llm_table.retranslate()
        self.gemini_intro_label.setText(
            f"{i18n.t(K.company.ki_intro_label)}:"
        )
        self.gemini_intro_input.setPlaceholderText(
            i18n.t(K.company.ki_intro_ph)
        )
        self.gemini_intro_reset_btn.setText(
            i18n.t(K.company.ki_intro_reset)
        )
        self.gemini_intro_hint.setText(
            i18n.t(K.company.ki_intro_hint).replace('{default}', DEFAULT_KI_INTRO)
        )
        self.privacy_filter_checkbox.setText(i18n.t(K.settings.privacy_filter_label))
        self.privacy_filter_info.setText(i18n.t(K.settings.privacy_filter_info))
        self.save_gemini_btn.setText(f"💾 {i18n.t(K.common.save)}")

        # Night batch
        self.batch_group.retitle(
            f"🌙 {i18n.t(K.settings.batch_group)}"
        )
        self.batch_hint.setText(
            i18n.t(K.settings.batch_hint)
        )
        self.batch_limit_label.setText(
            f"{i18n.t(K.settings.batch_limit)}:")
        self.batch_workers_label.setText(
            f"{i18n.t(K.settings.batch_workers)}:")
        self.batch_rpm_label.setText(
            f"{i18n.t(K.settings.batch_rpm)}:")
        self.recheck_days_label.setText(
            f"{i18n.t(K.settings.recheck_days)}:")
        self.save_batch_btn.setText(f"💾 {i18n.t(K.common.save)}")

        # Database
        self.db_group.setTitle(f"🗄️ {i18n.t(K.settings.database_settings)}")
        self.pg_host_label.setText(f"{i18n.t(K.settings.smtp_host)}:")
        self.pg_port_label.setText(f"{i18n.t(K.settings.smtp_port)}:")
        self.pg_database_label.setText(f"{i18n.t(K.settings.database_name)}:")
        self.pg_user_label.setText(f"{i18n.t(K.settings.database_user)}:")
        self.pg_password_label.setText(f"{i18n.t(K.settings.database_password)}:")
        self.pg_plaintext_warn.setText(
            i18n.t(K.settings.plaintext_credentials_warn)
        )
        self.test_db_btn.setText(f"🔍 {i18n.t(K.settings.test_connection)}")
        self.save_db_btn.setText(f"💾 {i18n.t(K.settings.save_and_reconnect)}")

        # Test mode
        self.test_mode_group.setTitle(f"🧪 {i18n.t(K.settings.test_mode)}")
        self.test_mode_label.setText(i18n.t(K.settings.test_mode_enabled))
        self.test_email_label.setText(f"{i18n.t(K.settings.test_email)}:")
        self._update_test_mode_info()

        # Release test sends
        self.release_group.setTitle(
            f"🧹 {i18n.t(K.settings.release_group)}"
        )
        self.release_email_label.setText(
            f"{i18n.t(K.settings.release_email_label)}:"
        )
        self.release_email_input.setPlaceholderText(
            i18n.t(K.settings.release_email_ph)
        )
        self.release_hint.setText(
            i18n.t(K.settings.release_hint)
        )
        self.release_btn.setText(
            f"🧹 {i18n.t(K.settings.release_btn)}"
        )

        # Silent BCC (global)
        self.silent_bcc_group.setTitle(
            f"📬 {i18n.t(K.settings.silent_bcc_group)}"
        )
        self.silent_bcc_label.setText(
            f"{i18n.t(K.settings.silent_bcc_label)}:"
        )
        self.silent_bcc_input.setPlaceholderText(
            i18n.t(K.settings.silent_bcc_ph)
        )
        self.silent_bcc_input.setToolTip(
            i18n.t(K.settings.silent_bcc_tip)
        )
        self.silent_bcc_hint.setText(
            i18n.t(K.settings.silent_bcc_hint)
        )
        self.silent_bcc_save_btn.setText(f"💾 {i18n.t(K.common.save)}")

        # Browser
        self.browser_group.setTitle(f"🌐 {i18n.t(K.settings.browser_setup)}")
        self.browser_status_label.setText(f"{i18n.t(K.settings.browser_status_label)}")
        self.browser_desc_label.setText(i18n.t(K.settings.browser_description))
        self._update_browser_status()

        # Appearance
        self._appearance_group.setTitle(f"🎨 {i18n.t(K.settings.appearance)}")
        self._theme_label.setText(i18n.t(K.settings.color_theme) + ":")
        self._theme_combo.setItemText(0, i18n.t(K.settings.theme_dark))
        self._theme_combo.setItemText(1, i18n.t(K.settings.theme_light))

    # =========================================================================
    # DB
    # =========================================================================

    def _pg_form_config(self) -> dict:
        """Return the PostgreSQL connection settings currently in the form."""
        return {
            "host": self.pg_host_input.text(),
            "port": self.pg_port_input.value(),
            "database": self.pg_database_input.text(),
            "user": self.pg_user_input.text(),
            "password": self.pg_password_input.text(),
        }

    def test_database_connection(self):
        i18n = self.i18n
        try:
            ok, err = Database.probe(self._pg_form_config())
            if ok:
                QMessageBox.information(
                    self, i18n.t(K.common.success),
                    f"✅ {i18n.t(K.settings.postgres_connection_success)}"
                )
            else:
                raise RuntimeError(err)
            logger.info("✅ Database connection test successful")
        except Exception as e:
            logger.error(f"❌ Database connection test failed: {e}")
            QMessageBox.critical(
                self, i18n.t(K.common.error),
                f"❌ {i18n.t(K.settings.connection_failed)}:\n\n{str(e)}"
            )

    def save_and_reconnect_database(self) -> None:
        """Save the PostgreSQL settings and reconnect, unless a background job runs.

        A running job works on the database it started with, so nothing is
        saved and nothing reconnects while one runs.
        """
        running = self._running_jobs()
        if running:
            logger.info(f"Database switch refused, running: {', '.join(running)}")
            QMessageBox.warning(self, self.i18n.t(K.common.warning),
                                self.i18n.t(K.settings.db_switch_blocked))
            return
        db_config = self._pg_form_config()
        database = self.config.settings.database
        database.postgres_host = db_config["host"]
        database.postgres_port = db_config["port"]
        database.postgres_database = db_config["database"]
        database.postgres_user = db_config["user"]
        database.postgres_password = db_config["password"]
        # Saved first: the WZ service reads the connection from the file.
        saved = save_settings(self, self.config)
        self.database_reconnect_requested.emit(db_config)
        if saved:
            QMessageBox.information(
                self, self.i18n.t(K.common.success),
                f"✅ {self.i18n.t(K.settings.database_saved)}"
            )

    # =========================================================================
    # TEST MODE
    # =========================================================================

    def on_test_mode_toggled(self):
        self._update_test_mode_info()
        self._auto_save_test_mode()

    def _update_test_mode_info(self) -> None:
        """Show or hide the test-mode badge based on the checkbox state."""
        enabled = self.test_mode_checkbox.isChecked()
        self.test_mode_info.setVisible(enabled)
        if enabled:
            email = self.test_email_input.text() or "—"
            self.test_mode_info.setText(
                self.i18n.t(K.settings.test_mode_info).format(email=email)
            )

    def _auto_save_test_mode(self, typing: bool = False) -> None:
        """Persist test-mode settings whenever a value changes.

        Args:
            typing: True for every letter typed into the address. A failed save
                is then shown once, not per letter.
        """
        test_mode = self.config.settings.test_mode
        test_mode.enabled = self.test_mode_checkbox.isChecked()
        test_mode.test_email = self.test_email_input.text()
        self.test_mode_changed.emit(test_mode.enabled, test_mode.test_email)
        already_shown = typing and self._save_failed
        self._save_failed = not save_settings(self, self.config, quiet=already_shown)

    # =========================================================================
    # BROWSER SETUP
    # =========================================================================

    def _update_browser_status(self) -> None:
        """Refresh the Chromium status label and button state."""
        i18n = self.i18n
        installed = is_chromium_installed()
        if installed:
            self.browser_status_value.setText(i18n.t(K.settings.browser_installed))
            self.browser_status_value.setStyleSheet("color: green; font-weight: bold;")
            self.browser_install_btn.setEnabled(False)
            self.browser_install_btn.setText(i18n.t(K.settings.browser_installed))
        else:
            self.browser_status_value.setText(i18n.t(K.settings.browser_not_installed))
            self.browser_status_value.setStyleSheet("color: red; font-weight: bold;")
            self.browser_install_btn.setEnabled(True)
            self.browser_install_btn.setText(i18n.t(K.settings.browser_install_btn))

    def _install_playwright(self) -> None:
        """Start background Chromium installation."""
        i18n = self.i18n
        self.browser_install_btn.setEnabled(False)
        self.browser_install_btn.setText(i18n.t(K.settings.browser_installing))
        self.browser_output.clear()
        self.browser_output.setVisible(True)

        self._playwright_worker = PlaywrightInstallWorker(self)
        self._playwright_worker.output_line.connect(self._on_install_line)
        self._playwright_worker.finished_ok.connect(self._on_install_ok)
        self._playwright_worker.finished_err.connect(self._on_install_err)
        self._playwright_worker.start()

    def _on_install_line(self, line: str) -> None:
        self.browser_output.appendPlainText(line)

    def _on_install_ok(self) -> None:
        i18n = self.i18n
        self.browser_output.appendPlainText(i18n.t(K.settings.browser_install_ok))
        self._update_browser_status()
        logger.info("✅ Playwright Chromium install finished")

    def _on_install_err(self, error: str) -> None:
        i18n = self.i18n
        msg = i18n.t(K.settings.browser_install_fail, error=error)
        self.browser_output.appendPlainText(msg)
        self.browser_install_btn.setEnabled(True)
        self.browser_install_btn.setText(i18n.t(K.settings.browser_install_btn))
        logger.error(f"❌ Playwright install failed: {error}")


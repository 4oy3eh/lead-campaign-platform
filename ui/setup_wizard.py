#!/usr/bin/env python3
"""
Setup Wizard - First Run Configuration.

Guides the user through initial setup: test mode, SMTP, campaign settings,
and database configuration. Field names match the config.json structure.
"""

import smtplib
import ssl

from PyQt6.QtWidgets import (
    QCheckBox,
    QFormLayout,
    QGroupBox,
    QLabel,
    QLineEdit,
    QMessageBox,
    QPushButton,
    QVBoxLayout,
    QWizard,
    QWizardPage,
)

from shared.i18n import tr
from shared.i18n_keys import K
from ui.widgets.no_scroll_spinbox import NoScrollSpinBox
from ui.widgets.settings_group import save_settings
from ui.theme import ThemeManager


class WelcomePage(QWizardPage):
    """Welcome page describing what the wizard will configure."""

    def __init__(self):
        super().__init__()
        self.setTitle(tr(K.wizard.welcome_title))

        layout = QVBoxLayout()

        label = QLabel(tr(K.wizard.welcome_text))
        label.setWordWrap(True)
        layout.addWidget(label)

        layout.addStretch()
        self.setLayout(layout)


class TestModeConfigPage(QWizardPage):
    """Test mode configuration page. Shown first so users can safely test campaigns."""

    def __init__(self):
        super().__init__()
        self.setTitle(tr(K.wizard.testmode_title))
        self.setSubTitle(tr(K.wizard.testmode_subtitle))

        layout = QVBoxLayout()

        # Warning box
        warning = QLabel(tr(K.wizard.testmode_warning))
        warning.setStyleSheet(
            f"background-color: {ThemeManager.instance().color('warning_bg2')};"
            " padding: 15px; border-radius: 5px;"
        )
        warning.setWordWrap(True)
        layout.addWidget(warning)

        # Test mode checkbox
        self.test_mode_checkbox = QCheckBox(tr(K.wizard.testmode_checkbox))
        self.test_mode_checkbox.setChecked(True)  # Default: enabled for safety
        self.test_mode_checkbox.setStyleSheet("font-size: 14px; font-weight: bold;")
        layout.addWidget(self.test_mode_checkbox)

        # Test email input
        test_email_group = QGroupBox(tr(K.wizard.testmode_group))
        test_email_layout = QFormLayout()

        self.test_email_input = QLineEdit()
        self.test_email_input.setPlaceholderText(tr(K.wizard.testmode_placeholder))
        test_email_layout.addRow(tr(K.wizard.testmode_label), self.test_email_input)

        info_label = QLabel(tr(K.wizard.testmode_info))
        info_label.setWordWrap(True)
        info_label.setStyleSheet("color: #666; font-size: 11px;")
        test_email_layout.addRow("", info_label)

        test_email_group.setLayout(test_email_layout)
        layout.addWidget(test_email_group)

        layout.addStretch()
        self.setLayout(layout)

        # Register fields
        self.registerField("test_mode_enabled", self.test_mode_checkbox)
        self.registerField("test_email*", self.test_email_input)  # Required field


class SMTPConfigPage(QWizardPage):
    """SMTP server credentials and connection test page."""

    def __init__(self):
        super().__init__()
        self.setTitle(tr(K.wizard.smtp_title))
        self.setSubTitle(tr(K.wizard.smtp_subtitle))

        layout = QVBoxLayout()

        # SMTP Settings Group
        smtp_group = QGroupBox(tr(K.wizard.smtp_group))
        smtp_layout = QFormLayout()

        self.smtp_host = QLineEdit()
        self.smtp_host.setText("smtp.gmail.com")
        smtp_layout.addRow(tr(K.wizard.smtp_host_label), self.smtp_host)

        self.smtp_port = NoScrollSpinBox()
        self.smtp_port.setRange(1, 65535)
        self.smtp_port.setValue(587)
        smtp_layout.addRow(tr(K.wizard.smtp_port_label), self.smtp_port)

        smtp_group.setLayout(smtp_layout)
        layout.addWidget(smtp_group)

        # Credentials Group
        cred_group = QGroupBox(tr(K.wizard.credentials_group))
        cred_layout = QFormLayout()

        self.smtp_username = QLineEdit()
        cred_layout.addRow(tr(K.wizard.smtp_username_label), self.smtp_username)

        self.smtp_password = QLineEdit()
        self.smtp_password.setEchoMode(QLineEdit.EchoMode.Password)
        cred_layout.addRow(tr(K.wizard.smtp_password_label), self.smtp_password)

        self.from_email = QLineEdit()
        cred_layout.addRow(tr(K.wizard.smtp_from_email_label), self.from_email)

        self.from_name = QLineEdit()
        self.from_name.setText("Erika Musterfrau")
        cred_layout.addRow(tr(K.wizard.smtp_from_name_label), self.from_name)

        cred_group.setLayout(cred_layout)
        layout.addWidget(cred_group)

        # Test connection button
        self.test_btn = QPushButton(tr(K.wizard.smtp_test_btn))
        self.test_btn.clicked.connect(self.test_connection)
        layout.addWidget(self.test_btn)

        self.status_label = QLabel("")
        layout.addWidget(self.status_label)

        layout.addStretch()
        self.setLayout(layout)

        # Register fields
        self.registerField("smtp_host*", self.smtp_host)
        self.registerField("smtp_port", self.smtp_port)
        self.registerField("smtp_username*", self.smtp_username)
        self.registerField("smtp_password*", self.smtp_password)
        self.registerField("from_email*", self.from_email)
        self.registerField("from_name", self.from_name)

    def test_connection(self) -> bool:
        """[Button: Test Connection] Log in to the mailbox over SMTP+STARTTLS.

        Tests the mailbox login, which is also the mailbox the firms' replies
        are read from (``shared.reply_mailbox``, rung 3) — so this stays
        meaningful even once the app is sending through Amazon SES instead.
        The sending backend is not configured here at all; it is chosen later
        on Settings ▸ Delivery, and defaults to SMTP for a fresh install.
        """
        try:
            server = smtplib.SMTP(self.smtp_host.text(), self.smtp_port.value())
            server.starttls(context=ssl.create_default_context())  # checks the certificate
            server.login(self.smtp_username.text(), self.smtp_password.text())
            server.quit()

            self.status_label.setText(tr(K.wizard.smtp_success_status))
            self.status_label.setStyleSheet("color: green; font-weight: bold;")
            QMessageBox.information(
                self,
                tr(K.common.success),
                tr(K.wizard.smtp_success_msg),
            )
            return True

        except Exception as exc:
            error_str = str(exc)
            self.status_label.setText(tr(K.wizard.smtp_error_status).format(error=error_str))
            self.status_label.setStyleSheet("color: red;")
            QMessageBox.warning(
                self,
                tr(K.common.error),
                tr(K.wizard.smtp_error_msg).format(error=error_str),
            )
            return False


class CampaignConfigPage(QWizardPage):
    """Campaign timing, limits, and work hour configuration page."""

    def __init__(self):
        super().__init__()
        self.setTitle(tr(K.wizard.campaign_title))
        self.setSubTitle(tr(K.wizard.campaign_subtitle))

        layout = QVBoxLayout()

        # Dates Group
        dates_group = QGroupBox(tr(K.wizard.campaign_dates_group))
        dates_layout = QFormLayout()

        self.letter1_days = NoScrollSpinBox()
        self.letter1_days.setRange(7, 60)
        self.letter1_days.setValue(14)
        self.letter1_days.setSuffix(tr(K.wizard.campaign_days_suffix))
        dates_layout.addRow(tr(K.wizard.campaign_letter1_label), self.letter1_days)

        self.letter2_days = NoScrollSpinBox()
        self.letter2_days.setRange(3, 30)
        self.letter2_days.setValue(7)
        self.letter2_days.setSuffix(tr(K.wizard.campaign_days_suffix))
        dates_layout.addRow(tr(K.wizard.campaign_letter2_label), self.letter2_days)

        self.followup_days = NoScrollSpinBox()
        self.followup_days.setRange(1, 30)
        self.followup_days.setValue(7)
        self.followup_days.setSuffix(tr(K.wizard.campaign_days_suffix))
        dates_layout.addRow(tr(K.wizard.campaign_followup_label), self.followup_days)

        dates_group.setLayout(dates_layout)
        layout.addWidget(dates_group)

        # Timing Group
        timing_group = QGroupBox(tr(K.wizard.campaign_timing_group))
        timing_layout = QFormLayout()

        self.delay_input = NoScrollSpinBox()
        self.delay_input.setRange(0, 600)
        self.delay_input.setValue(120)
        self.delay_input.setSuffix(tr(K.wizard.campaign_seconds_suffix))
        timing_layout.addRow(tr(K.wizard.campaign_delay_label), self.delay_input)

        timing_group.setLayout(timing_layout)
        layout.addWidget(timing_group)

        # Work Hours Group
        work_group = QGroupBox(tr(K.wizard.campaign_workhours_group))
        work_layout = QFormLayout()

        self.work_start = NoScrollSpinBox()
        self.work_start.setRange(0, 23)
        self.work_start.setValue(9)
        self.work_start.setSuffix(tr(K.wizard.campaign_time_suffix))
        work_layout.addRow(tr(K.wizard.campaign_start_label), self.work_start)

        self.work_end = NoScrollSpinBox()
        self.work_end.setRange(1, 24)
        self.work_end.setValue(17)
        self.work_end.setSuffix(tr(K.wizard.campaign_time_suffix))
        work_layout.addRow(tr(K.wizard.campaign_end_label), self.work_end)

        work_group.setLayout(work_layout)
        layout.addWidget(work_group)

        layout.addStretch()
        self.setLayout(layout)

        # Register fields
        self.registerField("letter1_days", self.letter1_days)
        self.registerField("letter2_days", self.letter2_days)
        self.registerField("followup_days", self.followup_days)
        self.registerField("delay_seconds", self.delay_input)
        self.registerField("work_start", self.work_start)
        self.registerField("work_end", self.work_end)


class DatabaseConfigPage(QWizardPage):
    """PostgreSQL connection configuration page."""

    def __init__(self):
        super().__init__()
        self.setTitle(tr(K.wizard.database_title))
        self.setSubTitle(tr(K.wizard.database_subtitle))

        layout = QVBoxLayout()

        # PostgreSQL config
        self.pg_group = QGroupBox(tr(K.wizard.database_postgresql_group))
        pg_layout = QFormLayout()

        self.pg_host = QLineEdit()
        self.pg_host.setText("localhost")
        pg_layout.addRow(tr(K.wizard.database_host_label), self.pg_host)

        self.pg_port = NoScrollSpinBox()
        self.pg_port.setRange(1, 65535)
        self.pg_port.setValue(5432)
        pg_layout.addRow(tr(K.wizard.database_port_label), self.pg_port)

        self.pg_database = QLineEdit()
        self.pg_database.setText("lead_campaign")
        pg_layout.addRow(tr(K.wizard.database_dbname_label), self.pg_database)

        self.pg_user = QLineEdit()
        self.pg_user.setText("postgres")
        pg_layout.addRow(tr(K.wizard.database_user_label), self.pg_user)

        self.pg_password = QLineEdit()
        self.pg_password.setEchoMode(QLineEdit.EchoMode.Password)
        pg_layout.addRow(tr(K.wizard.database_password_label), self.pg_password)

        self.pg_group.setLayout(pg_layout)
        layout.addWidget(self.pg_group)

        layout.addStretch()
        self.setLayout(layout)

        # Register fields
        self.registerField("pg_host", self.pg_host)
        self.registerField("pg_port", self.pg_port)
        self.registerField("pg_database", self.pg_database)
        self.registerField("pg_user", self.pg_user)
        self.registerField("pg_password", self.pg_password)


class FinishPage(QWizardPage):
    """Final wizard page confirming setup completion."""

    def __init__(self):
        super().__init__()
        self.setTitle(tr(K.wizard.finish_title))

        layout = QVBoxLayout()

        label = QLabel(tr(K.wizard.finish_text))
        label.setWordWrap(True)
        layout.addWidget(label)

        layout.addStretch()
        self.setLayout(layout)


class SetupWizard(QWizard):
    """First-run setup wizard. Collects all initial settings and writes them to config."""

    def __init__(self, config_manager):
        super().__init__()

        self.config_manager = config_manager

        self.setWindowTitle(tr(K.wizard.window_title))
        self.setWizardStyle(QWizard.WizardStyle.ModernStyle)
        self.setMinimumSize(600, 500)

        # Add pages
        self.addPage(WelcomePage())
        self.addPage(TestModeConfigPage())  # Test mode first for safety
        self.addPage(SMTPConfigPage())
        self.addPage(CampaignConfigPage())
        self.addPage(DatabaseConfigPage())
        self.addPage(FinishPage())

    def accept(self) -> None:
        """Persist all wizard fields to config and mark first run as completed."""
        settings = self.config_manager.settings

        settings.test_mode.enabled = self.field("test_mode_enabled")
        settings.test_mode.test_email = self.field("test_email")

        smtp = settings.smtp
        smtp.host = self.field("smtp_host")
        smtp.port = self.field("smtp_port")
        smtp.user = self.field("smtp_username")
        smtp.password = self.field("smtp_password")
        smtp.from_email = self.field("from_email")
        smtp.from_name = self.field("from_name")

        campaign = settings.campaign
        campaign.letter_1_days_before = self.field("letter1_days")
        campaign.letter_2_days_before = self.field("letter2_days")
        campaign.followup_reminder_days = self.field("followup_days")
        campaign.delay_between_emails = self.field("delay_seconds")
        campaign.work_hours_start = self.field("work_start")
        campaign.work_hours_end = self.field("work_end")

        database = settings.database
        database.postgres_host = self.field("pg_host")
        database.postgres_port = self.field("pg_port")
        database.postgres_database = self.field("pg_database")
        database.postgres_user = self.field("pg_user")
        database.postgres_password = self.field("pg_password")

        settings.first_run_completed = True
        save_settings(self, self.config_manager)

        super().accept()

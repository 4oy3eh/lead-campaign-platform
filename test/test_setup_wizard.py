"""The setup wizard's answers reach config.json in their declared types."""

from __future__ import annotations

import os
from pathlib import Path

from PyQt6.QtWidgets import QApplication

from config_manager import ConfigManager
from ui.setup_wizard import SetupWizard

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
_APP = QApplication.instance() or QApplication([])

#: Wizard field: its answer and the setting it belongs to.
ANSWERS = {
    "test_mode_enabled": (False, "test_mode.enabled"),
    "test_email": ("test@sender.example", "test_mode.test_email"),
    "smtp_host": ("mail.example", "smtp.host"),
    "smtp_port": (465, "smtp.port"),
    "smtp_username": ("login", "smtp.user"),
    "smtp_password": ("pw", "smtp.password"),
    "from_email": ("we@sender.example", "smtp.from_email"),
    "from_name": ("Firma", "smtp.from_name"),
    "letter1_days": (21, "campaign.letter_1_days_before"),
    "letter2_days": (10, "campaign.letter_2_days_before"),
    "followup_days": (9, "campaign.followup_reminder_days"),
    "delay_seconds": (90, "campaign.delay_between_emails"),
    "work_start": (8, "campaign.work_hours_start"),
    "work_end": (18, "campaign.work_hours_end"),
    "pg_host": ("db.example", "database.postgres_host"),
    "pg_port": (6543, "database.postgres_port"),
    "pg_database": ("leads", "database.postgres_database"),
    "pg_user": ("app", "database.postgres_user"),
    "pg_password": ("pw", "database.postgres_password"),
}


def test_every_answer_is_saved(tmp_path: Path) -> None:
    path = str(tmp_path / "config.json")
    wizard = SetupWizard(ConfigManager(path))
    for field, (answer, _setting) in ANSWERS.items():
        wizard.setField(field, answer)

    wizard.accept()

    saved = ConfigManager(path)
    assert not saved.is_first_run()
    values = saved.settings.model_dump()
    for answer, setting in ANSWERS.values():
        section, name = setting.split(".")
        assert values[section][name] == answer, setting

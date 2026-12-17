"""The names the app gives the files it creates: the lcp_ prefix.

The log export offers ``lcp_logs_<timestamp>.txt`` in the save dialog, and the
campaign preview renders its sample letters into an ``lcp_preview_`` temp folder.
"""

from __future__ import annotations

import os
from pathlib import Path

from PyQt6.QtWidgets import QApplication, QFileDialog

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
_APP = QApplication.instance() or QApplication([])


def test_the_log_export_offers_an_lcp_file_name(monkeypatch):
    from ui.tabs.logs_tab import LogsTab

    offered: list[str] = []

    def cancel(_parent, _title, default_name, _filter):
        offered.append(default_name)
        return "", ""

    monkeypatch.setattr(QFileDialog, "getSaveFileName", cancel)
    LogsTab().export_logs()

    [name] = offered
    assert name.startswith("lcp_logs_") and name.endswith(".txt")


def test_the_preview_letters_go_into_an_lcp_temp_folder(monkeypatch):
    from ui.widgets import campaign_preview_dialog

    folders: list[str] = []

    def fake_letters(_data, out_dir, **_kwargs):
        folders.append(out_dir)
        return str(Path(out_dir) / "1.pdf"), str(Path(out_dir) / "2.pdf")

    monkeypatch.setattr(campaign_preview_dialog, "generate_pdf_letters", fake_letters)
    paths = campaign_preview_dialog._generate_preview_pdfs(
        {"firma": "Muster GmbH"}, "profile-1", 1, config=None
    )

    [folder] = folders
    assert Path(folder).name.startswith("lcp_preview_")
    assert paths == [str(Path(folder) / "1.pdf")]
    Path(folder).rmdir()

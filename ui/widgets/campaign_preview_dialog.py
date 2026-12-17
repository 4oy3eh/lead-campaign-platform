"""Pre-start campaign preview dialog.

Shows, for one sample company, exactly what an initial campaign email (email_1)
will contain: the rendered email body, the generated PDF letter(s) honoring the
firm's pdf_count, and the static per-firm attachments. Purely informational —
opened from the Email Campaign tab's Preview button; it does not send anything.
"""

from __future__ import annotations

import logging
import tempfile
from datetime import datetime
from pathlib import Path
from typing import Any, Optional

from PyQt6.QtCore import Qt, QUrl
from PyQt6.QtGui import QDesktopServices
from PyQt6.QtPdf import QPdfDocument
from PyQt6.QtPdfWidgets import QPdfView
from PyQt6.QtWidgets import (
    QDialog, QHBoxLayout, QVBoxLayout, QLabel, QPushButton, QGroupBox,
    QTextBrowser, QTabWidget, QListWidget, QSplitter, QWidget,
)

from shared.i18n import get_i18n
from shared.i18n_keys import K
from shared.smtp_sender import markdown_to_html
from workers.pdf_generator import generate_pdf_letters

logger = logging.getLogger(__name__)


def _to_datetime(value: Any) -> datetime:
    """Coerce a date/datetime/other into a datetime for the PDF generator."""
    if isinstance(value, datetime):
        return value
    if hasattr(value, "year") and hasattr(value, "strftime"):  # date
        return datetime(value.year, value.month, value.day)
    return datetime.now()


def _generate_preview_pdfs(
    row: dict, profile_name: str, pdf_count: int, config: Any
) -> list[str]:
    """Generate the sample company's PDF letters, sliced to *pdf_count*."""
    if pdf_count <= 0:
        return []
    message_data = {
        "firma": row.get("firma", row.get("company_name", "")),
        "ceo_gender": row.get("ceo_gender", ""),
        "ceo_name": row.get("ceo_name", ""),
        "strasse": row.get("strasse", ""),
        "plz": row.get("plz", ""),
        "ort": row.get("ort", row.get("city", "")),
        "datum_schreiben_1": _to_datetime(row.get("datum_schreiben_1")),
        "datum_schreiben_2": _to_datetime(row.get("datum_schreiben_2")),
        "letter_1_body": row.get("letter_1_body", ""),
        "letter_2_body": row.get("letter_2_body", ""),
    }
    out_dir = tempfile.mkdtemp(prefix="lcp_preview_")
    p1, p2 = generate_pdf_letters(
        message_data, out_dir, profile_name=profile_name, app_config=config
    )
    return [p1] if pdf_count == 1 else [p1, p2]


class CampaignPreviewDialog(QDialog):
    """Three-panel preview: email 1 · PDF letters · static attachments."""

    def __init__(
        self,
        parent,
        email_html: str,
        pdf_paths: list[str],
        attachment_paths: list[str],
        pdf_count: int,
        company_name: str,
    ) -> None:
        super().__init__(parent)
        self.i18n = get_i18n()
        self._pdf_docs: list[QPdfDocument] = []  # keep refs alive
        self._attachment_paths = list(attachment_paths)
        self.setWindowTitle(self.i18n.t(K.preview.title))
        self.resize(1080, 640)
        self._build_ui(email_html, pdf_paths, pdf_count, company_name)

    # -- construction ---------------------------------------------------------

    def _build_ui(self, email_html, pdf_paths, pdf_count, company_name) -> None:
        layout = QVBoxLayout(self)
        header = QLabel(self.i18n.t(K.preview.header).format(name=company_name or "—"))
        header.setStyleSheet("font-size: 13px; font-weight: bold;")
        layout.addWidget(header)

        splitter = QSplitter(Qt.Orientation.Horizontal)
        splitter.addWidget(self._email_panel(email_html))
        splitter.addWidget(self._pdf_panel(pdf_paths, pdf_count))
        splitter.addWidget(self._attachments_panel())
        splitter.setSizes([420, 420, 240])
        layout.addWidget(splitter, 1)

        close_btn = QPushButton(self.i18n.t(K.common.close))
        close_btn.clicked.connect(self.accept)
        row = QHBoxLayout()
        row.addStretch()
        row.addWidget(close_btn)
        layout.addLayout(row)

    def _email_panel(self, email_html: str) -> QWidget:
        group = QGroupBox(self.i18n.t(K.preview.email_title))
        v = QVBoxLayout(group)
        browser = QTextBrowser()
        browser.setHtml(
            f'<div style="font-family:Arial,sans-serif;font-size:13px;'
            f'line-height:1.5;">{email_html}</div>'
        )
        v.addWidget(browser, 1)
        note = QLabel(self.i18n.t(K.preview.ai_note))
        note.setWordWrap(True)
        note.setStyleSheet("color: gray; font-size: 11px;")
        v.addWidget(note)
        return group

    def _pdf_panel(self, pdf_paths: list[str], pdf_count: int) -> QWidget:
        group = QGroupBox(self.i18n.t(K.preview.pdf_title))
        v = QVBoxLayout(group)
        if not pdf_paths:
            empty = QLabel(self.i18n.t(K.campaign.pdf_count_none))
            empty.setAlignment(Qt.AlignmentFlag.AlignCenter)
            empty.setStyleSheet("color: gray;")
            v.addWidget(empty, 1)
            return group
        tabs = QTabWidget()
        for idx, path in enumerate(pdf_paths, start=1):
            view = QPdfView(self)
            doc = QPdfDocument(self)
            doc.load(path)
            self._pdf_docs.append(doc)
            view.setDocument(doc)
            view.setPageMode(QPdfView.PageMode.MultiPage)
            view.setZoomMode(QPdfView.ZoomMode.FitToWidth)
            tabs.addTab(view, self.i18n.t(K.preview.pdf_tab).format(n=idx))
        v.addWidget(tabs, 1)
        return group

    def _attachments_panel(self) -> QWidget:
        group = QGroupBox(self.i18n.t(K.preview.attachments_title))
        v = QVBoxLayout(group)
        self._att_list = QListWidget()
        self._att_list.itemDoubleClicked.connect(self._open_attachment)
        if self._attachment_paths:
            for p in self._attachment_paths:
                path = Path(p)
                kb = max(1, path.stat().st_size // 1024) if path.is_file() else 0
                self._att_list.addItem(f"{path.name}  ({kb} KB)")
        else:
            none = self.i18n.t(K.preview.no_attachments)
            self._att_list.addItem(none)
            self._att_list.setEnabled(False)
        v.addWidget(self._att_list, 1)
        hint = QLabel(self.i18n.t(K.preview.attachments_hint))
        hint.setStyleSheet("color: gray; font-size: 11px;")
        v.addWidget(hint)
        return group

    # -- handlers -------------------------------------------------------------

    def _open_attachment(self, item) -> None:
        """Open the double-clicked attachment in the system default app."""
        row = self._att_list.row(item)
        if 0 <= row < len(self._attachment_paths):
            QDesktopServices.openUrl(QUrl.fromLocalFile(self._attachment_paths[row]))

    # -- factory --------------------------------------------------------------

    @classmethod
    def from_campaign(
        cls, parent, orchestrator, run_config, company: dict, config: Any
    ) -> Optional["CampaignPreviewDialog"]:
        """Build a preview by preparing content + PDFs for one sample company.

        Returns None only if content preparation raises; callers should surface
        that as a warning. Reuses the real content pipeline so the preview
        reflects the actual templates, dates, margins and pdf_count. *config*
        is the app's ConfigManager.
        """
        prepared = orchestrator.prepare_email_content(run_config, [company])
        row = prepared[0] if prepared else company
        email_html = markdown_to_html(row.get("email_1_body", ""))
        pdf_count = int(run_config.campaign_settings.get("pdf_count", 2))
        try:
            pdf_paths = _generate_preview_pdfs(
                row, run_config.profile_name, pdf_count, config
            )
        except Exception as exc:  # PDF generation must not break the preview
            logger.warning("Preview PDF generation failed: %s", exc)
            pdf_paths = []
        return cls(
            parent,
            email_html=email_html,
            pdf_paths=pdf_paths,
            attachment_paths=list(run_config.static_attachments),
            pdf_count=pdf_count,
            company_name=str(row.get("firma", "") or row.get("company_name", "")),
        )

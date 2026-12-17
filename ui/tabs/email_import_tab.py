"""DB Tools - Import (E-Mails) tab.

This tab asks for the two things a bought address list actually contains and
derives the rest:

  1. E-Mails   - pasted, or read out of any .xlsx/.csv column.
  2. Quelle    - one source for the whole batch, as the campaign filter sees it.
  Start       - domain check, website scrape, Gemini, then the finished lead.
  Undo        - take the last import back, as long as nothing was sent yet.

The tab holds no parsing, no scraping and no SQL of its own: reading and
filtering addresses is :mod:`shared.email_leads`, and the whole pipeline runs in
:class:`~workers.email_lead_import_worker.EmailLeadImportWorker` so a list of a
few thousand never freezes the window.
"""
from __future__ import annotations

import json
import logging
from datetime import datetime
from pathlib import Path
from typing import List, Optional

from PyQt6.QtCore import pyqtSignal
from PyQt6.QtWidgets import (
    QCheckBox,
    QComboBox,
    QDialog,
    QFileDialog,
    QGroupBox,
    QHBoxLayout,
    QLabel,
    QMessageBox,
    QPlainTextEdit,
    QProgressBar,
    QPushButton,
    QTextEdit,
    QVBoxLayout,
    QWidget,
)

from controllers.companies_controller import CompaniesController
from shared.paths import get_app_data_dir
from shared.email_leads import (
    MAX_EMAILS,
    extract_emails,
    group_existing_by_source,
    read_emails_from_file,
)
from shared.i18n import tr
from shared.i18n_keys import K
from ui.dialogs.retag_sources_dialog import RetagSourcesDialog
from workers.email_lead_import_worker import EmailLeadImportWorker, build_config
from workers.worker_base import wait_and_release

logger = logging.getLogger(__name__)


#: Record of the last import, so it can be undone after a restart too.
_UNDO_FILE = "data/last_lead_import.json"

#: Sources offered in the dropdown. More than this and the list stops helping.
_SOURCE_SUGGESTIONS = 40


class EmailImportTab(QWidget):
    """Address input, source, the import run, and undo.

    Signals:
        db_changed: Companies were added or removed.
    """

    db_changed = pyqtSignal()

    def __init__(self, db_manager, config, parent: Optional[QWidget] = None) -> None:
        """Build the tab.

        Args:
            db_manager: Connected DB manager (PostgreSQL).
            config: Application ConfigManager — the scrape phase reads the
                Gemini credentials and parallelism from it.
            parent: Optional parent widget.
        """
        super().__init__(parent)
        self._db = db_manager
        self._companies = CompaniesController(db_manager)
        self._config = config
        self._worker: Optional[EmailLeadImportWorker] = None

        self._build_ui()
        self._refresh_sources()
        self._refresh_undo_button()

    # ------------------------------------------------------------------
    # Construction
    # ------------------------------------------------------------------

    def _build_ui(self) -> None:
        """Assemble the two input groups plus controls, progress and log."""
        outer = QVBoxLayout(self)
        outer.setContentsMargins(10, 10, 10, 10)
        outer.setSpacing(8)
        outer.addWidget(self._build_emails_group(), 1)
        outer.addWidget(self._build_source_group())
        outer.addLayout(self._build_controls_row())

        self._progress = QProgressBar()
        self._progress.setRange(0, 100)
        self._progress.setValue(0)
        self._progress.setTextVisible(True)
        self._progress.setFormat("%v / %m")
        outer.addWidget(self._progress)

        self._log = QTextEdit()
        self._log.setReadOnly(True)
        self._log.setLineWrapMode(QTextEdit.LineWrapMode.NoWrap)
        self._log.setMinimumHeight(150)
        self._log.setStyleSheet("font-family: monospace; font-size: 12px;")
        outer.addWidget(self._log, 1)

    def _build_emails_group(self) -> QGroupBox:
        """Group 1: the address list."""
        self._emails_grp = QGroupBox(tr(K.import_.emails_group))
        box = QVBoxLayout(self._emails_grp)

        self._emails_info = QLabel(tr(K.import_.emails_info))
        self._emails_info.setWordWrap(True)
        self._emails_info.setStyleSheet("color: #888; font-size: 12px;")
        box.addWidget(self._emails_info)

        self._emails = QPlainTextEdit()
        self._emails.setPlaceholderText("info@muster-gmbh.de\nkontakt@beispiel-ag.de")
        self._emails.setMinimumHeight(120)
        self._emails.setStyleSheet("font-family: monospace; font-size: 12px;")
        self._emails.textChanged.connect(self._refresh_count)
        box.addWidget(self._emails, 1)

        row = QHBoxLayout()
        self._file_btn = QPushButton(
            tr(K.import_.file_btn)
        )
        self._file_btn.setMinimumWidth(220)
        self._file_btn.clicked.connect(self._on_load_file)
        row.addWidget(self._file_btn)
        self._count_label = QLabel("")
        self._count_label.setStyleSheet("color: #888; font-size: 12px;")
        row.addWidget(self._count_label)
        row.addStretch()
        box.addLayout(row)
        return self._emails_grp

    def _build_source_group(self) -> QGroupBox:
        """Group 2: the source every row of the batch gets."""
        self._source_grp = QGroupBox(tr(K.import_.source_group))
        box = QVBoxLayout(self._source_grp)

        row = QHBoxLayout()
        self._source_label = QLabel(tr(K.import_.source_label))
        row.addWidget(self._source_label)
        self._source = QComboBox()
        self._source.setEditable(True)
        self._source.setMinimumWidth(240)
        self._source.setToolTip(tr(K.import_.source_tip))
        row.addWidget(self._source)
        self._source_hint = QLabel(
            tr(K.import_.source_required)
        )
        self._source_hint.setStyleSheet("color: #888; font-size: 11px;")
        row.addWidget(self._source_hint)
        row.addStretch()
        box.addLayout(row)
        return self._source_grp

    def _build_controls_row(self) -> QHBoxLayout:
        """Start / stop / dry-run / undo."""
        row = QHBoxLayout()
        self._start_btn = QPushButton(tr(K.import_.start_btn))
        self._start_btn.setMinimumWidth(180)
        self._start_btn.setStyleSheet("QPushButton { font-weight: bold; }")
        self._start_btn.clicked.connect(self._on_start)
        row.addWidget(self._start_btn)

        self._stop_btn = QPushButton(tr(K.enrichment.stop_btn))
        self._stop_btn.setEnabled(False)
        self._stop_btn.clicked.connect(self._on_stop)
        row.addWidget(self._stop_btn)

        self._dry_run = QCheckBox(
            tr(K.import_.dry_run)
        )
        self._dry_run.setToolTip(tr(K.import_.dry_run_tip))
        row.addWidget(self._dry_run)
        row.addStretch()

        self._undo_btn = QPushButton(
            tr(K.import_.undo)
        )
        self._undo_btn.clicked.connect(self._on_undo)
        row.addWidget(self._undo_btn)
        return row

    # ------------------------------------------------------------------
    # Public API
    # ------------------------------------------------------------------

    def is_busy(self) -> bool:
        """True from the start of an e-mail import until its thread has ended."""
        return self._worker is not None

    def set_db(self, db_manager) -> None:
        """Swap the DB manager after a connection change.

        Args:
            db_manager: New connected DB manager.
        """
        self._db = db_manager
        self._companies.set_db(db_manager)
        self._refresh_sources()

    def retranslate(self) -> None:
        """Re-apply every static caption after a language change."""
        self._emails_grp.setTitle(tr(K.import_.emails_group))
        self._file_btn.setText(tr(K.import_.file_btn))
        self._source_grp.setTitle(tr(K.import_.source_group))
        self._source_label.setText(tr(K.import_.source_label))
        self._source_hint.setText(
            tr(K.import_.source_required)
        )
        self._start_btn.setText(tr(K.import_.start_btn))
        self._stop_btn.setText(tr(K.enrichment.stop_btn))
        self._dry_run.setText(tr(K.import_.dry_run))
        self._undo_btn.setText(
            tr(K.import_.undo)
        )
        self._refresh_count()

    # ------------------------------------------------------------------
    # Input
    # ------------------------------------------------------------------

    def _on_load_file(self) -> None:
        """Read a file's addresses into the box, keeping what is already there."""
        path, _ = QFileDialog.getOpenFileName(
            self,
            tr(K.import_.file_btn),
            "",
            tr(K.import_.import_filter),
        )
        if not path:
            return
        try:
            emails = read_emails_from_file(path)
        except Exception as exc:
            logger.error(f"Reading {path} failed: {exc}", exc_info=True)
            QMessageBox.critical(self, tr(K.common.error), str(exc))
            return

        if not emails:
            QMessageBox.information(
                self,
                tr(K.import_.empty_title),
                tr(K.import_.empty_file),
            )
            return

        existing = self._emails.toPlainText().strip()
        self._emails.setPlainText(
            "\n".join(filter(None, [existing, "\n".join(emails)]))
        )
        self._log.append(
            f"{len(emails)} Adresse(n) aus {Path(path).name} uebernommen."
        )

    def _refresh_count(self) -> None:
        """Show how many distinct addresses the box currently holds."""
        found = len(extract_emails(self._emails.toPlainText()))
        self._count_label.setText(
            tr(K.import_.count).format(n=found)
        )

    # ------------------------------------------------------------------
    # Run
    # ------------------------------------------------------------------

    def _on_start(self) -> None:
        """Validate the input, confirm the run, then start the worker."""
        if self._worker is not None:
            return
        emails = extract_emails(self._emails.toPlainText())
        source = self._source.currentText().strip()

        if not emails:
            QMessageBox.information(
                self,
                tr(K.import_.empty_title),
                tr(K.import_.empty_text),
            )
            return
        if not source:
            QMessageBox.information(
                self,
                tr(K.import_.no_source_title),
                tr(K.import_.no_source_text),
            )
            return
        if len(emails) > MAX_EMAILS:
            QMessageBox.warning(
                self,
                tr(K.import_.too_many_title),
                tr(K.import_.too_many_text).format(max=MAX_EMAILS, n=len(emails)),
            )
            return

        if QMessageBox.question(
            self,
            tr(K.import_.confirm_title),
            tr(K.import_.confirm_text).format(n=len(emails), source=source),
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            QMessageBox.StandardButton.No,
        ) != QMessageBox.StandardButton.Yes:
            return

        self._log.clear()
        self._progress.setRange(0, 0)
        self._start_worker(emails, source)

    def _start_worker(self, emails: List[str], source: str) -> None:
        """Wire a worker's signals and start it.

        Args:
            emails: Addresses to import.
            source: Source value for the whole batch.
        """
        config = build_config(
            emails,
            source,
            self._config,
            dry_run=self._dry_run.isChecked(),
        )
        worker = EmailLeadImportWorker(config, self._db)
        worker.log_line.connect(self._log.append)
        worker.progress.connect(self._on_progress)
        worker.finished_stats.connect(self._on_finished)
        wait_and_release(
            worker, on_released=lambda w=worker: self._on_worker_released(w)
        )
        self._worker = worker
        self._set_busy(True)
        worker.start()

    def _on_stop(self) -> None:
        """Ask the worker to stop after the address it is on."""
        if self._worker is not None:
            self._worker.stop()
            self._log.append("Wird nach der aktuellen Adresse beendet ...")
            self._stop_btn.setEnabled(False)

    def _on_progress(self, current: int, total: int) -> None:
        """Mirror worker progress into the progress bar."""
        self._progress.setMaximum(total)
        self._progress.setValue(current)

    def _on_worker_released(self, worker: EmailLeadImportWorker) -> None:
        """Drop the worker reference once its thread has really stopped.

        Args:
            worker: The thread that has stopped.
        """
        if self._worker is not worker:
            return
        self._worker = None
        self._set_busy(False)

    def _on_finished(self, stats: dict) -> None:
        """Report the result, offer the re-labelling, remember both for undo.

        Args:
            stats: Terminal stats from the worker.
        """
        imported = int(stats.get("imported", 0))
        ids = [int(i) for i in stats.get("ids", [])]
        source = str(stats.get("source", ""))
        self._progress.setRange(0, 100)
        self._progress.setMaximum(max(imported, 1))
        self._progress.setValue(imported)

        error = str(stats.get("error", ""))
        if error and not imported:
            QMessageBox.critical(
                self,
                tr(K.common.error),
                tr(K.import_.failed_text).format(error=error),
            )
            return

        self._show_summary(stats, imported, source)
        # A test run promised to write nothing - that covers the source of
        # rows that already existed, too.
        retagged = [] if stats.get("dry_run") else self._offer_retag(
            stats.get("existing") or {}, source
        )
        if ids or retagged:
            self._save_undo_record(ids, source, retagged)
            self._refresh_undo_button()
            self._refresh_sources()
            self.db_changed.emit()

    def _show_summary(self, stats: dict, imported: int, source: str) -> None:
        """Show the closing message box of a run.

        Args:
            stats: Terminal stats from the worker.
            imported: Companies written (or that would have been, in a test run).
            source: The run's source.
        """
        # A test run gets its own wording: "became companies" would be a lie
        # about a run that wrote nothing.
        if stats.get("dry_run"):
            title = tr(K.import_.done_title_dry)
            text = tr(K.import_.done_text_dry)
        else:
            title = tr(K.import_.done_title)
            text = tr(K.import_.done_text)
        QMessageBox.information(
            self,
            title,
            text.format(
                n=imported,
                read=int(stats.get("read", 0)),
                source=source or "-",
                report="\n".join(stats.get("report", [])),
            ),
        )

    def _offer_retag(self, existing: dict, source: str) -> List[list]:
        """Offer to move the run's already-known companies to its source.

        Without this a company the database already had keeps its old source,
        and the campaign filter for *source* never finds it.

        Args:
            existing: ``{company_id: current source}`` from the worker.
            source: The run's source.

        Returns:
            ``[[company_id, old_source], ...]`` of the rows actually changed.
        """
        groups = group_existing_by_source(existing, source)
        if not groups:
            return []
        dialog = RetagSourcesDialog(groups, source, self)
        if dialog.exec() != QDialog.DialogCode.Accepted:
            return []
        # The expected old value is the stored one as read, not the group's
        # trimmed label - otherwise a stray space would make the guard miss.
        changes = [
            (company_id, existing.get(company_id), source)
            for group in dialog.chosen_groups() for company_id in group.ids
        ]
        if not changes:
            return []
        try:
            changed = set(self._companies.replace_company_sources(changes))
        except Exception as exc:
            logger.error(f"Re-labelling known companies failed: {exc}", exc_info=True)
            QMessageBox.critical(self, tr(K.common.error), str(exc))
            return []
        retagged = [[cid, old] for cid, old, _new in changes if cid in changed]
        self._log.append(tr(K.import_.retag_done).format(n=len(retagged), source=source))
        return retagged

    def _set_busy(self, busy: bool) -> None:
        """Enable or disable the controls that must not overlap a run."""
        self._start_btn.setEnabled(not busy)
        self._file_btn.setEnabled(not busy)
        self._emails.setReadOnly(busy)
        self._dry_run.setEnabled(not busy)
        self._stop_btn.setEnabled(busy)
        self._undo_btn.setEnabled(not busy and self._read_undo_record() is not None)

    # ------------------------------------------------------------------
    # Sources
    # ------------------------------------------------------------------

    def _refresh_sources(self) -> None:
        """Re-read the existing source values into the dropdown."""
        current = self._source.currentText() if self._source.count() else ""
        try:
            values = self._companies.get_distinct_values(
                "source", "%", _SOURCE_SUGGESTIONS
            )
        except Exception as exc:
            logger.warning(f"Could not read existing sources: {exc}")
            values = []
        self._source.clear()
        self._source.addItem("")
        self._source.addItems(values)
        self._source.setCurrentText(current)

    # ------------------------------------------------------------------
    # Undo
    # ------------------------------------------------------------------

    @staticmethod
    def _undo_path() -> Path:
        """Return the path of the last-import record."""
        return get_app_data_dir() / _UNDO_FILE

    def _save_undo_record(
        self, ids: List[int], source: str, retagged: List[list]
    ) -> None:
        """Remember what an import wrote, so it can be taken back.

        Args:
            ids: Ids of the inserted companies.
            source: Source value the batch was imported with.
            retagged: ``[company_id, old_source]`` of the known companies that
                were moved to *source*.
        """
        path = self._undo_path()
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(
                json.dumps({
                    "imported_at": datetime.now().isoformat(timespec="seconds"),
                    "source": source,
                    "ids": ids,
                    "retagged": retagged,
                }, ensure_ascii=False),
                encoding="utf-8",
            )
        except Exception as exc:
            logger.warning(f"Could not write undo record: {exc}")

    def _read_undo_record(self) -> Optional[dict]:
        """Return the last-import record, or None when there is none."""
        path = self._undo_path()
        if not path.exists():
            return None
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except Exception as exc:
            logger.warning(f"Could not read undo record: {exc}")
            return None
        return data if data.get("ids") or data.get("retagged") else None

    def _refresh_undo_button(self) -> None:
        """Enable the undo button only when there is something to undo."""
        record = self._read_undo_record()
        self._undo_btn.setEnabled(record is not None)
        if record:
            self._undo_btn.setToolTip(tr(K.import_.undo_tip).format(
                n=len(record.get("ids", [])),
                when=record.get("imported_at", "?"),
                source=record.get("source", "?"),
            ))

    def _on_undo(self) -> None:
        """Take the last import back, after confirmation.

        Deletes the companies it created and gives the companies it moved to
        its source their old source back.
        """
        record = self._read_undo_record()
        if not record or not self._confirm_undo(record):
            return
        ids = [int(i) for i in record.get("ids", [])]
        source = record.get("source", "")
        restore = [
            (int(cid), source, old) for cid, old in record.get("retagged") or []
        ]
        try:
            deleted, kept = self._companies.delete_imported_companies(ids)
            restored = len(self._companies.replace_company_sources(restore))
        except Exception as exc:
            logger.error(f"Undo failed: {exc}", exc_info=True)
            QMessageBox.critical(self, tr(K.common.error), str(exc))
            return

        try:
            self._undo_path().unlink(missing_ok=True)
        except Exception as exc:
            logger.warning(f"Could not clear undo record: {exc}")
        self._refresh_undo_button()
        if deleted or restored:
            self.db_changed.emit()

        self._log.append(
            f"Rueckgaengig: {deleted} Firmen geloescht, "
            f"{restored} alte Quelle(n) wiederhergestellt."
        )
        text = tr(K.import_.undo_done).format(deleted=deleted, kept=kept)
        if restore:
            text += "\n" + tr(K.import_.undo_done_retag).format(n=restored)
        QMessageBox.information(self, tr(K.common.success), text)

    def _confirm_undo(self, record: dict) -> bool:
        """Ask before undoing; return True when the user agreed.

        Args:
            record: The last-import record.
        """
        text = tr(K.import_.undo_confirm).format(
            n=len(record.get("ids") or []),
            when=record.get("imported_at", "?"),
            source=record.get("source", "?"),
        )
        retagged = record.get("retagged") or []
        if retagged:
            text += "\n\n" + tr(K.import_.undo_confirm_retag).format(n=len(retagged))
        answer = QMessageBox.question(
            self,
            tr(K.import_.undo),
            text,
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            QMessageBox.StandardButton.No,
        )
        return answer == QMessageBox.StandardButton.Yes

    # ------------------------------------------------------------------
    # Lifecycle
    # ------------------------------------------------------------------

    def stop_worker(self) -> None:
        """Stop a running worker - called when the window closes."""
        if self._worker is not None:
            self._worker.stop()
            self._worker.wait(3000)

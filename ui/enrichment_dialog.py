"""Non-modal dialog for database enrichment and validation tasks.

Opens as a separate window from the main application.
Can run simultaneously with email/form campaigns.

Tabs:
    Import (OSM)      — import companies from OpenStreetMap
    Import (E-Mails)  — turn bought e-mail addresses into enriched leads
                        (PostgreSQL only, and only when an app config is passed)
"""
from __future__ import annotations

import logging
from typing import Optional

from PyQt6.QtCore import Qt, pyqtSignal
from PyQt6.QtWidgets import (
    QCheckBox,
    QDialog,
    QFormLayout,
    QFrame,
    QGroupBox,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QMessageBox,
    QProgressBar,
    QPushButton,
    QTabWidget,
    QTextEdit,
    QVBoxLayout,
    QWidget,
)

from controllers.companies_controller import CompaniesController
from shared.i18n import tr
from shared.i18n_keys import K
from ui.tabs.email_import_tab import EmailImportTab
from ui.widgets.no_scroll_spinbox import NoScrollSpinBox
from workers.osm_import_worker import (
    DEFAULT_CATEGORIES,
    OSM_CATEGORIES,
    OsmImportConfig,
    OsmImportWorker,
)
from workers.worker_base import wait_and_release


logger = logging.getLogger(__name__)


class EnrichmentDialog(QDialog):
    """Non-modal DB enrichment window.

    Signals:
        db_changed: Emitted when a task finishes and the DB was modified,
                    so the caller can refresh statistics displays.
    """

    db_changed = pyqtSignal()

    def __init__(
        self,
        db_manager,
        parent: Optional[QWidget] = None,
        config=None,
    ) -> None:
        """Initialise the dialog.

        Args:
            db_manager: Connected ``Database``.
            parent: Optional parent widget.
            config: Application ConfigManager. Required by the e-mail lead
                import, whose scrape phase reads the Gemini settings from it —
                without one that tab is not offered.
        """
        super().__init__(parent)
        self._db = db_manager
        self._companies = CompaniesController(db_manager)
        self._app_config = config
        self._worker_osm: Optional[OsmImportWorker] = None

        self.setWindowTitle(tr(K.enrichment.dialog_title))
        self.setWindowFlags(
            Qt.WindowType.Window
            | Qt.WindowType.WindowCloseButtonHint
            | Qt.WindowType.WindowMinimizeButtonHint
        )
        self.setMinimumSize(700, 560)
        self.resize(820, 640)

        self._build_ui()

    # ------------------------------------------------------------------
    # Build UI
    # ------------------------------------------------------------------

    def _build_ui(self) -> None:
        layout = QVBoxLayout(self)
        layout.setContentsMargins(10, 10, 10, 10)
        layout.setSpacing(8)

        self._tabs = QTabWidget()
        self._tabs.addTab(self._build_osm_tab(), tr(K.enrichment.tab_import))

        # The lead import needs the app config for its Gemini phase.
        self.email_tab: Optional[EmailImportTab] = None
        if self._app_config is not None:
            self.email_tab = EmailImportTab(self._db, self._app_config, parent=self)
            self.email_tab.db_changed.connect(self.db_changed)
            self._tabs.addTab(
                self.email_tab, tr(K.import_.tab_title)
            )

        layout.addWidget(self._tabs)

        # Global close button
        self._close_btn = QPushButton(tr(K.common.close))
        self._close_btn.clicked.connect(self.close)
        self._close_btn.setFixedWidth(100)
        btn_row = QHBoxLayout()
        btn_row.addStretch()
        btn_row.addWidget(self._close_btn)
        layout.addLayout(btn_row)

    # ── Tab 1: OSM Import ─────────────────────────────────────────────

    @staticmethod
    def _make_log() -> QTextEdit:
        log = QTextEdit()
        log.setReadOnly(True)
        log.setLineWrapMode(QTextEdit.LineWrapMode.NoWrap)
        log.setMinimumHeight(130)
        log.setStyleSheet("font-family: monospace; font-size: 12px;")
        return log

    # ── Tab 2: OSM Import ─────────────────────────────────────────────

    def _build_osm_tab(self) -> QWidget:
        """Build the OSM company import tab."""
        widget = QWidget()
        vbox = QVBoxLayout(widget)
        vbox.setSpacing(8)

        # ── Search criteria ──────────────────────────────────────────
        search_grp = QGroupBox(tr(K.enrichment.osm_search_group))
        self._osm_search_grp = search_grp
        fl = QFormLayout(search_grp)
        self._osm_fl = fl
        fl.setSpacing(6)

        self._osm_plz = QTextEdit()
        self._osm_plz.setPlaceholderText(
            tr(K.enrichment.osm_plz_ph)
        )
        self._osm_plz.setFixedHeight(80)
        fl.addRow(tr(K.enrichment.osm_plz_list), self._osm_plz)

        country_row = QHBoxLayout()
        self._osm_country = QLineEdit()
        self._osm_country.setPlaceholderText(tr(K.enrichment.osm_country_ph))
        self._osm_country.setFixedWidth(40)
        self._osm_country.setMaxLength(2)
        country_row.addWidget(self._osm_country)
        country_row.addStretch()
        fl.addRow(tr(K.enrichment.osm_country), country_row)

        misc_row = QHBoxLayout()
        self._osm_delay = NoScrollSpinBox()
        self._osm_delay.setRange(1, 60)
        self._osm_delay.setValue(3)
        self._osm_delay.setSuffix(" s")
        self._osm_delay.setFixedWidth(70)
        misc_row.addWidget(self._osm_delay)
        misc_row.addSpacing(16)
        self._osm_skip_existing = QCheckBox(
            tr(K.enrichment.osm_skip_existing)
        )
        self._osm_skip_existing.setChecked(True)
        misc_row.addWidget(self._osm_skip_existing)
        misc_row.addStretch()
        fl.addRow(tr(K.enrichment.osm_delay), misc_row)

        admin_row = QHBoxLayout()
        self._osm_admin_level = NoScrollSpinBox()
        self._osm_admin_level.setRange(3, 10)
        self._osm_admin_level.setValue(6)
        self._osm_admin_level.setFixedWidth(55)
        self._osm_admin_level.setToolTip(
            "OSM admin_level used to split the country into sub-regions.\n"
            "6 = Landkreise (Germany), 4 = Bundesländer, 8 = Gemeinden."
        )
        admin_row.addWidget(self._osm_admin_level)
        admin_row.addStretch()
        fl.addRow(
            tr(K.enrichment.osm_admin_level),
            admin_row,
        )

        info = QLabel(tr(K.enrichment.osm_info))
        info.setStyleSheet("color: #888; font-size: 11px;")
        info.setWordWrap(True)
        self._osm_info_lbl = info
        fl.addRow("", info)

        vbox.addWidget(search_grp)

        # ── Categories ───────────────────────────────────────────────
        cat_grp = QGroupBox(tr(K.enrichment.osm_categories_group))
        self._osm_cat_grp = cat_grp
        cat_layout = QVBoxLayout(cat_grp)

        _cat_labels: dict[str, str] = {
            "office_biz":   tr(K.enrichment.osm_cat_office_biz),
            "shop":         tr(K.enrichment.osm_cat_shop),
            "craft":        tr(K.enrichment.osm_cat_craft),
            "restaurant":   tr(K.enrichment.osm_cat_restaurant),
            "hotel":        tr(K.enrichment.osm_cat_hotel),
            "medical":      tr(K.enrichment.osm_cat_medical),
            "sports":       tr(K.enrichment.osm_cat_sports),
            "industrial":   tr(K.enrichment.osm_cat_industrial),
            "office_legal": tr(K.enrichment.osm_cat_office_legal),
            "gov_office":   tr(K.enrichment.osm_cat_gov_office),
            "gov_public":   tr(K.enrichment.osm_cat_gov_public),
        }

        # Quick-select row
        quick_row = QHBoxLayout()
        self._osm_cat_all = QCheckBox(
            tr(K.enrichment.osm_cat_all)
        )
        self._osm_cat_no_legal = QCheckBox(
            tr(K.enrichment.osm_cat_no_legal)
        )
        self._osm_cat_all.setStyleSheet("font-weight: bold;")
        self._osm_cat_no_legal.setStyleSheet("font-weight: bold;")
        quick_row.addWidget(self._osm_cat_all)
        quick_row.addWidget(self._osm_cat_no_legal)
        quick_row.addStretch()
        cat_layout.addLayout(quick_row)

        # Separator line
        sep = QFrame()
        sep.setFrameShape(QFrame.Shape.HLine)
        sep.setStyleSheet("color: #444;")
        cat_layout.addWidget(sep)

        # Individual category checkboxes
        self._osm_cat_checks: dict[str, QCheckBox] = {}
        row_widget: Optional[QHBoxLayout] = None
        for i, (key, label) in enumerate(_cat_labels.items()):
            if i % 4 == 0:
                row_widget = QHBoxLayout()
                cat_layout.addLayout(row_widget)
            chk = QCheckBox(label)
            chk.setChecked(key in DEFAULT_CATEGORIES)
            self._osm_cat_checks[key] = chk
            if row_widget is not None:
                row_widget.addWidget(chk)

        if row_widget is not None:
            row_widget.addStretch()

        # Wire quick-select logic
        self._osm_cat_all.clicked.connect(self._on_cat_all_clicked)
        self._osm_cat_no_legal.clicked.connect(self._on_cat_no_legal_clicked)
        for chk in self._osm_cat_checks.values():
            chk.clicked.connect(self._on_individual_cat_clicked)

        vbox.addWidget(cat_grp)

        # ── Controls + progress ──────────────────────────────────────
        ctrl_row = QHBoxLayout()
        self._osm_run_btn = QPushButton(f"▶  {tr(K.enrichment.run_btn)}")
        self._osm_run_btn.setMinimumWidth(110)
        self._osm_run_btn.setStyleSheet("QPushButton { font-weight: bold; }")
        self._osm_run_btn.clicked.connect(self._on_run_osm)

        self._osm_stop_btn = QPushButton(f"■  {tr(K.enrichment.stop_btn)}")
        self._osm_stop_btn.setMinimumWidth(90)
        self._osm_stop_btn.setEnabled(False)
        self._osm_stop_btn.clicked.connect(self._on_stop_osm)

        self._osm_progress = QProgressBar()
        self._osm_progress.setRange(0, 100)
        self._osm_progress.setValue(0)
        self._osm_progress.setTextVisible(True)
        self._osm_progress.setFormat("%v / %m")

        ctrl_row.addWidget(self._osm_run_btn)
        ctrl_row.addWidget(self._osm_stop_btn)
        ctrl_row.addWidget(self._osm_progress)
        vbox.addLayout(ctrl_row)

        self._osm_stats = QLabel("")
        self._osm_stats.setStyleSheet("color: #aaa; font-size: 12px;")
        vbox.addWidget(self._osm_stats)

        self._osm_log = self._make_log()
        vbox.addWidget(self._osm_log)

        return widget

    # ------------------------------------------------------------------
    # i18n
    # ------------------------------------------------------------------

    def retranslate(self) -> None:
        """Retranslate all static text in the dialog (called on language change)."""
        self.setWindowTitle(tr(K.enrichment.dialog_title))
        self._tabs.setTabText(0, tr(K.enrichment.tab_import))
        if self.email_tab is not None:
            self._tabs.setTabText(
                self._tabs.indexOf(self.email_tab),
                tr(K.import_.tab_title),
            )
            self.email_tab.retranslate()
        self._close_btn.setText(tr(K.common.close))

        # OSM Search Criteria group
        self._osm_search_grp.setTitle(tr(K.enrichment.osm_search_group))

        _form_labels = [
            tr(K.enrichment.osm_plz_list),
            tr(K.enrichment.osm_country),
            tr(K.enrichment.osm_delay),
            tr(K.enrichment.osm_admin_level),
        ]
        for i, text in enumerate(_form_labels):
            item = self._osm_fl.itemAt(i, QFormLayout.ItemRole.LabelRole)
            if item and item.widget():
                item.widget().setText(text)

        self._osm_plz.setPlaceholderText(tr(K.enrichment.osm_plz_ph))
        self._osm_country.setPlaceholderText(tr(K.enrichment.osm_country_ph))
        self._osm_skip_existing.setText(
            tr(K.enrichment.osm_skip_existing)
        )
        self._osm_info_lbl.setText(tr(K.enrichment.osm_info))

        # OSM Categories group
        self._osm_cat_grp.setTitle(tr(K.enrichment.osm_categories_group))
        self._osm_cat_all.setText(tr(K.enrichment.osm_cat_all))
        self._osm_cat_no_legal.setText(
            tr(K.enrichment.osm_cat_no_legal)
        )

        _cat_i18n: dict[str, str] = {
            "office_biz":   K.enrichment.osm_cat_office_biz,
            "shop":         K.enrichment.osm_cat_shop,
            "craft":        K.enrichment.osm_cat_craft,
            "restaurant":   K.enrichment.osm_cat_restaurant,
            "hotel":        K.enrichment.osm_cat_hotel,
            "medical":      K.enrichment.osm_cat_medical,
            "sports":       K.enrichment.osm_cat_sports,
            "industrial":   K.enrichment.osm_cat_industrial,
            "office_legal": K.enrichment.osm_cat_office_legal,
            "gov_office":   K.enrichment.osm_cat_gov_office,
            "gov_public":   K.enrichment.osm_cat_gov_public,
        }
        for key, i18n_key in _cat_i18n.items():
            chk = self._osm_cat_checks.get(key)
            if chk:
                chk.setText(tr(i18n_key))

        self._osm_run_btn.setText(f"▶  {tr(K.enrichment.run_btn)}")
        self._osm_stop_btn.setText(f"■  {tr(K.enrichment.stop_btn)}")

    # ------------------------------------------------------------------
    # Category quick-select handlers
    # ------------------------------------------------------------------

    _EXCLUDED_KEYS = frozenset({"office_legal", "gov_office", "gov_public"})

    def _on_cat_all_clicked(self) -> None:
        """Select 'All' preset — uncheck and disable individual category boxes."""
        self._osm_cat_no_legal.setChecked(False)
        for chk in self._osm_cat_checks.values():
            chk.setChecked(False)
            chk.setEnabled(not self._osm_cat_all.isChecked())

    def _on_cat_no_legal_clicked(self) -> None:
        """Select 'All excl. legal & gov' preset — uncheck and disable individual boxes."""
        self._osm_cat_all.setChecked(False)
        for chk in self._osm_cat_checks.values():
            chk.setChecked(False)
            chk.setEnabled(not self._osm_cat_no_legal.isChecked())

    def _on_individual_cat_clicked(self) -> None:
        """Deselect both presets when the user manually toggles a category."""
        self._osm_cat_all.setChecked(False)
        self._osm_cat_no_legal.setChecked(False)
        for chk in self._osm_cat_checks.values():
            chk.setEnabled(True)

    # ------------------------------------------------------------------
    # OSM import event handlers
    # ------------------------------------------------------------------

    def _on_run_osm(self) -> None:
        """Start the OSM import worker."""
        if self._worker_osm and self._worker_osm.isRunning():
            return

        plz_raw = self._osm_plz.toPlainText()
        plz_list = [
            p.strip()
            for p in plz_raw.replace("\n", ",").split(",")
            if p.strip() and p.strip().isdigit() and len(p.strip()) <= 5
        ]
        country = self._osm_country.text().strip().upper()

        if not plz_list and not country:
            self._osm_log.append("❌ Enter at least one PLZ or a country code.")
            return

        if self._osm_cat_all.isChecked():
            categories = list(OSM_CATEGORIES.keys())
        elif self._osm_cat_no_legal.isChecked():
            categories = list(DEFAULT_CATEGORIES)
        else:
            categories = [k for k, chk in self._osm_cat_checks.items() if chk.isChecked()]
        if not categories:
            self._osm_log.append("❌ Select at least one category.")
            return

        # Pre-import deduplication guard: warn if the area already has data.
        try:
            existing = self._companies.count_companies_with_filters(
                filter_plz_list=plz_list or None,
                filter_countries=[country] if (country and not plz_list) else None,
            )
            if existing > 0:
                reply = QMessageBox.question(
                    self,
                    tr(K.enrichment.osm_dup_title),
                    tr(K.enrichment.osm_dup_text).format(count=existing),
                    QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
                    QMessageBox.StandardButton.No,
                )
                if reply != QMessageBox.StandardButton.Yes:
                    return
        except Exception:
            pass  # Don't block import if the count query fails

        config = OsmImportConfig(
            plz_list=plz_list,
            country=country,
            categories=categories,
            delay=float(self._osm_delay.value()),
            skip_existing=self._osm_skip_existing.isChecked(),
            admin_level=self._osm_admin_level.value(),
        )

        self._osm_log.clear()
        self._osm_progress.setValue(0)
        self._osm_progress.setMaximum(0)
        self._osm_run_btn.setEnabled(False)
        self._osm_stop_btn.setEnabled(True)

        self._worker_osm = OsmImportWorker(config, self._db)
        self._worker_osm.progress.connect(
            lambda cur, tot: (
                self._osm_progress.setMaximum(tot),
                self._osm_progress.setValue(cur),
            )
        )
        self._worker_osm.log_line.connect(self._osm_log.append)
        self._worker_osm.stats_updated.connect(self._on_osm_stats)
        self._worker_osm.finished_stats.connect(self._on_osm_finished)
        # Safe disposal: release the worker reference only after the QThread
        # has truly stopped (built-in finished), not from _on_osm_finished.
        wait_and_release(
            self._worker_osm, on_released=lambda: setattr(self, "_worker_osm", None)
        )
        self._worker_osm.start()

    def _on_stop_osm(self) -> None:
        if self._worker_osm:
            self._worker_osm.stop()

    def _on_osm_stats(self, stats: dict) -> None:
        parts = [
            f"Found: {stats.get('found', 0)}",
            f"Saved: {stats.get('saved', 0)}",
            f"Skipped: {stats.get('skipped', 0)}",
            f"Errors: {stats.get('errors', 0)}",
        ]
        self._osm_stats.setText("  |  ".join(parts))

    def _on_osm_finished(self, stats: dict) -> None:
        self._osm_run_btn.setEnabled(True)
        self._osm_stop_btn.setEnabled(False)
        if self._osm_progress.maximum() > 0:
            self._osm_progress.setValue(self._osm_progress.maximum())
        self._on_osm_stats(stats)
        self._osm_log.append("\n✓ Finished")
        if stats.get("saved", 0) > 0:
            self.db_changed.emit()
        # Worker reference is released by wait_and_release on QThread.finished,
        # not here — the thread may still be unwinding when finished_stats fires.

    # ------------------------------------------------------------------
    # Close event
    # ------------------------------------------------------------------

    def closeEvent(self, event) -> None:
        """Stop any running worker before closing."""
        if self._worker_osm and self._worker_osm.isRunning():
            self._worker_osm.stop()
            self._worker_osm.wait(3000)
        if self.email_tab is not None:
            self.email_tab.stop_worker()
        super().closeEvent(event)

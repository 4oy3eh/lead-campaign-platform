"""DB Tools — AI Enricher tab.

Shared controls (filter, dry-run, re-validate, progress, log) at top.
Tasks split into two sub-tabs:
  Validators   — CEO Validator (Germany)
  Enrichment   — Contact Form Finder, Website Finder, CEO Extractor (Impressum)

Only one enrichment worker can run at a time; all Run buttons lock while active.
"""
from __future__ import annotations

import logging
import time
from typing import Optional

from PyQt6.QtCore import QTimer, QUrl, pyqtSignal
from PyQt6.QtGui import QDesktopServices, QFont
from PyQt6.QtWidgets import (
    QCheckBox,
    QGroupBox,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QListWidget,
    QMessageBox,
    QProgressBar,
    QPushButton,
    QScrollArea,
    QTabWidget,
    QTextEdit,
    QVBoxLayout,
    QWidget,
)

from controllers.companies_controller import CompaniesController
from shared.paths import get_resource_path
from shared.i18n import tr
from shared.i18n_keys import K
from shared.llm.client import make_llm
from ui.widgets.no_scroll_spinbox import NoScrollDoubleSpinBox
from ui.widgets.campaign_filter_widget import _parse_plz
from ui.widgets.settings_group import save_settings
from ui.widgets.tag_input_widget import TagInputWidget
from ui.widgets.wz_pipeline_group import WZPipelineGroup
from workers.enrichment_worker import EnrichmentConfig, EnrichmentMode, EnrichmentWorker
from workers.llm_status import key_list_rows

logger = logging.getLogger(__name__)


# ---------------------------------------------------------------------------
# Per-task descriptors
# ---------------------------------------------------------------------------

# Sub-tab key → list of task dicts
_VALIDATOR_TASKS = [
    {
        "key": "junk_website",
        "mode": EnrichmentMode.VALIDATORS,
        "enabled_validators": ["junk_website"],
        "title_key": K.enrichment.section_junk_validator,
        "show_confidence": False,
    },
    {
        "key": "ceo_validator",
        "mode": EnrichmentMode.CEO_VALIDATE,
        "title_key": K.enrichment.section_ceo_validator,
        "prompt_file": "prompts/ceo_validation.txt",
        "show_confidence": True,
    },
]

_ENRICHMENT_TASKS = [
    {
        "key": "unified_enrichment",
        "mode": None,
        "title_key": K.enrichment.section_unified,
        "prompt_file": None,
        "show_confidence": False,
        "is_unified": True,
    },
    {
        "key": "contact_forms",
        "mode": EnrichmentMode.CONTACT_FORMS,
        "title_key": K.enrichment.section_contact_forms,
        "prompt_file": "prompts/contact_analyze_form.txt",
        "show_confidence": False,
    },
    {
        "key": "website_finder",
        "mode": EnrichmentMode.WEBSITE_FINDER,
        "title_key": K.enrichment.section_website_finder,
        "prompt_file": "prompts/website_finder.txt",
        "show_confidence": False,
    },
    {
        "key": "ceo_extractor",
        "mode": EnrichmentMode.CEO_EXTRACT,
        "title_key": K.enrichment.section_ceo_extractor,
        "prompt_file": "prompts/ceo_extraction.txt",
        "show_confidence": False,
    },
    {
        "key": "ceo_finder",
        "mode": EnrichmentMode.CEO_FIND,
        "title_key": K.enrichment.section_ceo_finder,
        "prompt_file": "prompts/ceo_from_page.txt",
        "show_confidence": True,
    },
    {
        "key": "email_finder",
        "mode": EnrichmentMode.EMAIL_FIND,
        "title_key": K.enrichment.section_email_finder,
        "prompt_file": None,
        "show_confidence": False,
    },
    {
        "key": "industry_classify",
        "mode": EnrichmentMode.INDUSTRY_CLASSIFY,
        "title_key": K.enrichment.section_industry_classify,
        "prompt_file": "prompts/industry_classification.txt",
        "show_confidence": False,
    },
]

_ALL_TASKS = _VALIDATOR_TASKS + _ENRICHMENT_TASKS


class EnrichmentTab(QWidget):
    """AI Enricher tab: shared filter + progress, tasks split into two sub-tabs.

    Signals:
        db_changed: Emitted when a task finishes and may have modified the DB.
    """

    db_changed = pyqtSignal()

    def __init__(self, db_manager, config, parent: Optional[QWidget] = None) -> None:
        """Initialise the tab.

        Args:
            db_manager: Database (already connected).
            config: ConfigManager instance.
            parent: Optional parent widget.
        """
        super().__init__(parent)
        self._db = db_manager
        self._companies = CompaniesController(db_manager)
        self._config = config
        self._active_worker: Optional[EnrichmentWorker] = None
        self._active_task_key: Optional[str] = None

        # Per-task UI references keyed by task["key"]
        self._run_btns: dict[str, QPushButton] = {}
        self._stop_btns: dict[str, QPushButton] = {}
        self._stats_labels: dict[str, QLabel] = {}
        self._confidence_spins: dict[str, NoScrollDoubleSpinBox] = {}
        self._task_groups: dict[str, QGroupBox] = {}
        self._edit_prompt_btns: dict[str, QPushButton] = {}
        self._confidence_labels: dict[str, QLabel] = {}
        self._task_notes: dict[str, QLabel] = {}
        # Website finder: Google search for this run (paid; off at start, never saved).
        self._web_search_check: Optional[QCheckBox] = None

        # Shared controls (assigned in _setup_ui)
        self._filter_group: Optional[QGroupBox] = None
        self._filter_sources: Optional[TagInputWidget] = None
        self._filter_plz: Optional[QLineEdit] = None
        self._plz_label: Optional[QLabel] = None
        self._foerder_plz_btn: Optional[QPushButton] = None
        self._plz_timer: Optional[QTimer] = None
        self._country_label: Optional[QLabel] = None
        self._industry_label: Optional[QLabel] = None
        self._source_label: Optional[QLabel] = None
        self._companies_label: Optional[QLabel] = None
        self._filter_countries: Optional[TagInputWidget] = None
        self._filter_industries: Optional[TagInputWidget] = None
        self._count_label: Optional[QLabel] = None
        self._dry_run_check: Optional[QCheckBox] = None
        self._revalidate_check: Optional[QCheckBox] = None
        self._progress_group: Optional[QGroupBox] = None
        self._progress_bar: Optional[QProgressBar] = None
        self._progress_label: Optional[QLabel] = None
        self._shared_log: Optional[QTextEdit] = None
        self._task_tabs: Optional[QTabWidget] = None

        # Night batch (Gemini Batch API)
        self._batch_group: Optional[QGroupBox] = None
        self._batch_note: Optional[QLabel] = None
        self._batch_status_label: Optional[QLabel] = None
        self._batch_submit_btn: Optional[QPushButton] = None
        self._batch_collect_btn: Optional[QPushButton] = None
        self._batch_reset_btn: Optional[QPushButton] = None
        self._batch_auto_check: Optional[QCheckBox] = None
        self._batch_auto_timer: Optional[QTimer] = None

        # WZ 2025 + contacts pipeline (PostgreSQL only)
        self._wz_group: Optional[WZPipelineGroup] = None

        # Key management
        self._keys_group: Optional[QGroupBox] = None
        self._key_list: Optional[QListWidget] = None

        self._setup_ui()
        self._refresh_count()

        self._key_timer = QTimer(self)
        self._key_timer.timeout.connect(self._refresh_key_list)
        self._key_timer.start(5000)

        # Night-batch auto-cycle: a SELF-RESCHEDULING single-shot timer. After
        # each tick it picks the next delay from the session state (fast while
        # there is room to submit, slower while waiting on running jobs, long
        # when the DB is exhausted) — far quicker than a fixed interval, which
        # idled 10 min even though the queue drained in ~1. Active only while
        # the checkbox is ticked; its state is persisted across restarts.
        self._batch_auto_timer = QTimer(self)
        self._batch_auto_timer.setSingleShot(True)
        self._batch_auto_timer.timeout.connect(self._on_batch_auto_tick)
        # Auto-cycle restored as enabled: only RESUME an already-open session
        # (finish collecting it). A brand-new submit is never auto-started on
        # launch — a fresh run begins only on an explicit Submit/Collect press.
        if self._batch_auto_check is not None and self._batch_auto_check.isChecked():
            try:
                from workers.batch_enrichment_worker import load_open_session
                if load_open_session() is not None:
                    self._schedule_auto_tick(5)
            except Exception as exc:
                logger.warning(f"Batch auto-cycle restore check failed: {exc}")

    # ------------------------------------------------------------------
    # Public API
    # ------------------------------------------------------------------

    def is_busy(self) -> bool:
        """True while an enrichment, a night batch or a validator run of this tab runs."""
        return self._active_worker is not None and self._active_worker.isRunning()

    def set_db(self, db_manager) -> None:
        """Replace the DB manager (called on reconnect).

        Args:
            db_manager: New DB manager instance.
        """
        self._db = db_manager
        self._companies.set_db(db_manager)
        if self._filter_countries is not None:
            self._filter_countries.set_db(db_manager, "country")
        if self._filter_industries is not None:
            self._filter_industries.set_db(db_manager, "industry")
        if self._filter_sources is not None:
            self._filter_sources.set_db(db_manager, "source")
        if self._wz_group is not None:
            self._wz_group.set_db(db_manager)
        self._refresh_count()

    def prefill_source(self, source: str) -> None:
        """Set the source filter to *source* and refresh the affected count.

        Called right after an Excel import so the freshly imported batch can be
        enriched without retyping its source - the filter matches the source
        exactly, and a typo here would silently enrich nothing.

        Args:
            source: Source value to filter on. Empty clears the filter.
        """
        if self._filter_sources is None:
            return
        self._filter_sources.set_tags([source] if source else [])
        self._refresh_count()

    def reset_for_profile(self) -> None:
        """Called by MainWindow when the user switches profile."""

    def retranslate(self) -> None:
        """Refresh all translatable strings (called on language change)."""
        # Filter section
        if self._filter_group:
            self._filter_group.setTitle(tr(K.enrichment.filter_section))
        if self._country_label:
            self._country_label.setText(tr(K.campaign_filter.country))
        if self._industry_label:
            self._industry_label.setText(tr(K.campaign_filter.industry))
        if self._source_label:
            self._source_label.setText(tr(K.campaign_filter.source))
        if self._plz_label:
            self._plz_label.setText(tr(K.campaign_filter.plz_list))
        if self._foerder_plz_btn:
            self._foerder_plz_btn.setText(
                tr(K.enrichment.foerder_plz_btn)
            )
        if self._companies_label:
            self._companies_label.setText(tr(K.enrichment.companies))
        if self._dry_run_check:
            self._dry_run_check.setText(tr(K.enrichment.dry_run))
        if self._revalidate_check:
            self._revalidate_check.setText(
                tr(K.enrichment.revalidate)
            )
            self._revalidate_check.setToolTip(
                tr(K.enrichment.revalidate_tip)
            )

        # Progress section
        if self._progress_group:
            self._progress_group.setTitle(tr(K.enrichment.progress_section))
        if self._progress_label and self._active_worker is None:
            self._progress_label.setText(tr(K.enrichment.status_idle))

        # Task sub-tabs
        if self._task_tabs:
            self._task_tabs.setTabText(0, tr(K.enrichment.subtab_validators))
            self._task_tabs.setTabText(1, tr(K.enrichment.subtab_enrichment))

        # Task groups + buttons
        for task in _ALL_TASKS:
            key = task["key"]
            grp = self._task_groups.get(key)
            if grp:
                grp.setTitle(tr(task["title_key"]))
            run_btn = self._run_btns.get(key)
            if run_btn:
                run_btn.setText(f"▶  {tr(K.enrichment.run_btn)}")
            stop_btn = self._stop_btns.get(key)
            if stop_btn:
                stop_btn.setText(f"■  {tr(K.enrichment.stop_btn)}")
            edit_btn = self._edit_prompt_btns.get(key)
            if edit_btn:
                edit_btn.setText(tr(K.enrichment.edit_prompt_btn))
            conf_lbl = self._confidence_labels.get(key)
            if conf_lbl:
                conf_lbl.setText(tr(K.enrichment.confidence_label))
            note = self._task_notes.get(key)
            if note:
                if key == "ceo_validator":
                    note.setText(tr(K.enrichment.ceo_germany_note))
                elif key == "ceo_finder":
                    note.setText(tr(K.enrichment.ceo_other_countries_note))
        if self._web_search_check:
            self._web_search_check.setText(tr(K.enrichment.website_finder_google_search))

        # Night batch section
        if self._batch_group:
            self._batch_group.setTitle(
                tr(K.enrichment.section_night_batch)
            )
        if self._batch_note:
            self._batch_note.setText(
                tr(K.enrichment.night_batch_note)
            )
        if self._batch_submit_btn:
            self._batch_submit_btn.setText(
                f"🌙  {tr(K.enrichment.night_batch_submit_btn)}"
            )
        if self._batch_collect_btn:
            self._batch_collect_btn.setText(
                f"📥  {tr(K.enrichment.night_batch_collect_btn)}"
            )
        if self._batch_auto_check:
            self._batch_auto_check.setText(
                tr(K.enrichment.night_batch_auto)
            )
        if "night_batch" in self._stop_btns:
            self._stop_btns["night_batch"].setText(
                f"■  {tr(K.enrichment.stop_btn)}"
            )
        if self._batch_reset_btn:
            self._batch_reset_btn.setText(
                f"🗑  {tr(K.enrichment.night_batch_reset_btn)}"
            )
        self._refresh_batch_status()
        if self._wz_group is not None:
            self._wz_group.retranslate()

        # API keys section
        if self._keys_group:
            self._keys_group.setTitle(tr(K.settings.llm_group))

    # ------------------------------------------------------------------
    # UI construction
    # ------------------------------------------------------------------

    def _setup_ui(self) -> None:
        outer = QVBoxLayout(self)
        outer.setContentsMargins(0, 0, 0, 0)

        scroll = QScrollArea()
        scroll.setWidgetResizable(True)
        outer.addWidget(scroll)

        container = QWidget()
        scroll.setWidget(container)
        layout = QVBoxLayout(container)
        layout.setContentsMargins(8, 8, 8, 8)
        layout.setSpacing(8)

        layout.addWidget(self._build_filter_section())
        layout.addWidget(self._build_progress_section())
        layout.addWidget(self._build_task_tabs())
        layout.addWidget(self._build_keys_section())
        layout.addStretch()

    def _build_filter_section(self) -> QGroupBox:
        """Build the shared filter section with country filter and live count.

        Returns:
            QGroupBox with country tag input, company count, and shared options.
        """
        group = QGroupBox(tr(K.enrichment.filter_section))
        self._filter_group = group
        vbox = QVBoxLayout(group)
        vbox.setSpacing(6)

        country_row = QHBoxLayout()
        self._country_label = QLabel(tr(K.campaign_filter.country))
        country_row.addWidget(self._country_label)
        self._filter_countries = TagInputWidget()
        if self._db is not None:
            self._filter_countries.set_db(self._db, "country")
        self._filter_countries.tags_changed.connect(self._refresh_count)
        country_row.addWidget(self._filter_countries, 1)
        country_row.addSpacing(12)
        self._companies_label = QLabel(tr(K.enrichment.companies))
        country_row.addWidget(self._companies_label)
        self._count_label = QLabel("—")
        self._count_label.setStyleSheet("color: #aaa; font-size: 12px; min-width: 50px;")
        country_row.addWidget(self._count_label)
        vbox.addLayout(country_row)

        industry_row = QHBoxLayout()
        self._industry_label = QLabel(tr(K.campaign_filter.industry))
        industry_row.addWidget(self._industry_label)
        self._filter_industries = TagInputWidget()
        if self._db is not None:
            self._filter_industries.set_db(self._db, "industry")
        self._filter_industries.tags_changed.connect(self._refresh_count)
        industry_row.addWidget(self._filter_industries, 1)
        vbox.addLayout(industry_row)

        source_row = QHBoxLayout()
        self._source_label = QLabel(tr(K.campaign_filter.source))
        source_row.addWidget(self._source_label)
        self._filter_sources = TagInputWidget()
        if self._db is not None:
            self._filter_sources.set_db(self._db, "source")
        self._filter_sources.tags_changed.connect(self._refresh_count)
        source_row.addWidget(self._filter_sources, 1)
        vbox.addLayout(source_row)

        plz_row = QHBoxLayout()
        self._plz_label = QLabel(tr(K.campaign_filter.plz_list))
        plz_row.addWidget(self._plz_label)
        self._filter_plz = QLineEdit()
        self._filter_plz.setPlaceholderText(tr(K.campaign_filter.plz_ph))
        self._filter_plz.setToolTip(
            tr(K.campaign_filter.plz_list_tip)
        )
        self._plz_timer = QTimer(self)
        self._plz_timer.setSingleShot(True)
        self._plz_timer.setInterval(600)
        self._plz_timer.timeout.connect(self._refresh_count)
        self._filter_plz.textChanged.connect(self._plz_timer.start)
        plz_row.addWidget(self._filter_plz, 1)

        # One-click preset: load the 80 % subsidy-region (Fördergebiet) PLZ list
        # into the shared filter — the night batch then targets those first.
        foerder_btn = QPushButton(
            tr(K.enrichment.foerder_plz_btn)
        )
        foerder_btn.setToolTip(
            tr(K.enrichment.foerder_plz_tip)
        )
        foerder_btn.clicked.connect(self._on_load_foerder_plz)
        self._foerder_plz_btn = foerder_btn
        plz_row.addWidget(foerder_btn)
        vbox.addLayout(plz_row)

        opts_row = QHBoxLayout()
        self._dry_run_check = QCheckBox(tr(K.enrichment.dry_run))
        self._revalidate_check = QCheckBox(
            tr(K.enrichment.revalidate)
        )
        self._revalidate_check.setToolTip(
            tr(K.enrichment.revalidate_tip)
        )
        opts_row.addWidget(self._dry_run_check)
        opts_row.addSpacing(20)
        opts_row.addWidget(self._revalidate_check)
        opts_row.addStretch()
        vbox.addLayout(opts_row)

        return group

    def _build_progress_section(self) -> QGroupBox:
        """Build the shared progress bar, status label, and log.

        Returns:
            QGroupBox with progress bar, status label, and log output.
        """
        group = QGroupBox(tr(K.enrichment.progress_section))
        self._progress_group = group
        vbox = QVBoxLayout(group)
        vbox.setSpacing(4)

        self._progress_bar = QProgressBar()
        self._progress_bar.setValue(0)
        self._progress_bar.setTextVisible(True)
        self._progress_bar.setFormat("%v / %m")
        vbox.addWidget(self._progress_bar)

        self._progress_label = QLabel(tr(K.enrichment.status_idle))
        self._progress_label.setStyleSheet("color: gray; font-size: 11px;")
        vbox.addWidget(self._progress_label)

        self._shared_log = QTextEdit()
        self._shared_log.setReadOnly(True)
        self._shared_log.setMaximumHeight(110)
        mono = QFont("Courier New", 9)
        mono.setStyleHint(QFont.StyleHint.Monospace)
        self._shared_log.setFont(mono)
        vbox.addWidget(self._shared_log)

        return group

    def _build_task_tabs(self) -> QTabWidget:
        """Build a QTabWidget with Validators and Enrichment sub-tabs.

        Returns:
            QTabWidget with two tabs containing task groups.
        """
        tabs = QTabWidget()
        self._task_tabs = tabs
        tabs.addTab(
            self._build_tasks_page(_VALIDATOR_TASKS),
            tr(K.enrichment.subtab_validators),
        )
        tabs.addTab(
            self._build_tasks_page(_ENRICHMENT_TASKS, with_batch=True),
            tr(K.enrichment.subtab_enrichment),
        )
        return tabs

    def _build_tasks_page(self, tasks: list, with_batch: bool = False) -> QWidget:
        """Build a scrollable page containing task groups.

        Args:
            tasks: List of task descriptor dicts.
            with_batch: When True, append the Night Batch group after the tasks.

        Returns:
            QWidget containing a QVBoxLayout of task groups.
        """
        page = QWidget()
        vbox = QVBoxLayout(page)
        vbox.setSpacing(6)
        vbox.setContentsMargins(4, 4, 4, 4)

        for task in tasks:
            vbox.addWidget(self._build_task_group(task))

        if with_batch:
            vbox.addWidget(self._build_batch_group())
            self._wz_group = WZPipelineGroup(
                self._db, self._config, self._shared_filter, parent=self)
            vbox.addWidget(self._wz_group)

        vbox.addStretch()
        return page

    def _build_batch_group(self) -> QGroupBox:
        """Build the Night Batch group (Gemini Batch API, 50 % token cost).

        Returns:
            QGroupBox with session status, Submit / Collect / Stop buttons.
        """
        group = QGroupBox(
            tr(K.enrichment.section_night_batch)
        )
        self._batch_group = group
        self._task_groups["night_batch"] = group
        vbox = QVBoxLayout(group)
        vbox.setSpacing(4)

        note = QLabel(
            tr(K.enrichment.night_batch_note)
        )
        note.setWordWrap(True)
        note.setStyleSheet("color: gray; font-size: 11px;")
        self._batch_note = note
        vbox.addWidget(note)

        self._batch_status_label = QLabel("")
        self._batch_status_label.setStyleSheet("font-size: 11px;")
        vbox.addWidget(self._batch_status_label)

        ctrl_row = QHBoxLayout()

        auto_check = QCheckBox(
            tr(K.enrichment.night_batch_auto)
        )
        auto_check.setToolTip(
            tr(K.enrichment.night_batch_auto_tip)
        )
        # Restore persisted state; re-arm/stop the timer when toggled.
        auto_check.setChecked(self._config.settings.gemini.batch_auto_enabled)
        auto_check.toggled.connect(self._on_batch_auto_toggled)
        self._batch_auto_check = auto_check
        ctrl_row.addWidget(auto_check)
        ctrl_row.addStretch()

        submit_btn = QPushButton(
            f"🌙  {tr(K.enrichment.night_batch_submit_btn)}"
        )
        submit_btn.setStyleSheet("QPushButton { font-weight: bold; }")
        submit_btn.clicked.connect(lambda _c: self._start_batch_worker(submit=True))
        self._batch_submit_btn = submit_btn
        self._run_btns["batch_submit"] = submit_btn
        ctrl_row.addWidget(submit_btn)

        collect_btn = QPushButton(
            f"📥  {tr(K.enrichment.night_batch_collect_btn)}"
        )
        collect_btn.setStyleSheet("QPushButton { font-weight: bold; }")
        collect_btn.clicked.connect(lambda _c: self._start_batch_worker(submit=False))
        self._batch_collect_btn = collect_btn
        self._run_btns["batch_collect"] = collect_btn
        ctrl_row.addWidget(collect_btn)

        stop_btn = QPushButton(f"■  {tr(K.enrichment.stop_btn)}")
        stop_btn.setFixedWidth(90)
        stop_btn.setEnabled(False)
        stop_btn.clicked.connect(lambda _c: self._on_stop("night_batch"))
        self._stop_btns["night_batch"] = stop_btn
        ctrl_row.addWidget(stop_btn)

        vbox.addLayout(ctrl_row)

        # Maintenance row: hard-reset the on-disk batch sessions. Needed when
        # heavy pre-fix chunks block an install from starting a fresh run.
        maint_row = QHBoxLayout()
        maint_row.addStretch()
        reset_btn = QPushButton(
            f"🗑  {tr(K.enrichment.night_batch_reset_btn)}"
        )
        reset_btn.setToolTip(
            tr(K.enrichment.night_batch_reset_tip)
        )
        reset_btn.clicked.connect(self._on_reset_batch_sessions)
        self._batch_reset_btn = reset_btn
        maint_row.addWidget(reset_btn)
        vbox.addLayout(maint_row)

        stats_lbl = QLabel("")
        stats_lbl.setStyleSheet("font-size: 11px; color: gray;")
        self._stats_labels["night_batch"] = stats_lbl
        vbox.addWidget(stats_lbl)

        self._refresh_batch_status()
        return group

    def _build_task_group(self, task: dict) -> QGroupBox:
        """Build a group box for one enrichment task.

        Args:
            task: Descriptor dict from _VALIDATOR_TASKS or _ENRICHMENT_TASKS.

        Returns:
            QGroupBox with Edit Prompt, optional confidence spin, Run/Stop, stats.
        """
        key = task["key"]
        title = tr(task["title_key"])
        group = QGroupBox(title)
        self._task_groups[key] = group
        vbox = QVBoxLayout(group)
        vbox.setSpacing(4)

        ctrl_row = QHBoxLayout()

        if task.get("prompt_file"):
            edit_btn = QPushButton(tr(K.enrichment.edit_prompt_btn))
            edit_btn.setFixedWidth(110)
            prompt_path = str(get_resource_path(task["prompt_file"]))
            edit_btn.clicked.connect(lambda _c, p=prompt_path: self._open_prompt(p))
            self._edit_prompt_btns[key] = edit_btn
            ctrl_row.addWidget(edit_btn)

        if task["show_confidence"]:
            ctrl_row.addSpacing(12)
            conf_lbl = QLabel(tr(K.enrichment.confidence_label))
            self._confidence_labels[key] = conf_lbl
            ctrl_row.addWidget(conf_lbl)
            conf_spin = NoScrollDoubleSpinBox()
            conf_spin.setRange(0.0, 1.0)
            conf_spin.setSingleStep(0.05)
            conf_spin.setValue(0.7)
            conf_spin.setFixedWidth(70)
            self._confidence_spins[key] = conf_spin
            ctrl_row.addWidget(conf_spin)
            if key == "ceo_validator":
                note = QLabel(tr(K.enrichment.ceo_germany_note))
                note.setStyleSheet("color: gray; font-size: 11px;")
                self._task_notes[key] = note
                ctrl_row.addWidget(note)
            elif key == "ceo_finder":
                note = QLabel(tr(K.enrichment.ceo_other_countries_note))
                note.setStyleSheet("color: gray; font-size: 11px;")
                self._task_notes[key] = note
                ctrl_row.addWidget(note)

        ctrl_row.addStretch()

        run_btn = QPushButton(f"▶  {tr(K.enrichment.run_btn)}")
        run_btn.setFixedWidth(100)
        run_btn.setStyleSheet("QPushButton { font-weight: bold; }")
        run_btn.clicked.connect(lambda _c, t=task: self._on_run(t))
        self._run_btns[key] = run_btn
        ctrl_row.addWidget(run_btn)

        stop_btn = QPushButton(f"■  {tr(K.enrichment.stop_btn)}")
        stop_btn.setFixedWidth(90)
        stop_btn.setEnabled(False)
        stop_btn.clicked.connect(lambda _c, k=key: self._on_stop(k))
        self._stop_btns[key] = stop_btn
        ctrl_row.addWidget(stop_btn)

        vbox.addLayout(ctrl_row)

        if task["mode"] is EnrichmentMode.WEBSITE_FINDER:
            # Paid per search: chosen per run, unchecked at start, never saved.
            self._web_search_check = QCheckBox(tr(K.enrichment.website_finder_google_search))
            vbox.addWidget(self._web_search_check)

        stats_lbl = QLabel("")
        stats_lbl.setStyleSheet("font-size: 11px; color: gray;")
        self._stats_labels[key] = stats_lbl
        vbox.addWidget(stats_lbl)

        return group

    @staticmethod
    def _build_placeholder_btn(label: str) -> QPushButton:
        """Build a disabled placeholder button for a future feature.

        Args:
            label: Button text.

        Returns:
            Disabled QPushButton.
        """
        btn = QPushButton(label)
        btn.setEnabled(False)
        btn.setToolTip(tr(K.common.coming_soon))
        return btn

    def _build_keys_section(self) -> QGroupBox:
        """Build the read-only list of the AI entries and what each is doing.

        The entries are edited in one place only, Settings ▸ KI.

        Returns:
            QGroupBox with the status list.
        """
        group = QGroupBox(tr(K.settings.llm_group))
        self._keys_group = group
        vbox = QVBoxLayout(group)
        self._key_list = QListWidget()
        self._key_list.setMaximumHeight(100)
        vbox.addWidget(self._key_list)
        self._refresh_key_list()
        return group

    # ------------------------------------------------------------------
    # Worker management
    # ------------------------------------------------------------------

    def _on_run(self, task: dict) -> None:
        """Start the enrichment worker for *task*.

        Args:
            task: Descriptor dict from _VALIDATOR_TASKS or _ENRICHMENT_TASKS.
        """
        if not self._release_finished_worker():
            return

        key = task["key"]

        countries = (
            self._filter_countries.get_tags() if self._filter_countries is not None else []
        )
        industries = (
            self._filter_industries.get_tags() if self._filter_industries is not None else []
        )
        sources = (
            self._filter_sources.get_tags() if self._filter_sources is not None else []
        )
        plz_list = _parse_plz(self._filter_plz.text()) if self._filter_plz else []
        dry_run = self._dry_run_check.isChecked() if self._dry_run_check else False
        overwrite = self._revalidate_check.isChecked() if self._revalidate_check else False

        if task.get("is_unified"):
            from workers.unified_enrichment_worker import (
                UnifiedEnrichmentConfig,
                UnifiedEnrichmentWorker,
            )
            uconf = UnifiedEnrichmentConfig(
                dry_run=dry_run,
                overwrite=overwrite,
                filter_countries=countries,
                filter_industries=industries,
                filter_sources=sources,
                filter_plz_list=plz_list,
                llm=make_llm(self._config.settings),
                parallel_workers=self._config.settings.gemini.parallel_workers,
                recheck_days=self._config.settings.enrichment.recheck_days,
            )
            worker = UnifiedEnrichmentWorker(uconf, self._db)
            worker.progress.connect(lambda cur, tot: self._on_progress(cur, tot))
            worker.log_line.connect(self._on_log)
            worker.stats_updated.connect(lambda stats, k=key: self._on_stats(k, stats))
            worker.finished_stats.connect(lambda stats, k=key: self._on_finished(k, stats))
            worker.finished.connect(lambda w=worker: self._on_worker_thread_finished(w))

            self._active_worker = worker
            self._active_task_key = key
            self._set_all_run_buttons_enabled(False)
            self._stop_btns[key].setEnabled(True)

            if self._shared_log is not None:
                self._shared_log.clear()
            if self._progress_bar is not None:
                self._progress_bar.setValue(0)
                self._progress_bar.setMaximum(0)
            if self._progress_label is not None:
                title = tr(task["title_key"])
                self._progress_label.setText(f"Running: {title}…")

            worker.start()
            return

        conf = EnrichmentConfig(
            mode=task["mode"],
            dry_run=dry_run,
            overwrite=overwrite,
            filter_countries=countries,
            filter_industries=industries,
            filter_sources=sources,
            filter_plz_list=plz_list,
            llm=make_llm(self._config.settings),
            web_search=self._web_search_chosen(task),
        )
        if "enabled_validators" in task:
            conf.enabled_validators = task["enabled_validators"]

        if key in self._confidence_spins:
            conf.confidence_threshold = self._confidence_spins[key].value()
            conf.filter_country = "DE"

        worker = EnrichmentWorker(conf, self._db)
        worker.progress.connect(lambda cur, tot: self._on_progress(cur, tot))
        worker.log_line.connect(self._on_log)
        worker.stats_updated.connect(lambda stats, k=key: self._on_stats(k, stats))
        worker.finished_stats.connect(lambda stats, k=key: self._on_finished(k, stats))
        worker.finished.connect(lambda w=worker: self._on_worker_thread_finished(w))

        self._active_worker = worker
        self._active_task_key = key
        self._set_all_run_buttons_enabled(False)
        self._stop_btns[key].setEnabled(True)

        if self._shared_log is not None:
            self._shared_log.clear()
        if self._progress_bar is not None:
            self._progress_bar.setValue(0)
            self._progress_bar.setMaximum(0)
        if self._progress_label is not None:
            title = tr(task["title_key"])
            self._progress_label.setText(f"Running: {title}…")

        worker.start()

    # Adaptive auto-cycle cadence (seconds), bounded.
    _AUTO_MIN_DELAY = 30
    _AUTO_MAX_DELAY = 300

    def _on_batch_auto_toggled(self, checked: bool) -> None:
        """Persist the auto-cycle choice; arming no longer self-starts a run.

        Ticking the box only ENABLES the mode — it does not kick off a run on
        its own (which users found surprising). The cycle begins on the next
        manual Submit/Collect press and then keeps itself going via
        ``_on_finished``. Un-ticking stops the timer immediately.
        """
        self._config.settings.gemini.batch_auto_enabled = checked
        if checked:
            self._on_log(
                "🔁 Auto-cycle armed — it will start after you press "
                "“Submit night batch” (or “Collect results”)."
            )
        elif self._batch_auto_timer is not None:
            self._batch_auto_timer.stop()
        save_settings(self, self._config)

    def _schedule_auto_tick(self, delay_s: float) -> None:
        """(Re)arm the single-shot auto-cycle timer for *delay_s* seconds."""
        if self._batch_auto_timer is None:
            return
        delay_s = max(self._AUTO_MIN_DELAY, min(self._AUTO_MAX_DELAY, delay_s))
        self._batch_auto_timer.start(int(delay_s * 1000))

    def _on_batch_auto_tick(self) -> None:
        """Auto-cycle heartbeat: keep the night batch moving unattended.

        Open session → run Collect (submits quota-pending chunks, polls jobs,
        applies results, chains round 2). No session → start the next slice.
        While a worker is running the tick reschedules itself; the post-run
        delay is chosen in ``_on_finished`` from the resulting session state.
        """
        if self._batch_auto_check is None or not self._batch_auto_check.isChecked():
            return  # disabled → do not reschedule
        if self._active_worker is not None:
            self._schedule_auto_tick(self._AUTO_MIN_DELAY)  # busy → check again soon
            return
        try:
            from workers.batch_enrichment_worker import load_open_session
            session = load_open_session()
        except Exception as exc:
            logger.warning(f"Batch auto-cycle: cannot read session: {exc}")
            self._schedule_auto_tick(self._AUTO_MAX_DELAY)
            return
        self._start_batch_worker(submit=session is None, auto=True)

    @staticmethod
    def _is_db_exhausted(stats: dict) -> bool:
        """True when a Submit run found no companies left to enrich.

        A BatchSubmitWorker reports submit-specific keys (``scraped``); a
        ``total`` of 0 then means the filtered DB slice is empty — the whole
        run is complete and the auto-cycle should stop, not keep polling.
        """
        return "scraped" in stats and stats.get("total", 0) == 0 and not stats.get("error")

    def _next_auto_delay(self, stats: dict) -> float:
        """Pick the next auto-cycle delay from the just-finished run's outcome.

        Fast while chunks are still being fed into a draining queue, medium
        while waiting on running jobs, long when the DB slice yielded nothing
        (whole DB enriched) or on a hard error.

        Args:
            stats: Final stats dict from the worker that just finished.

        Returns:
            Delay in seconds (clamped by ``_schedule_auto_tick``).
        """
        from workers.batch_enrichment_worker import load_open_session

        # A submit that found no companies = this DB slice is exhausted.
        if stats.get("total") == 0 and "scraped" in stats:
            return self._AUTO_MAX_DELAY
        if stats.get("error") and stats.get("error") != "stopped":
            return 180.0
        try:
            session = load_open_session()
        except Exception:
            session = None
        if session is None:
            return self._AUTO_MIN_DELAY  # slice done → start next one promptly
        pending = len(session.get("pending_files", []))
        if pending:
            # Quota had room this run (we created jobs) → keep feeding fast;
            # otherwise the queue is full and needs running jobs to drain.
            return 45.0 if stats.get("jobs_submitted", 0) > 0 else 90.0
        return 90.0  # all submitted, jobs still completing

    def _start_batch_worker(self, submit: bool, auto: bool = False) -> None:
        """Start the night-batch submit or collect worker.

        Args:
            submit: True for the evening submit phase, False for collect.
            auto: True when triggered by the auto-cycle timer — keeps the
                shared log intact instead of clearing it per run.
        """
        if not self._release_finished_worker():
            return
        from workers.batch_enrichment_worker import (
            BatchCollectWorker,
            BatchSubmitWorker,
        )
        from workers.unified_enrichment_worker import UnifiedEnrichmentConfig

        countries = (
            self._filter_countries.get_tags() if self._filter_countries is not None else []
        )
        industries = (
            self._filter_industries.get_tags() if self._filter_industries is not None else []
        )
        sources = (
            self._filter_sources.get_tags() if self._filter_sources is not None else []
        )
        plz_list = _parse_plz(self._filter_plz.text()) if self._filter_plz else []

        uconf = UnifiedEnrichmentConfig(
            # Night slice: each Submit takes the next N companies (SQL LIMIT,
            # ordered by id). Collected companies stop matching the missing-
            # fields filter, so consecutive nights walk through the whole DB.
            limit=self._config.settings.gemini.batch_limit,
            dry_run=self._dry_run_check.isChecked() if self._dry_run_check else False,
            overwrite=self._revalidate_check.isChecked() if self._revalidate_check else False,
            filter_countries=countries,
            filter_industries=industries,
            filter_sources=sources,
            filter_plz_list=plz_list,
            llm=make_llm(self._config.settings),
            # Scrape phase is HTTP-only (no Gemini) — safe to run much wider
            # than the interactive enricher.
            parallel_workers=self._config.settings.gemini.batch_scrape_workers,
            recheck_days=self._config.settings.enrichment.recheck_days,
            batch_chunk_requests=self._config.settings.gemini.batch_chunk_requests,
            batch_chunk_mb=self._config.settings.gemini.batch_chunk_mb,
        )
        worker_cls = BatchSubmitWorker if submit else BatchCollectWorker
        worker = worker_cls(uconf, self._db)
        key = "night_batch"
        worker.progress.connect(lambda cur, tot: self._on_progress(cur, tot))
        worker.log_line.connect(self._on_log)
        worker.stats_updated.connect(lambda stats, k=key: self._on_stats(k, stats))
        worker.finished_stats.connect(lambda stats, k=key: self._on_finished(k, stats))
        worker.finished.connect(lambda w=worker: self._on_worker_thread_finished(w))

        self._active_worker = worker
        self._active_task_key = key
        self._set_all_run_buttons_enabled(False)
        self._stop_btns[key].setEnabled(True)

        if self._shared_log is not None and not auto:
            self._shared_log.clear()
        if self._progress_bar is not None:
            self._progress_bar.setValue(0)
            self._progress_bar.setMaximum(0)
        if self._progress_label is not None:
            phase = (
                tr(K.enrichment.night_batch_submit_btn)
                if submit
                else tr(K.enrichment.night_batch_collect_btn)
            )
            auto_tag = " [auto]" if auto else ""
            self._progress_label.setText(f"Running: {phase}{auto_tag}…")

        worker.start()

    def _on_load_foerder_plz(self) -> None:
        """Fill the shared PLZ filter with the 80 % subsidy-region postal codes.

        These structurally-weak-region codes are the priority target for the
        night batch; the submit worker reads the same PLZ filter.
        """
        if self._filter_plz is None:
            return
        from shared.foerder_plz import FOERDER_PLZ_80, foerder_plz_80_text

        self._filter_plz.setText(foerder_plz_80_text())
        self._refresh_count()
        self._on_log(
            tr(K.enrichment.foerder_plz_loaded).format(n=len(FOERDER_PLZ_80))
        )

    def _on_reset_batch_sessions(self) -> None:
        """Delete every on-disk batch session/chunk after confirmation.

        Refuses while a batch worker is running (the files are in use). A
        confirmation dialog states that un-collected results are discarded.
        """
        if self._active_task_key == "night_batch" or (
            self._active_worker is not None and self._active_worker.isRunning()
        ):
            QMessageBox.information(
                self,
                tr(K.enrichment.night_batch_reset_title),
                tr(K.enrichment.night_batch_reset_busy),
            )
            return

        reply = QMessageBox.question(
            self,
            tr(K.enrichment.night_batch_reset_title),
            tr(K.enrichment.night_batch_reset_confirm),
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            QMessageBox.StandardButton.No,
        )
        if reply != QMessageBox.StandardButton.Yes:
            return

        try:
            from workers.batch_enrichment_worker import reset_all_sessions

            deleted, freed_mb = reset_all_sessions()
        except Exception as exc:
            logger.exception(f"Batch reset failed: {exc}")
            QMessageBox.warning(
                self,
                tr(K.enrichment.night_batch_reset_title),
                tr(K.enrichment.night_batch_reset_error).format(
                    err=str(exc)
                ),
            )
            return

        self._on_log(
            tr(K.enrichment.night_batch_reset_done).format(n=deleted, mb=freed_mb)
        )
        self._refresh_batch_status()

    def _refresh_batch_status(self) -> None:
        """Update the night-batch session status label from disk."""
        if self._batch_status_label is None:
            return
        try:
            from workers.batch_enrichment_worker import load_open_session
            session = load_open_session()
        except Exception:
            session = None
        if session is None:
            self._batch_status_label.setText(
                tr(K.enrichment.night_batch_idle)
            )
            return
        jobs_n = len(session.get("jobs", []))
        pending_n = len(session.get("pending_files", []))
        pending_txt = f" · {pending_n} chunk(s) pending" if pending_n else ""
        self._batch_status_label.setText(
            f"{tr(K.enrichment.night_batch_open)} "
            f"{jobs_n} job(s){pending_txt} · "
            f"round {session.get('round')} · {session.get('phase')} · "
            f"{len(session.get('companies', {}))} companies · "
            f"{session.get('created', '')}"
        )

    def _on_stop(self, key: str) -> None:
        """Request stop on the currently active worker.

        Args:
            key: Task key (used to disable the Stop button).
        """
        if self._active_worker is not None:
            self._active_worker.stop()
        self._stop_btns[key].setEnabled(False)

    def _release_finished_worker(self) -> bool:
        """Return True when no worker is active (a new one may start).

        Covers the short window between ``finished_stats`` (Run buttons get
        re-enabled) and the built-in ``QThread.finished`` (reference released):
        a worker that already stopped running is waited on and released here.
        """
        worker = self._active_worker
        if worker is None:
            return True
        if worker.isRunning():
            return False
        worker.wait(2000)
        self._active_worker = None
        return True

    def _on_worker_thread_finished(self, worker) -> None:
        """Release the worker reference once its QThread has fully stopped.

        Connected to the built-in ``QThread.finished`` signal, which fires
        after ``run()`` has returned — only then is it safe to drop the last
        Python reference to the QThread object (dropping it earlier risks
        "QThread: Destroyed while thread is still running").

        Args:
            worker: The QThread instance that finished.
        """
        worker.wait(2000)  # returns immediately once run() has exited
        if self._active_worker is worker:
            self._active_worker = None

    def _on_finished(self, key: str, stats: dict) -> None:
        """Handle worker finished_stats signal (final stats, UI updates only).

        The worker reference is NOT released here — the thread is still
        winding down. ``_on_worker_thread_finished`` does that on the real
        ``QThread.finished``.

        Args:
            key: Task key string.
            stats: Final statistics dict from the worker.
        """
        self._active_task_key = None
        self._set_all_run_buttons_enabled(True)
        self._stop_btns[key].setEnabled(False)
        self._on_stats(key, stats)
        if key == "website_finder" and self._web_search_check is not None:
            # The paid search is chosen anew for every run.
            self._web_search_check.setChecked(False)

        if self._progress_bar is not None and self._progress_bar.maximum() > 0:
            self._progress_bar.setValue(self._progress_bar.maximum())
        if self._progress_label is not None:
            dry_tag = "  [DRY RUN]" if stats.get("dry_run") else ""
            self._progress_label.setText(
                f"{tr(K.enrichment.status_done)}{dry_tag}"
            )
        if self._shared_log is not None:
            dry_tag = "  [DRY RUN]" if stats.get("dry_run") else ""
            self._shared_log.append(f"\n✓ Finished{dry_tag}")

        if key == "night_batch":
            self._refresh_batch_status()
            # Keep the adaptive auto-cycle going after each batch run.
            if self._batch_auto_check is not None and self._batch_auto_check.isChecked():
                if self._is_db_exhausted(stats):
                    # Whole filtered DB enriched — stop cleanly with a clear signal.
                    self._batch_auto_check.setChecked(False)  # persists + stops timer
                    self._on_log(
                        "✅ All matching companies enriched — night batch complete. "
                        "Auto-cycle stopped."
                    )
                    if self._progress_label is not None:
                        self._progress_label.setText(
                            tr(K.enrichment.night_batch_all_done)
                        )
                else:
                    self._schedule_auto_tick(self._next_auto_delay(stats))

        if not stats.get("error") and not stats.get("dry_run"):
            self.db_changed.emit()

    def _web_search_chosen(self, task: dict) -> bool:
        """True when *task* is the website finder and its Google search is ticked.

        Args:
            task: Descriptor dict from _VALIDATOR_TASKS or _ENRICHMENT_TASKS.
        """
        return (task.get("mode") is EnrichmentMode.WEBSITE_FINDER
                and self._web_search_check is not None
                and self._web_search_check.isChecked())

    def _set_all_run_buttons_enabled(self, enabled: bool) -> None:
        """Enable or disable all Run buttons across both sub-tabs.

        Args:
            enabled: True to enable, False to disable.
        """
        for btn in self._run_btns.values():
            btn.setEnabled(enabled)

    # ------------------------------------------------------------------
    # Worker signal handlers
    # ------------------------------------------------------------------

    def _on_progress(self, current: int, total: int) -> None:
        if self._progress_bar is None:
            return
        self._progress_bar.setMaximum(max(total, 1))
        self._progress_bar.setValue(current)
        if self._progress_label is not None and self._active_task_key is not None:
            task = next(
                (t for t in _ALL_TASKS if t["key"] == self._active_task_key), None
            )
            title = (
                tr(task["title_key"])
                if task
                else self._active_task_key
            )
            self._progress_label.setText(f"{title}: {current} / {total}")

    def _shared_filter(self) -> dict:
        """The shared filter's current values, for the WZ pipeline group.

        Returns:
            ``countries``, ``industries``, ``sources`` and ``plz`` lists.
        """
        def tags(widget) -> list:
            return widget.get_tags() if widget is not None else []

        return {
            "countries": tags(self._filter_countries),
            "industries": tags(self._filter_industries),
            "sources": tags(self._filter_sources),
            "plz": _parse_plz(self._filter_plz.text()) if self._filter_plz else [],
        }

    def _on_log(self, message: str) -> None:
        if self._shared_log is not None:
            self._shared_log.append(message)

    def _on_stats(self, key: str, stats: dict) -> None:
        lbl = self._stats_labels.get(key)
        if lbl:
            parts = [f"{k}={v}" for k, v in stats.items() if k != "total"]
            lbl.setText("  ".join(parts))

    # ------------------------------------------------------------------
    # Filter helpers
    # ------------------------------------------------------------------

    def _refresh_count(self) -> None:
        """Update company count label based on the current country and industry filters."""
        if self._count_label is None or self._db is None:
            return
        try:
            countries = (
                self._filter_countries.get_tags()
                if self._filter_countries is not None
                else []
            )
            industries = (
                self._filter_industries.get_tags()
                if self._filter_industries is not None
                else []
            )
            sources = (
                self._filter_sources.get_tags()
                if self._filter_sources is not None
                else []
            )
            plz_list = _parse_plz(self._filter_plz.text()) if self._filter_plz else []
            count = self._companies.count_companies_with_filters(
                filter_countries=countries if countries else None,
                filter_industry_tags=industries if industries else None,
                filter_source_tags=sources if sources else None,
                filter_plz_list=plz_list if plz_list else None,
            )
            self._count_label.setText(f"{count:,}")
        except Exception:
            self._count_label.setText("—")

    # ------------------------------------------------------------------
    # Gemini Key Management
    # ------------------------------------------------------------------

    def _refresh_key_list(self) -> None:
        """Show every AI entry in failover order with what it is doing.

        The entries of Settings ▸ KI, then the old per-profile keys. Runs on
        every change and every 5 s.
        """
        if self._key_list is None:
            return
        rows = key_list_rows(make_llm(self._config.settings).entries.statuses(), time.time())
        if self._key_list.count() != len(rows):
            self._key_list.clear()
            self._key_list.addItems(rows)
            return
        for row, text in enumerate(rows):
            self._key_list.item(row).setText(text)

    # ------------------------------------------------------------------
    # Helpers
    # ------------------------------------------------------------------

    @staticmethod
    def _open_prompt(path: str) -> None:
        """Open *path* in the OS default text editor.

        Args:
            path: Absolute path to the prompt file.
        """
        QDesktopServices.openUrl(QUrl.fromLocalFile(path))

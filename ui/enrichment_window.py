"""Non-modal window that hosts the DB Tools / Enrichers tab.

Opens as a separate floating window from the main application so that
enrichment tasks do not clutter the main tab bar.  Extends EnrichmentDialog
(OSM Import) with an additional "Enrichers" tab that hosts validators
(Junk Website) and AI enrichment tasks (Website Finder, Contact Form Finder,
CEO Validator/Extractor) with multi-key Gemini pool management.
"""
from __future__ import annotations

import logging

from PyQt6.QtCore import pyqtSignal

from shared.i18n import get_i18n, tr
from shared.i18n_keys import K
from ui.enrichment_dialog import EnrichmentDialog
from ui.tabs.discovery_tab import DiscoveryTab
from ui.tabs.enrichment_tab import EnrichmentTab
from ui.widgets.language_selector import LanguageSelector


logger = logging.getLogger(__name__)


class EnrichmentWindow(EnrichmentDialog):
    """Non-modal DB Tools window combining legacy validator tabs with AI Enricher.

    Inherits from EnrichmentDialog:
        - Import (OSM)
        - Import (E-Mails), when the backend supports it

    Adds two more tabs:
        - AI Enricher (multi-key Gemini pool + new enrichment tasks)
        - Discovery (AI market research; PostgreSQL only)

    Signals:
        db_changed: Forwarded from either the legacy tabs or EnrichmentTab when
                    the DB was modified.
        language_changed: Emitted when the user toggles language inside DB Tools.
                    Connect to MainWindow.on_language_changed so both windows stay
                    in sync.
        load_into_campaign(list): Company IDs a finished discovery run should
                    hand to the email campaign. Connect to
                    MainWindow.on_discovery_companies_loaded.
    """

    # db_changed is already declared in EnrichmentDialog; no need to redeclare.
    language_changed = pyqtSignal(str)  # lang_code: 'en' | 'de'
    load_into_campaign = pyqtSignal(list)  # company IDs

    def __init__(self, db_manager, config, parent=None, profile_id=None) -> None:
        """Open the enrichment window.

        Args:
            db_manager: Database (already connected).
            config: ConfigManager instance.
            parent: Optional parent widget (window stays non-modal regardless).
            profile_id: Active profile UUID, stamped on discovery runs.
        """
        super().__init__(
            db_manager=db_manager,
            parent=parent,
            config=config,
        )

        self.setWindowTitle(tr(K.enrichment.window_title))
        self.resize(860, 700)

        # Language toggle — injected into the existing bottom button row so the
        # window layout stays unchanged (no extra rows added).
        self._lang_btn = LanguageSelector(get_i18n().get_language())
        self._lang_btn.language_changed.connect(self.language_changed)
        main_layout = self.layout()
        btn_row = main_layout.itemAt(main_layout.count() - 1).layout()
        btn_row.insertWidget(0, self._lang_btn)

        # Add AI Enricher tab (multi-key pool + new tasks)
        self.tab = EnrichmentTab(db_manager=db_manager, config=config, parent=self)
        self.tab.db_changed.connect(self.db_changed)
        self._tabs.addTab(self.tab, tr(K.enrichment.tab_enrichers))

        self.discovery_tab = DiscoveryTab(
            db_manager=db_manager,
            config=config,
            profile_id=profile_id,
            parent=self,
        )
        self.discovery_tab.db_changed.connect(self.db_changed)
        self.discovery_tab.load_into_campaign.connect(self.load_into_campaign)
        self._tabs.addTab(
            self.discovery_tab, tr(K.discovery.tab_title)
        )

    def retranslate(self) -> None:
        """Update window title, tab labels, internal UI text, and language button."""
        super().retranslate()  # translates OSM tab + all base-class widgets
        # Override base title with the richer DB Tools variant.
        self.setWindowTitle(tr(K.enrichment.window_title))
        self._tabs.setTabText(
            self._tabs.indexOf(self.tab),
            tr(K.enrichment.tab_enrichers),
        )
        # Keep the button in sync when language is changed from the main window.
        self._lang_btn.set_language(get_i18n().get_language())
        self.tab.retranslate()
        self._tabs.setTabText(
            self._tabs.indexOf(self.discovery_tab),
            tr(K.discovery.tab_title),
        )
        self.discovery_tab.retranslate()

    def is_busy(self) -> bool:
        """True while any tab of the window runs a job (import, enrichment, discovery)."""
        tabs = (self.tab, self.email_tab, self.discovery_tab)
        if any(tab is not None and tab.is_busy() for tab in tabs):
            return True
        return self._worker_osm is not None and self._worker_osm.isRunning()

    def set_db(self, db_manager) -> None:
        """Propagate a new DB connection to all tabs.

        Args:
            db_manager: New DB manager instance.
        """
        self._db = db_manager
        self._companies.set_db(db_manager)
        self.tab.set_db(db_manager)
        if self.email_tab is not None:
            self.email_tab.set_db(db_manager)
        self.discovery_tab.set_db(db_manager)

    def set_profile_id(self, profile_id) -> None:
        """Propagate a profile switch to the discovery tab.

        Args:
            profile_id: New active profile UUID.
        """
        self.discovery_tab.set_profile_id(profile_id)

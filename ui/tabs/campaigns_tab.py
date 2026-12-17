"""Unified Campaigns tab containing the Email and Followup sub-tabs.

Wraps the campaign tabs in a single QWidget with an inner QTabWidget so that
the main window's tab bar stays uncluttered.  The inner tabs are public
attributes (``email_tab``, ``followup_tab``), so MainWindow can wire signals
directly.

``forms_tab`` (the legacy Form Campaign) is still built but never added to the
tab bar: contact forms are sent from the Email campaign now, and a visible
second entry point made customers configure the wrong screen.  The instance
survives only because MainWindow still wires ``contact_forms_tab``.
"""
from __future__ import annotations

from PyQt6.QtWidgets import QWidget, QVBoxLayout, QTabWidget

from shared.i18n import get_i18n
from shared.i18n_keys import K
from ui.tabs.sending_tab import SendingTab
from ui.tabs.followup_tab import FollowupTab
from ui.tabs.contact_forms_tab import ContactFormsTab


class CampaignsTab(QWidget):
    """Container tab that hosts Email and Followup as inner sub-tabs.

    Attributes:
        email_tab:   The embedded SendingTab instance.
        followup_tab: The embedded FollowupTab instance.
        forms_tab:   Legacy ContactFormsTab instance, hidden (not in the tab bar).
    """

    def __init__(
        self,
        db_manager,
        config,
        smtp_config: dict,
        campaign_settings: dict,
        pdf_dir: str,
        profile_name: str | None = None,
        followup_controller=None,
    ) -> None:
        """Build the container, its inner tabs and the hidden legacy forms tab.

        Args:
            db_manager:          Connected ``Database``.
            config:              Application ConfigManager instance.
            smtp_config:         SMTP settings dict (forwarded to FollowupTab).
            campaign_settings:   Campaign settings dict (forwarded to FollowupTab).
            pdf_dir:             PDF output directory path (forwarded to FollowupTab).
            profile_name:        UUID of the active profile for per-profile DB tables.
            followup_controller: Optional ScheduledFollowupController instance.
        """
        super().__init__()
        self.i18n = get_i18n()

        # Instantiate inner tabs as public attributes so MainWindow can access
        # their signals and methods directly without any forwarding boilerplate.
        self.email_tab = SendingTab(config)
        self.followup_tab = FollowupTab(
            db_manager, config, smtp_config,
            campaign_settings, pdf_dir,
            profile_name=profile_name,
            followup_controller=followup_controller,
        )
        self.forms_tab = ContactFormsTab(db_manager, config, profile_name=profile_name)

        self._inner = QTabWidget()
        self._inner.setStyleSheet("""
            QTabBar::tab {
                padding: 6px 18px;
                font-size: 12px;
                min-width: 80px;
            }
            QTabBar::tab:selected {
                font-weight: 600;
                border-bottom: 2px solid #2196F3;
            }
        """)
        self._inner.addTab(self.email_tab, "")
        self._inner.addTab(self.followup_tab, "")

        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(0)
        layout.addWidget(self._inner)

        self.retranslate()

    # ------------------------------------------------------------------
    # i18n
    # ------------------------------------------------------------------

    def retranslate(self) -> None:
        """Update inner tab labels and propagate retranslate to children."""
        i18n = self.i18n
        self._inner.setTabText(0, f"📤 {i18n.t(K.tabs.email_campaign)}")
        self._inner.setTabText(1, f"📬 {i18n.t(K.tabs.followup)}")

        for tab in (self.email_tab, self.followup_tab, self.forms_tab):
            if hasattr(tab, 'retranslate'):
                tab.retranslate()

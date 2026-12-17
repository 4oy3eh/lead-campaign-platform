#!/usr/bin/env python3
"""
UI Tabs - All tab widgets for main window
"""

from .dashboard_tab import DashboardTab
from .sending_tab import SendingTab
from .contact_forms_tab import ContactFormsTab
from .tracking_tab import TrackingTab
from .settings_tab import SettingsTab
from .company_tab import CompanyTab
from .followup_tab import FollowupTab
from .logs_tab import LogsTab
from .campaign_manager_tab import CampaignManagerTab
from .campaigns_tab import CampaignsTab
from .enrichment_tab import EnrichmentTab

__all__ = [
    'DashboardTab',
    'SendingTab',
    'FollowupTab',
    'ContactFormsTab',
    'CampaignsTab',
    'TrackingTab',
    'SettingsTab',
    'CompanyTab',
    'LogsTab',
    'CampaignManagerTab',
    'EnrichmentTab',
]
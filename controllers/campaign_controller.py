#!/usr/bin/env python3
"""
Campaign Controller - Handles campaign loading and validation
EXTRACTED from main_window.py
Single Responsibility: Load and validate campaign data
"""

from controllers.base_controller import BaseController
from database.filter_params import CampaignFilterParams
from typing import List, Dict, Optional
import logging

logger = logging.getLogger(__name__)


class CampaignController(BaseController):
    """
    Business logic for campaign management
    
    Responsibilities:
    - Load companies for email campaigns
    - Load companies for forms campaigns
    - Validate campaign settings
    - Validate campaign data
    """
    
    def get_companies_for_forms_start(
        self, params: CampaignFilterParams, limit: int = 300
    ) -> List[Dict]:
        """Return companies for contact-form sending (ready forms first).

        Args:
            params: Filter parameters (geo, dedup, profile).
            limit: Maximum number of companies to return.

        Returns:
            List of company dicts, empty list on error.
        """
        try:
            return self.db.forms.get_companies_for_forms_start(params, limit=limit)
        except Exception as e:
            self.handle_error(e, "Failed to load forms companies")
            return []

    def get_contact_forms_stats(self, profile_name: str) -> dict:
        """Return aggregate statistics for the contact_forms table.

        Args:
            profile_name: Active profile UUID for per-profile tables.

        Returns:
            Dict with keys total, ready, no_form, captcha, js_only, sent.
            Empty dict on error.
        """
        try:
            return self.db.forms.get_contact_forms_stats(profile_name=profile_name)
        except Exception as e:
            self.handle_error(e, "Failed to load contact forms stats")
            return {}

    def get_companies_for_followup(self, days: int, profile_name: str) -> List[Dict]:
        """Return companies eligible for followup: sent_1 status with N+ days elapsed.

        Args:
            days: Minimum days since initial send.
            profile_name: Active profile UUID (used for per-profile DB tables).

        Returns:
            List of company dicts, empty list on error.
        """
        try:
            return self.db.followups.get_companies_for_followup(days, profile_name=profile_name)
        except Exception as e:
            self.handle_error(e, "Failed to load followup companies")
            return []

    def validate_companies(self, companies: List[Dict]) -> bool:
        """
        Validate loaded companies data
        
        Args:
            companies: List of company dictionaries
        
        Returns:
            True if valid
        
        Raises:
            ValueError: If validation fails
        """
        if not companies:
            raise ValueError("No companies to validate")
        
        # Check required fields
        required_fields = ['id', 'firma', 'email']
        
        for i, company in enumerate(companies):
            for field in required_fields:
                if field not in company or not company[field]:
                    raise ValueError(
                        f"Company {i+1} missing required field: {field}"
                    )
        
        self.log_info(f"✅ Validated {len(companies)} companies")
        return True

    def get_companies_by_ids(self, ids: list, limit: int = 300) -> List[Dict]:
        """Fetch full company rows for a list of IDs (used after filter-engine selection).

        Args:
            ids:   List of company integer IDs returned by FilterEngine.get_included().
            limit: Maximum number of rows to return.

        Returns:
            List of company dicts, empty list on error.
        """
        try:
            return self.db.companies.get_companies_by_ids(ids, limit=limit)
        except Exception as e:
            self.handle_error(e, "Failed to load companies by IDs")
            return []

    # The pass-throughs below keep no error handling of their own: every UI
    # caller already handles a failure its own way, and that stays as it was.

    def count_failed_companies(
        self, company_ids: list[int], profile_name: Optional[str] = None
    ) -> int:
        """Return how many of *company_ids* have a failed email send record.

        Args:
            company_ids: IDs to check (the currently loaded campaign list).
            profile_name: Active profile UUID for the per-profile table.

        Returns:
            Number of companies with at least one 'failed' row.
        """
        return self.db.sending.count_failed_companies(company_ids, profile_name=profile_name)

    def get_companies_for_forms_fast(
        self, profile_name: Optional[str] = None, limit: int = 500, test_address: str = ""
    ) -> list:
        """Return the companies for the contact-form fast send.

        Those this profile already e-mailed, not yet sent a form, with a
        ready contact form.

        Args:
            profile_name: Active profile UUID for the per-profile tables.
            limit: Maximum rows to return.
            test_address: The test address set in the app; a mail to it does not count.

        Returns:
            List of company dicts with the letter fields of the sent email.
        """
        return self.db.forms.get_companies_for_forms_fast(
            profile_name=profile_name, limit=limit, test_address=test_address)

    def update_email_status(
        self, email_sent_id: int, status: str, profile_name: Optional[str] = None
    ) -> None:
        """Set the status of one sent-email record.

        Args:
            email_sent_id: Row id in the profile's ``emails_sent`` table.
            status: New status, e.g. ``'in_process'``.
            profile_name: Active profile UUID for the per-profile table.
        """
        self.db.sending.update_email_status(email_sent_id, status, profile_name=profile_name)
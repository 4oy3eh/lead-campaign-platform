#!/usr/bin/env python3
"""Content adapter between the campaign and the content generator.

Prepares each company's email, letter and contact-form content in the shape
the campaign workers consume.
"""

from datetime import datetime
from typing import List, Dict, Any, Optional
import logging

from .content_generator import ContentGeneratorFactory

logger = logging.getLogger(__name__)


class DesktopAppContentAdapter:
    """
    Adapter between the campaign workers and the content generator

    Gives EmailWorker and the other components the content in the shape they
    consume.
    """
    
    def __init__(
        self,
        campaign_dates: Dict,
        config: Any,
        template_set: Optional[str] = None,
        templates_dir: Optional[str] = None,
        settings_override: Optional[Dict] = None,
        template_overrides: Optional[Dict[str, str]] = None,
    ):
        """
        Initialize adapter

        Args:
            campaign_dates: Dict with letter_1_days_before, letter_2_days_before
            config: Config object from Desktop App
            template_set: Template set name (default: active profile from config)
            templates_dir: Path to templates base dir (default: profiles dir)
            settings_override: Per-campaign values that override global config reads.
                Keys: terminlink, letter_1_days_before, letter_2_days_before,
                work_hours_start, work_hours_end.  Prevents stale active-profile
                data from leaking into non-active-profile campaigns.
        """
        self.campaign_dates = campaign_dates
        self.config = config
        self.templates_dir = templates_dir  # None → TemplateLoader uses profiles dir
        self._settings_override = settings_override or {}
        # Frozen text templates from a campaign snapshot — override live disk reads.
        self._template_overrides: Optional[Dict[str, str]] = template_overrides

        # Use the active profile as template set (each profile IS a template set)
        if template_set is None:
            template_set = config.settings.active_profile

        self.template_set = template_set

        # Initialize generator
        self.generator = self._create_generator()
        if self._template_overrides:
            self._inject_template_overrides()

        logger.info(f"✅ Content adapter initialized with template set: {self.template_set}")
    
    def _create_generator(self):
        """Create content generator with settings from config"""
        # settings_override values (per-profile, from CampaignRunConfig) take
        # priority over global config reads so that scheduled campaigns that run
        # under a different profile than the currently active one don't inherit
        # the wrong terminlink / letter dates.
        ov = self._settings_override
        campaign = self.config.settings.campaign
        settings = {
            'days_before_letter1': ov.get('letter_1_days_before', campaign.letter_1_days_before),
            'days_before_letter2': ov.get('letter_2_days_before', campaign.letter_2_days_before),
            'terminlink': ov.get('terminlink', campaign.terminlink),
            'work_hours_start': ov.get('work_hours_start', campaign.work_hours_start),
            'work_hours_end': ov.get('work_hours_end', campaign.work_hours_end),
            'pdf_count': ov.get('pdf_count', campaign.pdf_count),
        }
        
        return ContentGeneratorFactory.create(
            templates_dir=self.templates_dir,
            template_set=self.template_set,
            settings=settings
        )
    
    def _inject_template_overrides(self) -> None:
        """Overwrite in-memory loader cache with snapshotted template content.

        Called once after generator creation when template_overrides is provided.
        Only replaces keys that exist in the loader's set (unknown keys are ignored).
        """
        loader = self.generator.loader
        set_name = self.template_set
        if set_name not in loader.template_sets:
            logger.warning(
                f"Template set '{set_name}' not found in loader — "
                "snapshot overrides could not be injected"
            )
            return
        ts = loader.template_sets[set_name]
        injected = []
        for name, content in (self._template_overrides or {}).items():
            if name in ts.templates and isinstance(content, str):
                ts.templates[name] = content
                injected.append(name)
        logger.info(f"📄 Injected {len(injected)} template overrides from snapshot: {injected}")

    @staticmethod
    def _build_company_output(company: Dict, result: Dict) -> Dict:
        """Merge original company data with generated content result."""
        return {
            **company,
            'letter_1_body': result['letter_1_body'],
            'letter_2_body': result['letter_2_body'],
            'email_1_body': result['email_1_body'],
            'email_2_body': result['email_2_body'],
            'contact_max': result['contact_max'],
            # Date objects for EmailWorker
            'datum_schreiben_1': result['datum_schreiben_1_obj'],
            'datum_schreiben_2': result['datum_schreiben_2_obj'],
            # Date strings for display
            '_letter_1_date_str': result['datum_schreiben_1'],
            '_letter_2_date_str': result['datum_schreiben_2'],
            '_email_1_date_str': result['datum_email_1'],
            '_email_1_time_str': result['uhrzeit_email_1'],
            # Metadata
            '_generated_at': result['generated_at'],
            '_template_set': result['template_set'],
        }

    def prepare_companies(
        self,
        companies: List[Dict],
        send_date: Optional[datetime] = None
    ) -> List[Dict]:
        """
        Prepare companies with generated content.

        Args:
            companies: List of companies from database.
            send_date: When campaign will start (default: now).

        Returns:
            List of companies with generated content. EmailWorker sees the same
            structure as before. A company whose generation failed is kept in
            the list as its unchanged database dict, carrying no ``email_1_body``:
            ``EmailWorker.compose_email`` refuses it and records a failed row
            naming the company, which the operator sees in the campaign log and
            the Dashboard. Dropping it here instead would hide the failure.
        """
        if send_date is None:
            send_date = datetime.now()

        prepared = []
        failed: List[object] = []
        for i, company in enumerate(companies):
            try:
                result = self.generator.generate_all(
                    company, send_date, campaign_dates=self.campaign_dates
                )
                prepared.append(self._build_company_output(company, result))
                if (i + 1) % 50 == 0:
                    logger.info(f"✅ Generated content for {i + 1}/{len(companies)} companies")
            except Exception as e:
                logger.error(f"❌ Failed to generate content for company {company.get('company_id')}: {e}")
                failed.append(company.get('company_id'))
                prepared.append(company)

        if failed:
            shown = ", ".join(str(cid) for cid in failed[:10])
            more = f" and {len(failed) - 10} more" if len(failed) > 10 else ""
            logger.warning(
                f"⚠️ Content generation failed for {len(failed)} of {len(companies)} "
                f"companies ({shown}{more}) — they will be recorded as failed, not sent"
            )
        logger.info(
            f"✅ Content generation complete: {len(prepared) - len(failed)}/{len(companies)} "
            f"companies have content"
        )
        return prepared

    def prepare_single_company(
        self,
        company: Dict,
        send_date: Optional[datetime] = None
    ) -> Dict:
        """Prepare single company — useful for testing or single email generation."""
        if send_date is None:
            send_date = datetime.now()

        result = self.generator.generate_all(
            company, send_date, campaign_dates=self.campaign_dates
        )
        return self._build_company_output(company, result)
    
    def get_template_sets(self) -> List[str]:
        """Get list of available template sets"""
        return self.generator.list_template_sets()
    
    def get_template_set_info(self, template_set: Optional[str] = None) -> Dict:
        """Get info about template set"""
        return self.generator.get_template_set_info(template_set)
    
    def switch_template_set(self, template_set: str):
        """Switch to different template set"""
        self.template_set = template_set
        self.generator.set_template_set(template_set)
        logger.info(f"✅ Switched to template set: {template_set}")
    
    def reload_templates(self):
        """Reload templates from disk (for hot-reload)"""
        self.generator.loader.reload()
        logger.info("✅ Templates reloaded")


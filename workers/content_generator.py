#!/usr/bin/env python3
"""Content generator: a firm's email, letter and contact-form texts.

Renders the active profile's templates (template loader) through the
template engine, with the campaign's dates.
"""

from datetime import datetime, timedelta
from typing import Dict, Any, Optional
import random

from shared.person_name import is_usable_person_name

from .template_engine import TemplateEngine
from .template_loader import TemplateLoader


class ContentGenerator:
    """
    Professional content generator
    
    Features:
    - External templates (easily editable)
    - Dynamic date calculation
    - Template engine with filters
    - Support for multiple template sets
    """
    
    def __init__(
        self,
        template_loader: Optional[TemplateLoader] = None,
        template_engine: Optional[TemplateEngine] = None,
        settings: Optional[Dict] = None
    ):
        """
        Initialize generator
        
        Args:
            template_loader: Template loader (default: create new)
            template_engine: Template engine (default: create new)
            settings: Generator settings
        """
        self.loader = template_loader or TemplateLoader()
        self.engine = template_engine or TemplateEngine()
        
        self.settings = settings or {
            'days_before_letter1': 14,
            'days_before_letter2': 7,
            'terminlink': '',
            'work_hours_start': 9,
            'work_hours_end': 17,
        }
    
    def generate_all(
        self,
        company_data: Dict[str, Any],
        send_date: Optional[datetime] = None,
        template_set: Optional[str] = None,
        campaign_dates: Optional[Dict] = None
    ) -> Dict[str, Any]:
        """
        Generate ALL content types for a company

        Args:
            company_data: Company and template data
            send_date: When email will be sent (default: now)
            template_set: Template set to use (default: active)
            campaign_dates: Pre-calculated dates from campaign_tab (single source of truth).
                            Dict with 'letter_1_date' and 'letter_2_date' as date objects.
                            If provided, these override the internal date calculation.

        Returns:
            Dict with all generated content + metadata
        """
        if send_date is None:
            send_date = datetime.now()

        # Calculate dates (use campaign_dates if provided)
        dates = self._calculate_dates(send_date, campaign_dates=campaign_dates)
        
        # Prepare context for template engine
        context = self._prepare_context(company_data, dates)
        
        # Generate all message types
        result = {
            # Letters
            'letter_1_body': self._generate('letter_1', context, template_set),
            'letter_2_body': self._generate('letter_2', context, template_set),
            
            # Emails
            'email_1_body': self._generate('email_1', context, template_set),
            'email_2_body': self._generate('email_2', context, template_set),
            
            # Contact forms
            'contact_max': self._generate('contact_max', context, template_set),
            
            # Dates (for reference)
            **dates,
            
            # Metadata
            'company_id': company_data.get('company_id'),
            'firma': company_data.get('firma'),
            'generated_at': send_date.isoformat(),
            'template_set': template_set or self.loader.active_set,
        }
        
        return result
    
    def generate_single(
        self,
        template_name: str,
        company_data: Dict[str, Any],
        send_date: Optional[datetime] = None,
        template_set: Optional[str] = None,
        campaign_dates: Optional[Dict] = None
    ) -> str:
        """
        Generate single message type

        Args:
            template_name: 'letter_1', 'email_1', etc.
            company_data: Company data
            send_date: Send date
            template_set: Template set
            campaign_dates: Pre-calculated dates from campaign_tab (overrides internal calculation)

        Returns:
            Generated content
        """
        if send_date is None:
            send_date = datetime.now()

        dates = self._calculate_dates(send_date, campaign_dates=campaign_dates)
        context = self._prepare_context(company_data, dates)
        
        return self._generate(template_name, context, template_set)
    
    def _generate(
        self,
        template_name: str,
        context: Dict[str, Any],
        template_set: Optional[str] = None
    ) -> str:
        """Generate content from template"""
        # Load template
        template = self.loader.get_template(template_name, template_set)
        
        # Render with engine
        return self.engine.render_template(template_name, template, context)
    
    def _calculate_dates(
        self,
        send_date: datetime,
        campaign_dates: Optional[Dict] = None
    ) -> Dict[str, Any]:
        """
        Calculate all dates dynamically

        Args:
            send_date: When email will be sent
            campaign_dates: Pre-calculated dates from campaign_tab.
                            If provided, letter_1_date and letter_2_date are used directly
                            (single source of truth — no independent recalculation).

        Returns:
            Dict with dates in various formats
        """
        if campaign_dates and campaign_dates.get('letter_1_date') and campaign_dates.get('letter_2_date'):
            # Use pre-calculated dates from campaign_tab (single source of truth)
            letter1_date = campaign_dates['letter_1_date']
            letter2_date = campaign_dates['letter_2_date']
        else:
            # Fallback: calculate from days_before settings
            days1 = self.settings['days_before_letter1']
            days2 = self.settings['days_before_letter2']
            letter1_date = send_date.date() - timedelta(days=days1)
            letter2_date = send_date.date() - timedelta(days=days2)
        
        # Randomize email time (business hours)
        email_time = send_date.replace(
            hour=random.randint(
                self.settings.get('work_hours_start', 9),
                self.settings.get('work_hours_end', 17) - 1
            ),
            minute=random.randint(0, 59),
            second=0,
            microsecond=0
        )
        
        return {
            # German format dates
            'datum_schreiben_1': letter1_date.strftime('%d.%m.%Y'),
            'datum_schreiben_2': letter2_date.strftime('%d.%m.%Y'),
            'datum_email_1': send_date.strftime('%d.%m.%Y'),
            'uhrzeit_email_1': email_time.strftime('%H:%M'),
            
            # Date objects (for DB storage)
            'datum_schreiben_1_obj': letter1_date,
            'datum_schreiben_2_obj': letter2_date,
            'datum_email_1_obj': send_date.date(),
            'uhrzeit_email_1_obj': email_time.time(),
            
            # ISO format (for JSON/API)
            'datum_schreiben_1_iso': letter1_date.isoformat(),
            'datum_schreiben_2_iso': letter2_date.isoformat(),
            'datum_email_1_iso': send_date.date().isoformat(),
        }
    
    def _prepare_context(
        self,
        company_data: Dict[str, Any],
        dates: Dict[str, Any]
    ) -> Dict[str, Any]:
        """
        Prepare context for template engine
        
        Handles:
        - Cleaning data (None -> '')
        - Adding computed fields
        - Adding settings
        """
        # Clean data
        context = self._clean_data(company_data)
        
        # Add dates
        context.update(dates)
        
        # Add computed fields
        context['anrede_line'] = self._format_anrede_line(context)
        context['anrede_short'] = self._format_anrede_short(context)

        # Add settings
        context['terminlink'] = self.settings.get('terminlink', '[TERMINLINK]')

        # PDF attachment count → drives template conditionals so attachment
        # references ({if has_pdf_2} … Siehe Anlage) vanish when fewer PDFs
        # are attached. 0 = no PDF, 1 = letter_1 only, 2 = both.
        context.update(self._pdf_context(self.settings.get('pdf_count', 2)))

        return context

    @staticmethod
    def _pdf_context(raw_pdf_count: Any) -> Dict[str, Any]:
        """Return the pdf_count/has_pdf_* template variables, clamped to 0..2."""
        try:
            pdf_count = int(raw_pdf_count)
        except (TypeError, ValueError):
            pdf_count = 2
        pdf_count = max(0, min(2, pdf_count))
        return {
            'pdf_count': pdf_count,
            'has_pdf_1': pdf_count >= 1,
            'has_pdf_2': pdf_count >= 2,
        }
    
    def _clean_data(self, data: Dict[str, Any]) -> Dict[str, Any]:
        """Clean data — replace None with empty string; leave all other types intact."""
        return {key: ('' if value is None else value) for key, value in data.items()}
    
    @staticmethod
    def _last_name(ceo_name: str) -> str:
        """Extract last name (last word) from full ceo_name at runtime."""
        parts = ceo_name.strip().split()
        return parts[-1] if parts else ''

    def _format_anrede_line(self, data: Dict[str, str]) -> str:
        """Format formal greeting using last name only (DIN 5008 / German standard).

        Examples:
        - "Sehr geehrter Herr Müller,"
        - "Sehr geehrte Frau Schmidt,"
        - "Sehr geehrte Damen und Herren,"
        """
        gender = data.get('ceo_gender', '').strip()
        last_name = self._last_name(data.get('ceo_name', ''))

        if not is_usable_person_name(data.get('ceo_name', '')) or not last_name:
            return "Sehr geehrte Damen und Herren,"

        if gender == "Herr":
            return f"Sehr geehrter Herr {last_name},"
        elif gender == "Frau":
            return f"Sehr geehrte Frau {last_name},"
        else:
            return "Sehr geehrte Damen und Herren,"

    def _format_anrede_short(self, data: Dict[str, str]) -> str:
        """Format short greeting using last name only.

        Examples:
        - "Herr Müller"
        - "Frau Schmidt"
        - "Damen und Herren"
        """
        gender = data.get('ceo_gender', '').strip()
        last_name = self._last_name(data.get('ceo_name', ''))

        if not is_usable_person_name(data.get('ceo_name', '')) or not last_name:
            return "Damen und Herren"

        if gender in ("Herr", "Frau"):
            return f"{gender} {last_name}"
        else:
            return "Damen und Herren"
    
    def set_template_set(self, template_set: str):
        """Set active template set"""
        self.loader.set_active_set(template_set)
    
    def list_template_sets(self) -> list:
        """List available template sets"""
        return self.loader.list_template_sets()
    
    def get_template_set_info(self, template_set: Optional[str] = None) -> Dict:
        """Get template set info"""
        return self.loader.get_template_set_info(template_set)


# =============================================================================
# FACTORY - Easy creation
# =============================================================================

class ContentGeneratorFactory:
    """Factory for creating content generators"""
    
    @staticmethod
    def create(
        templates_dir: Optional[str] = None,
        template_set: Optional[str] = None,
        settings: Optional[Dict] = None
    ) -> ContentGenerator:
        """
        Create content generator

        Args:
            templates_dir: Base templates directory (default: profiles dir)
            template_set: Initial template set / profile name (default: active profile)
            settings: Generator settings

        Returns:
            ContentGenerator instance
        """
        loader = TemplateLoader(templates_dir)
        
        if template_set:
            loader.set_active_set(template_set)
        
        engine = TemplateEngine()
        
        return ContentGenerator(loader, engine, settings)


#!/usr/bin/env python3
"""
Dashboard statistics controller for emails and contact forms (PostgreSQL).
"""

from controllers.base_controller import BaseController
from shared.delivery_outcome import shown_error
from typing import Dict, List
from datetime import datetime
import logging

logger = logging.getLogger(__name__)


class StatsController(BaseController):
    """Aggregates email and form statistics for the dashboard cards and tables."""

    def __init__(self, db_manager, config, profile_name: str = 'default'):
        """
        Args:
            db_manager:   Database manager instance.
            config:       Application config.
            profile_name: Active profile name for per-profile table routing.
        """
        super().__init__(db_manager, config)
        self.profile_name = profile_name

    # ------------------------------------------------------------------
    # Internal helpers
    # ------------------------------------------------------------------

    def _parse_time(self, sent_at) -> str:
        """Parse sent_at to HH:MM — handles datetime objects and ISO strings."""
        if sent_at is None:
            return ''
        if isinstance(sent_at, str):
            try:
                return datetime.fromisoformat(sent_at).strftime('%H:%M')
            except Exception:
                return sent_at[:5] if len(sent_at) >= 5 else sent_at
        if hasattr(sent_at, 'strftime'):
            return sent_at.strftime('%H:%M')
        return str(sent_at)

    # ------------------------------------------------------------------
    # Public API
    # ------------------------------------------------------------------

    def get_dashboard_stats(self) -> Dict:
        """Return a complete stats dict for the dashboard (cards, tables, 7-day trend)."""
        try:
            return {
                'sent_today': self._get_sent_today(),
                'success_rate': self._get_success_rate_today(),
                'active_campaigns': self._get_active_count(),
                'total_sent': self._get_total_sent_emails(),
                'forms_sent': self._get_forms_sent(),
                'last_7_days': self._get_last_7_days_data(),
                'success_fail_ratio': self._get_success_fail_ratio(),
                'failed_emails_today': self._get_failed_emails_today(),
                'failed_forms_today': self._get_failed_forms_today(),
            }
        except Exception as e:
            self.handle_error(e, "Failed to get dashboard stats")
            return {
                'sent_today': 0, 'success_rate': 0.0, 'active_campaigns': 0,
                'total_sent': 0, 'forms_sent': 0,
                'last_7_days': [], 'success_fail_ratio': {'success': 0, 'failed': 0},
                'failed_emails_today': [], 'failed_forms_today': [],
            }

    # ------------------------------------------------------------------
    # Private query methods (SQL in database/repositories/stats.py)
    # ------------------------------------------------------------------

    def _get_sent_today(self) -> int:
        """Emails sent today"""
        try:
            return self.db.stats.count_emails_sent_today(self.profile_name)
        except Exception as e:
            logger.error(f"Failed to get sent today: {e}")
            return 0

    def _get_success_rate_today(self) -> float:
        """Today's email success rate"""
        try:
            outcome = self.db.stats.get_email_outcomes_today(self.profile_name)
            if outcome['total'] > 0:
                return round((outcome['success'] / outcome['total']) * 100, 1)
            return 0.0
        except Exception as e:
            logger.error(f"Failed to calculate success rate: {e}")
            return 0.0

    def _get_active_count(self) -> int:
        """Active conversations (in_process)"""
        try:
            return self.db.stats.count_active_conversations(self.profile_name)
        except Exception as e:
            logger.error(f"Failed to get active count: {e}")
            return 0

    def _get_total_sent_emails(self) -> int:
        """Total emails sent (all time)"""
        try:
            return self.db.stats.count_emails_sent(self.profile_name)
        except Exception as e:
            logger.error(f"Failed to get total sent: {e}")
            return 0

    def _get_forms_sent(self) -> int:
        """Total contact forms sent (all time)"""
        try:
            return self.db.stats.count_forms_sent(self.profile_name)
        except Exception as e:
            logger.error(f"Failed to get forms sent: {e}")
            return 0

    def _get_last_7_days_data(self) -> List[Dict]:
        """Email counts for last 7 days"""
        try:
            result = self.db.stats.get_daily_email_counts(self.profile_name, 7)
            if not result:
                return []

            data = []
            for row in result:
                date_val = row['date']
                # PG returns a date object; an ISO string is parsed as well
                if isinstance(date_val, str):
                    try:
                        date_val = datetime.fromisoformat(date_val).date()
                    except Exception:
                        pass
                if hasattr(date_val, 'strftime'):
                    data.append({
                        'date': date_val.strftime('%a'),
                        'full_date': date_val.strftime('%d.%m'),
                        'count': row['count'],
                    })
            return list(reversed(data))
        except Exception as e:
            logger.error(f"Failed to get last 7 days: {e}")
            return []

    def _get_success_fail_ratio(self) -> Dict:
        """Success vs fail (last 30 days)"""
        try:
            outcome = self.db.stats.get_email_outcomes(self.profile_name, 30)
            return {
                'success': outcome['success'] or 0,
                'failed': outcome['failed'] or 0,
            }
        except Exception as e:
            logger.error(f"Failed to get ratio: {e}")
            return {'success': 0, 'failed': 0}

    def _get_failed_emails_today(self) -> List[Dict]:
        """Today's failed emails"""
        try:
            result = self.db.stats.get_failed_emails_today(self.profile_name)
            if not result:
                return []

            failed = []
            for row in result:
                error = shown_error(row.get('error_message')) or 'Unknown error'
                if len(error) > 60:
                    error = error[:60] + '...'
                failed.append({
                    'time': self._parse_time(row['sent_at']),
                    'company': row['company_name'] or 'Unknown',
                    'city': row['city'] or '',
                    'email': row['recipient_email'],
                    'error': error,
                })
            return failed
        except Exception as e:
            logger.error(f"Failed to get failed emails: {e}")
            return []

    def _get_failed_forms_today(self) -> List[Dict]:
        """Today's failed contact forms"""
        try:
            result = self.db.stats.get_failed_forms_today(self.profile_name)
            if not result:
                return []

            failed = []
            for row in result:
                error = shown_error(row.get('error_message')) or 'Unknown error'
                if len(error) > 60:
                    error = error[:60] + '...'
                failed.append({
                    'time': self._parse_time(row['sent_at']),
                    'company': row['company_name'] or 'Unknown',
                    'city': row['city'] or '',
                    'website': row['website'] or '',
                    'error': error,
                })
            return failed
        except Exception as e:
            logger.error(f"Failed to get failed forms: {e}")
            return []

    def get_sent_statistics(self) -> Dict:
        """Return aggregated send statistics for the active profile.

        Returns:
            Dict with counts (sent, failed, pending, …), empty dict on error.
        """
        try:
            return self.db.sending.get_sent_statistics(profile_name=self.profile_name)
        except Exception as e:
            self.handle_error(e, "Failed to refresh stats")
            return {}

    def get_sent_emails(self, limit: int = 1000) -> List[Dict]:
        """Return sent-email rows for this profile (delegates to DB backend).

        Args:
            limit: Maximum number of rows to return.

        Returns:
            List of dicts with email tracking data, empty list on error.
        """
        try:
            return self.db.sending.get_sent_emails(limit=limit, profile_name=self.profile_name)
        except Exception as e:
            self.handle_error(e, "Failed to load email tracking")
            return []

    def get_sent_forms(self) -> List[Dict]:
        """Return sent contact-form rows for this profile (delegates to DB backend).

        Returns:
            List of dicts with form tracking data, empty list on error.
        """
        try:
            return self.db.forms.get_sent_forms(profile_name=self.profile_name)
        except Exception as e:
            self.handle_error(e, "Failed to load forms tracking")
            return []

    # ------------------------------------------------------------------
    # Profile Manager counters: pass-throughs without error handling, so a
    # failure reaches the dialog, which renders its counters as "—".
    # ------------------------------------------------------------------

    def get_sent_counts_by_profile(self) -> Dict[str, int]:
        """Return ``{sent_log profile key: emails sent}`` for every profile.

        Returns:
            Mapping of profile key to sent-email count.
        """
        return self.db.stats.get_sent_counts_by_profile()

    def get_reply_counts_by_profile(self) -> Dict[str, tuple]:
        """Return ``{sent_log profile key: (waiting, answered)}`` for every profile.

        Returns:
            Mapping of profile key to the reply counts.
        """
        return self.db.stats.get_reply_counts_by_profile()

    def get_scheduled_counts_by_profile(self) -> Dict[str, int]:
        """Return ``{profile UUID: companies still queued}`` for every profile.

        Returns:
            Mapping of profile UUID to queued company count.
        """
        return self.db.stats.get_scheduled_counts_by_profile()

    # ------------------------------------------------------------------
    # Cross-profile aggregate methods (for dashboard 5-card layout)
    # ------------------------------------------------------------------

    def get_sent_today_all_profiles(self) -> int:
        """Emails sent today across ALL profiles (UNION fallback without sent_log).

        Returns:
            Count of emails sent today, 0 on error.
        """
        try:
            return self.db.stats.count_emails_sent_today_all_profiles()
        except Exception as e:
            logger.error(f"get_sent_today_all_profiles failed: {e}")
            return 0

    def get_total_sent_all_profiles(self) -> int:
        """Total emails ever sent across ALL profiles (UNION fallback).

        Returns:
            Count, 0 on error.
        """
        try:
            return self.db.stats.count_emails_sent_all_profiles()
        except Exception as e:
            logger.error(f"get_total_sent_all_profiles failed: {e}")
            return 0

    def get_forms_sent_all_profiles(self) -> int:
        """Total contact forms sent across ALL profiles (UNION fallback).

        Returns:
            Count, 0 on error.
        """
        try:
            return self.db.stats.count_forms_sent_all_profiles()
        except Exception as e:
            logger.error(f"get_forms_sent_all_profiles failed: {e}")
            return 0

    def get_success_rate_today_all_profiles(self) -> float:
        """Email success rate today across ALL profiles (UNION fallback).

        Returns:
            Percentage float, 0.0 on error.
        """
        try:
            outcome = self.db.stats.get_email_outcomes_today_all_profiles()
            if outcome["total"]:
                return round(outcome["success"] / outcome["total"] * 100, 1)
            return 0.0
        except Exception as e:
            logger.error(f"get_success_rate_today_all_profiles failed: {e}")
            return 0.0

    def get_waited_today_seconds(self) -> int:
        """Return Gemini idle seconds accumulated today (from app_stats table).

        Returns:
            Integer seconds, 0 on error or if table absent.
        """
        try:
            return self.db.stats.get_stat_today("gemini_wait_seconds")
        except Exception as e:
            logger.error(f"get_waited_today_seconds failed: {e}")
            return 0

    def get_dashboard_stats_all_profiles(self) -> Dict:
        """Return 5-card dashboard stats across all profiles.

        Fast path: all four aggregates from one sent_log scan
        (``db.stats.get_cross_profile_dashboard_stats``). Falls back to the
        per-table UNION queries when that returns None (sent_log unavailable).

        Returns:
            Dict with keys: sent_today, total_sent, forms_sent, success_rate, waited_today_sec.
        """
        try:
            stats = self.db.stats.get_cross_profile_dashboard_stats()
            if stats is not None:
                stats["waited_today_sec"] = self.get_waited_today_seconds()
                return stats
            return {
                "sent_today": self.get_sent_today_all_profiles(),
                "total_sent": self.get_total_sent_all_profiles(),
                "forms_sent": self.get_forms_sent_all_profiles(),
                "success_rate": self.get_success_rate_today_all_profiles(),
                "waited_today_sec": self.get_waited_today_seconds(),
            }
        except Exception as e:
            self.handle_error(e, "Failed to get cross-profile dashboard stats")
            return {
                "sent_today": 0, "total_sent": 0, "forms_sent": 0,
                "success_rate": 0.0, "waited_today_sec": 0,
            }

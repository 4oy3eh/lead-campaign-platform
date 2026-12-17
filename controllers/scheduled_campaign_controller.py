"""Controller for scheduled campaign management.

Handles CRUD operations, company freeze/release/block, and rescheduling.
All DB writes go through the ``Database`` repositories.
"""

from __future__ import annotations

import json
import logging
from collections.abc import Callable
from datetime import date, datetime
from functools import partial
from typing import Any

logger = logging.getLogger(__name__)

# Status values for scheduled_campaigns.status
STATUS_PENDING = "pending"
STATUS_RUNNING = "running"
STATUS_COMPLETED = "completed"
STATUS_TIMED_OUT = "timed_out"
STATUS_MISSED = "missed"
STATUS_CANCELLED = "cancelled"
STATUS_RESCHEDULED = "rescheduled"

# Status values for scheduled_campaign_companies.status
COMPANY_RESERVED = "reserved"
COMPANY_SENT = "sent"
COMPANY_FAILED = "failed"
COMPANY_RELEASED = "released"
COMPANY_BLOCKED = "blocked_by_user"


def read_companies_detail(shared_db: Any, campaign_id: int) -> list[dict]:
    """A campaign's company details for the CSV export, on the calling thread's own connection.

    Meant for the export thread: psycopg2 connections must not cross threads,
    so this never falls back to the GUI thread's connection.

    Args:
        shared_db: The app's ``Database``; only its settings are used.
        campaign_id: The scheduled campaign to export.

    Returns:
        The company detail rows.

    Raises:
        OwnConnectionError: No connection of its own could be opened.
    """
    from workers.worker_base import WorkerBase

    own = WorkerBase.open_own_db(shared_db)
    try:
        return own.scheduled.get_scheduled_campaign_companies_detail(campaign_id)
    finally:
        own.disconnect()


class ScheduledCampaignController:
    """Business logic layer for scheduled campaigns.

    Args:
        db: The connected ``Database``.
    """

    def __init__(self, db) -> None:
        self._db = db

    def set_db(self, db) -> None:
        """Swap the database after a reconnect.

        Args:
            db: New connected ``Database``.
        """
        self._db = db

    # =========================================================================
    # CREATE / EDIT
    # =========================================================================

    def create_campaign(
        self,
        profile_id: str,
        profile_name: str,
        name: str,
        scheduled_date: str,
        time_start: str,
        time_end: str,
        company_ids: list[int],
        send_contact_forms: bool = False,
        filter_params: dict | None = None,
        campaign_settings: dict | None = None,
        is_test: bool = False,
    ) -> int:
        """Create a scheduled campaign and freeze the given companies.

        Returns:
            The new campaign ID.
        """
        campaign_id = self._db.scheduled.create_scheduled_campaign(
            profile_id=profile_id,
            profile_name=profile_name,
            name=name,
            scheduled_date=scheduled_date,
            time_start=time_start,
            time_end=time_end,
            send_contact_forms=send_contact_forms,
            filter_params_json=json.dumps(filter_params or {}),
            campaign_settings_json=json.dumps(campaign_settings or {}),
            is_test=is_test,
        )
        if company_ids:
            self._db.scheduled.add_companies_to_scheduled_campaign(campaign_id, company_ids)
        logger.info(
            f"Scheduled campaign #{campaign_id} '{name}' created: "
            f"{len(company_ids)} companies frozen for {scheduled_date} "
            f"{time_start}–{time_end}"
        )
        return campaign_id

    def edit_campaign(
        self,
        campaign_id: int,
        name: str | None = None,
        scheduled_date: str | None = None,
        time_start: str | None = None,
        time_end: str | None = None,
        send_contact_forms: bool | None = None,
        new_company_ids: list[int] | None = None,
        filter_params: dict | None = None,
        campaign_settings: dict | None = None,
        notes: str | None = None,
    ) -> None:
        """Edit a pending scheduled campaign.

        If *new_company_ids* is provided, the existing reserved companies are
        replaced with the new list (already-sent/failed entries are kept).
        """
        updates: dict = {}
        if name is not None:
            updates["name"] = name
        if scheduled_date is not None:
            updates["scheduled_date"] = scheduled_date
        if time_start is not None:
            updates["time_start"] = time_start
        if time_end is not None:
            updates["time_end"] = time_end
        if send_contact_forms is not None:
            updates["send_contact_forms"] = 1 if send_contact_forms else 0
        if filter_params is not None:
            updates["filter_params"] = json.dumps(filter_params)
        if campaign_settings is not None:
            updates["campaign_settings"] = json.dumps(campaign_settings)
        if notes is not None:
            updates["notes"] = notes
        if updates:
            self._db.scheduled.update_scheduled_campaign(campaign_id, **updates)
        if new_company_ids is not None:
            self._db.scheduled.replace_reserved_companies(campaign_id, new_company_ids)
        logger.info(f"Scheduled campaign #{campaign_id} edited: {list(updates.keys())}")

    # =========================================================================
    # READ
    # =========================================================================

    def get_all(
        self, status_filter: list[str] | None = None
    ) -> list[dict]:
        """Return all campaigns, optionally filtered by status."""
        return self._db.scheduled.get_scheduled_campaigns(status_filter)

    def get_pending_and_running(self) -> list[dict]:
        """Return campaigns the scheduler should act on."""
        return self._db.scheduled.get_scheduled_campaigns(
            status_filter=[STATUS_PENDING, STATUS_RUNNING]
        )

    def get_by_id(self, campaign_id: int) -> dict | None:
        """Return a single campaign by ID."""
        return self._db.scheduled.get_scheduled_campaign(campaign_id)

    def get_companies(
        self, campaign_id: int, status: str | None = None
    ) -> list[dict]:
        """Return companies for a campaign, optionally filtered by status."""
        return self._db.scheduled.get_scheduled_campaign_companies(campaign_id, status)

    def companies_detail_reader(self) -> Callable[[int], list[dict]]:
        """The CSV export's fetch: :func:`read_companies_detail` on the current database.

        Returns:
            A callable for ``CampaignExportWorker``; it runs on the export
            thread with a connection of its own.
        """
        return partial(read_companies_detail, self._db)

    def get_reserved_company_ids(self) -> set[int]:
        """Return all globally reserved company IDs (for FilterEngine)."""
        return self._db.scheduled.get_reserved_company_ids()

    def count_reserved_overlap(self, candidate_ids: list[int]) -> int:
        """Return how many of *candidate_ids* are already reserved elsewhere."""
        reserved = self._db.scheduled.get_reserved_company_ids()
        return len(reserved.intersection(candidate_ids))

    # =========================================================================
    # STATUS TRANSITIONS
    # =========================================================================

    def mark_started(self, campaign_id: int) -> None:
        """Transition campaign to 'running'."""
        self._db.scheduled.update_scheduled_campaign(
            campaign_id,
            status=STATUS_RUNNING,
            started_at=datetime.now().isoformat(sep=" ", timespec="seconds"),
        )

    def mark_completed(self, campaign_id: int) -> None:
        """Transition campaign to 'completed'."""
        self._db.scheduled.update_scheduled_campaign(
            campaign_id,
            status=STATUS_COMPLETED,
            completed_at=datetime.now().isoformat(sep=" ", timespec="seconds"),
        )

    def mark_missed(self, campaign_id: int) -> None:
        """Transition campaign to 'missed' (date passed, never ran)."""
        self._db.scheduled.update_scheduled_campaign(campaign_id, status=STATUS_MISSED)

    def mark_timed_out(self, campaign_id: int) -> None:
        """Transition campaign to 'timed_out' (ran but time_end passed)."""
        self._db.scheduled.update_scheduled_campaign(
            campaign_id,
            status=STATUS_TIMED_OUT,
            completed_at=datetime.now().isoformat(sep=" ", timespec="seconds"),
        )

    def mark_cancelled(self, campaign_id: int) -> None:
        """Cancel a campaign and release all reserved companies."""
        self.release_all_reserved(campaign_id)
        self._db.scheduled.update_scheduled_campaign(campaign_id, status=STATUS_CANCELLED)
        logger.info(f"Scheduled campaign #{campaign_id} cancelled, companies released")

    # =========================================================================
    # COMPANY STATUS
    # =========================================================================

    def on_company_sent(self, campaign_id: int, company_id: int) -> None:
        """Record a successful send for a company in this campaign."""
        self._db.scheduled.update_scheduled_company_status(
            campaign_id,
            company_id,
            COMPANY_SENT,
            sent_at=datetime.now().isoformat(sep=" ", timespec="seconds"),
        )

    def on_company_failed(
        self, campaign_id: int, company_id: int, error_message: str
    ) -> None:
        """Record a send failure for a company in this campaign."""
        self._db.scheduled.update_scheduled_company_status(
            campaign_id,
            company_id,
            COMPANY_FAILED,
            error_message=error_message[:500] if error_message else None,
        )

    def file_already_mailed(self, campaign_id: int) -> int:
        """File the reserved firms its profile mailed since the campaign was planned.

        Called before a campaign starts: such a firm was mailed by an earlier
        run whose status write failed, and Reschedule handed it on reserved.
        A mail that may have arrived is filed failed with its note; a firm
        that certainly got nothing stays reserved and is mailed.

        Args:
            campaign_id: The campaign about to start.

        Returns:
            How many firms were filed.
        """
        mailed = self._db.scheduled.get_reserved_already_mailed(campaign_id)
        for row in mailed:
            if row["status"] == "failed":
                self.on_company_failed(campaign_id, row["company_id"], row["error_message"])
            else:
                self.on_company_sent(campaign_id, row["company_id"])
        if mailed:
            logger.warning(
                f"Campaign #{campaign_id}: {len(mailed)} reserved firm(s) were already "
                f"mailed by an earlier run - filed, not mailed again"
            )
        return len(mailed)

    # =========================================================================
    # UNFREEZE / BLOCK
    # =========================================================================

    def release_company(self, campaign_id: int, company_id: int) -> None:
        """Unfreeze a single company (soft-fail: stays retryable in emails_sent)."""
        self._db.scheduled.release_scheduled_company(campaign_id, company_id)

    def block_company(self, campaign_id: int, company_id: int) -> None:
        """Block a company permanently (hardens emails_sent.status → 'blocked')."""
        self._db.scheduled.block_scheduled_company(campaign_id, company_id)

    def release_test_campaign(self, campaign_id: int) -> int:
        """Undo a test campaign: delete emails_sent + mark companies released.

        Only intended for is_test=True campaigns. Returns number of emails_sent
        rows deleted.
        """
        deleted = self._db.scheduled.release_test_campaign(campaign_id)
        logger.info(
            f"Test campaign #{campaign_id} released: {deleted} emails_sent rows deleted"
        )
        return deleted

    def release_all_reserved(self, campaign_id: int) -> None:
        """Release all companies still in 'reserved' state for a campaign."""
        companies = self._db.scheduled.get_scheduled_campaign_companies(
            campaign_id, status=COMPANY_RESERVED
        )
        for c in companies:
            self._db.scheduled.release_scheduled_company(campaign_id, c["company_id"])
        if companies:
            logger.info(
                f"Released {len(companies)} reserved companies "
                f"from campaign #{campaign_id}"
            )

    def release_all_failed(self, campaign_id: int) -> None:
        """Release all companies in 'failed' state (make retryable)."""
        companies = self._db.scheduled.get_scheduled_campaign_companies(
            campaign_id, status=COMPANY_FAILED
        )
        for c in companies:
            self._db.scheduled.release_scheduled_company(campaign_id, c["company_id"])
        if companies:
            logger.info(
                f"Released {len(companies)} failed companies "
                f"from campaign #{campaign_id}"
            )

    def release_companies(
        self, campaign_id: int, company_ids: list[int]
    ) -> None:
        """Release a specific list of companies from a campaign."""
        for company_id in company_ids:
            self._db.scheduled.release_scheduled_company(campaign_id, company_id)

    def block_companies(self, campaign_id: int, company_ids: list[int]) -> None:
        """Block a specific list of companies from a campaign."""
        for company_id in company_ids:
            self._db.scheduled.block_scheduled_company(campaign_id, company_id)

    # =========================================================================
    # RESCHEDULE
    # =========================================================================

    def reschedule_remaining(
        self,
        original_campaign_id: int,
        new_date: str,
        new_time_start: str,
        new_time_end: str,
    ) -> int:
        """Create a new campaign with the remaining reserved companies.

        The original campaign is marked as 'rescheduled'.  The new campaign
        gets a *parent_id* pointing back to the original.

        Returns:
            ID of the newly created campaign.
        """
        original = self._db.scheduled.get_scheduled_campaign(original_campaign_id)
        if original is None:
            raise ValueError(f"Campaign #{original_campaign_id} not found")

        reserved = self._db.scheduled.get_scheduled_campaign_companies(
            original_campaign_id, status=COMPANY_RESERVED
        )
        company_ids = [c["company_id"] for c in reserved]

        new_id = self._db.scheduled.create_scheduled_campaign(
            profile_id=original["profile_id"],
            profile_name=original["profile_name"],
            name=original["name"],
            scheduled_date=new_date,
            time_start=new_time_start,
            time_end=new_time_end,
            send_contact_forms=bool(original.get("send_contact_forms")),
            filter_params_json=original.get("filter_params") or "{}",
            campaign_settings_json=original.get("campaign_settings") or "{}",
            # Keep the test tag: without it a rescheduled test campaign would
            # reappear under 'All' and lose its Release (undo) action.
            is_test=bool(original.get("is_test")),
        )
        # Set parent reference
        self._db.scheduled.update_scheduled_campaign(new_id, parent_id=original_campaign_id)

        if company_ids:
            self._db.scheduled.add_companies_to_scheduled_campaign(new_id, company_ids)
            # Release from original
            for cid in company_ids:
                self._db.scheduled.release_scheduled_company(original_campaign_id, cid)

        self._db.scheduled.update_scheduled_campaign(
            original_campaign_id, status=STATUS_RESCHEDULED
        )
        logger.info(
            f"Rescheduled {len(company_ids)} companies from "
            f"campaign #{original_campaign_id} → new campaign #{new_id} on {new_date}"
        )
        return new_id

    # =========================================================================
    # DELETE
    # =========================================================================

    def delete_campaign(self, campaign_id: int) -> None:
        """Delete a scheduled campaign and release all reserved companies first."""
        self.release_all_reserved(campaign_id)
        self._db.scheduled.delete_scheduled_campaign(campaign_id)
        logger.info(f"Scheduled campaign #{campaign_id} deleted")

    # =========================================================================
    # HELPERS
    # =========================================================================

    def get_campaign_settings(self, campaign_id: int) -> dict:
        """Return deserialized campaign_settings JSON for a campaign."""
        campaign = self._db.scheduled.get_scheduled_campaign(campaign_id)
        if not campaign:
            return {}
        raw = campaign.get("campaign_settings") or "{}"
        try:
            return json.loads(raw)
        except (json.JSONDecodeError, TypeError):
            return {}

    def get_filter_params(self, campaign_id: int) -> dict:
        """Return deserialized filter_params JSON for a campaign."""
        campaign = self._db.scheduled.get_scheduled_campaign(campaign_id)
        if not campaign:
            return {}
        raw = campaign.get("filter_params") or "{}"
        try:
            return json.loads(raw)
        except (json.JSONDecodeError, TypeError):
            return {}

    def is_due_now(self, campaign: dict) -> bool:
        """Return True if a pending campaign should start right now."""
        today = date.today().isoformat()
        if campaign.get("scheduled_date") != today:
            return False
        now_str = datetime.now().strftime("%H:%M")
        return (
            campaign.get("time_start", "00:00") <= now_str
            <= campaign.get("time_end", "23:59")
        )

    def detect_missed_campaigns(
        self, active_campaign_ids: set[int] | None = None
    ) -> list[dict]:
        """Detect and mark campaigns that should have run but didn't.

        Args:
            active_campaign_ids: Set of campaign IDs that have a live worker right
                now (from CampaignSchedulerService._running_ids).  Any campaign
                with status=running that is NOT in this set is an orphan from a
                previous app session and will be marked timed_out.

        Returns:
            List of campaigns that were just marked as missed/timed_out.
        """
        today = date.today().isoformat()
        now_str = datetime.now().strftime("%H:%M")
        active = active_campaign_ids or set()
        affected = []

        candidates = self.get_pending_and_running()
        for c in candidates:
            sc_date = c.get("scheduled_date", "")
            time_end = c.get("time_end", "23:59")
            status = c.get("status")
            cid = c["id"]

            # Past date — fully missed or crashed on a previous day
            if sc_date < today:
                if status == STATUS_PENDING:
                    self.mark_missed(cid)
                elif status == STATUS_RUNNING:
                    self.mark_timed_out(cid)
                affected.append(self._db.scheduled.get_scheduled_campaign(cid))
                continue

            # Today, time window already closed
            if sc_date == today and now_str > time_end:
                if status == STATUS_PENDING:
                    self.mark_missed(cid)
                elif status == STATUS_RUNNING:
                    self.mark_timed_out(cid)
                affected.append(self._db.scheduled.get_scheduled_campaign(cid))
                continue

            # Today, time window still open — but campaign is "running" without
            # a live worker (app was restarted mid-campaign).
            if sc_date == today and status == STATUS_RUNNING and cid not in active:
                logger.warning(
                    f"Campaign #{cid} is status=running but has no active worker "
                    "(likely orphaned by app restart) — marking timed_out"
                )
                self.mark_timed_out(cid)
                affected.append(self._db.scheduled.get_scheduled_campaign(cid))

        return [c for c in affected if c is not None]

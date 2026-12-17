"""Controller for scheduled followup management.

A scheduled followup is created automatically when a campaign completes
(default: campaign.completed_at + 14 days).  The user can change the date
or cancel before it fires.

Status flow:
    pending  →  running  →  completed
                          ↘  failed     (worker crashed — reschedule to retry)
             ↓ (scheduled_date passed while app was closed)
            missed                       (reschedule to re-activate)
             ↓ (cancelled by user — also from missed/failed)
            cancelled

A followup never fires outside its send window: not before its time_start
(default 09:00 when unset) and not after ``followup.latest_send_time``
(config.json, default 18:00). A followup whose date passed is marked
'missed' instead of firing on the next app start.
"""

from __future__ import annotations

import json
import logging
from datetime import date, datetime, time as dtime, timedelta

logger = logging.getLogger(__name__)

STATUS_PENDING = "pending"
STATUS_RUNNING = "running"
STATUS_COMPLETED = "completed"
STATUS_FAILED = "failed"
STATUS_MISSED = "missed"
STATUS_CANCELLED = "cancelled"

_DEFAULT_FOLLOWUP_DAYS = 14
_DEFAULT_SEND_START = "09:00"   # used when a followup has no time_start
_DEFAULT_SEND_CUTOFF = "18:00"  # overridable via config followup.latest_send_time


def _parse_hhmm(value: str | None, fallback: str) -> dtime:
    """Parse 'HH:MM' into a time, falling back on invalid input."""
    for candidate in (value, fallback):
        if not candidate:
            continue
        try:
            hh, mm = str(candidate).split(":")
            return dtime(int(hh), int(mm))
        except (ValueError, AttributeError):
            continue
    return dtime(9, 0)


class ScheduledFollowupController:
    """Business logic for scheduled followups.

    Args:
        db:     The connected ``Database``.
        config: Optional ConfigManager — provides followup.latest_send_time.
    """

    def __init__(self, db, config=None) -> None:
        self._db = db
        self._config = config

    def set_db(self, db) -> None:
        """Swap the database after a reconnect.

        Args:
            db: New connected ``Database``.
        """
        self._db = db

    def _send_cutoff(self) -> dtime:
        """Latest local time a followup may still start sending."""
        raw = self._config.settings.followup.latest_send_time if self._config else None
        return _parse_hhmm(raw, _DEFAULT_SEND_CUTOFF)

    # =========================================================================
    # CREATE
    # =========================================================================

    def create_manual(
        self,
        profile_id: str,
        profile_name: str,
        scheduled_date: str,
        email_sent_ids: list[int],
        time_start: str | None = None,
        delay_seconds: int | None = None,
    ) -> int:
        """Create a manual scheduled followup for specific emails_sent rows.

        Args:
            profile_id:     UUID of the profile.
            profile_name:   Human-readable profile name.
            scheduled_date: ISO date string 'YYYY-MM-DD' when to run.
            email_sent_ids: List of emails_sent.id values to follow up on.
            time_start:     Optional 'HH:MM' when to start (None = any time).
            delay_seconds:  Optional per-email delay override in seconds.

        Returns:
            The new followup ID.
        """
        if not email_sent_ids:
            raise ValueError("email_sent_ids must not be empty")
        ids_json = json.dumps(email_sent_ids)
        followup_id = self._db.followups.create_scheduled_followup(
            campaign_id=None,
            profile_id=profile_id,
            profile_name=profile_name,
            scheduled_date=scheduled_date,
            email_sent_ids=ids_json,
            time_start=time_start,
            delay_seconds=delay_seconds,
        )
        logger.info(
            f"Manual scheduled followup #{followup_id} created for profile "
            f"'{profile_name}' on {scheduled_date} at {time_start or 'any'} "
            f"({len(email_sent_ids)} emails, delay={delay_seconds}s)"
        )
        return followup_id

    def create_from_campaign(
        self,
        campaign_id: int,
        profile_id: str,
        profile_name: str,
        base_date: date | None = None,
        days_offset: int = _DEFAULT_FOLLOWUP_DAYS,
        time_start: str | None = None,
    ) -> int:
        """Create a followup scheduled *days_offset* days after *base_date*.

        The target date is shifted forward to Monday if it lands on a
        weekend — business followups should not go out on Sat/Sun.

        Args:
            campaign_id:  The completed campaign to follow up on.
            profile_id:   UUID of the profile.
            profile_name: Human-readable profile name.
            base_date:    Reference date (campaign completed_at). Defaults to today.
            days_offset:  Days after base_date to schedule. Defaults to 14.
            time_start:   'HH:MM' when to start sending. Defaults to 09:00.

        Returns:
            The new followup ID.
        """
        ref = base_date or date.today()
        target = ref + timedelta(days=days_offset)
        weekend_shift = (7 - target.weekday()) if target.weekday() >= 5 else 0
        target += timedelta(days=weekend_shift)
        scheduled = target.isoformat()
        # A start at or after the daily cutoff can never fire: get_due()
        # would hold it back all day and the next day it is marked missed.
        # An evening campaign therefore gets its followup in the morning.
        if time_start and _parse_hhmm(time_start, _DEFAULT_SEND_START) >= self._send_cutoff():
            logger.info(
                f"Followup for campaign #{campaign_id}: start {time_start} is past the "
                f"send cutoff — using {_DEFAULT_SEND_START}"
            )
            time_start = _DEFAULT_SEND_START
        followup_id = self._db.followups.create_scheduled_followup(
            campaign_id=campaign_id,
            profile_id=profile_id,
            profile_name=profile_name,
            scheduled_date=scheduled,
            time_start=time_start or _DEFAULT_SEND_START,
        )
        logger.info(
            f"Scheduled followup #{followup_id} created for campaign #{campaign_id} "
            f"on {scheduled} at {time_start or _DEFAULT_SEND_START} "
            f"(base={ref.isoformat()}, +{days_offset}d"
            + (f", weekend→+{weekend_shift}d" if weekend_shift else "")
            + ")"
        )
        return followup_id

    # =========================================================================
    # READ
    # =========================================================================

    def get_all(self, status_filter: list[str] | None = None) -> list[dict]:
        """Return all followups, optionally filtered by status."""
        return self._db.followups.get_scheduled_followups(status_filter)

    def get_pending(self) -> list[dict]:
        """Return all pending followups."""
        return self._db.followups.get_scheduled_followups([STATUS_PENDING])

    def get_by_id(self, followup_id: int) -> dict | None:
        """Return a single followup by ID."""
        return self._db.followups.get_scheduled_followup(followup_id)

    def get_companies(self, followup_id: int) -> list[dict]:
        """Return the firms this followup will email (still at status 'sent_1').

        Resolves the effective recipient list the same way the worker does:
        from the stored ``email_sent_ids`` for manual/edited followups, or
        from the parent campaign's sent companies for auto followups. Only
        firms still awaiting a reply (status 'sent_1') are returned — those
        are exactly the ones that would receive the second email.

        Args:
            followup_id: Followup to inspect.

        Returns:
            Firm dicts (company_name, email, ceo_name, sent_at, email_sent_id…).
        """
        followup = self._db.followups.get_scheduled_followup(followup_id)
        if not followup:
            return []
        ids = self._effective_email_sent_ids(followup)
        if not ids:
            return []
        db_profile = self._db_profile(followup)
        return self._db.followups.get_companies_for_followup_by_ids(ids, profile_name=db_profile)

    @staticmethod
    def _db_profile(followup: dict) -> str:
        """Per-profile DB tables are keyed by the profile UUID (legacy: name)."""
        return followup.get("profile_id") or followup.get("profile_name") or ""

    def _effective_email_sent_ids(self, followup: dict) -> list[int]:
        """Resolve the emails_sent.id list a followup currently targets.

        Mirrors :class:`FollowupScheduledWorker` resolution:
        - manual / previously-edited followups store the list as JSON;
        - auto followups derive it from the parent campaign's 'sent' companies
          that are still at status 'sent_1'.
        """
        raw = followup.get("email_sent_ids")
        if raw:
            try:
                parsed = json.loads(raw) if isinstance(raw, str) else raw
                if isinstance(parsed, list):
                    return [int(i) for i in parsed]
            except (ValueError, TypeError) as exc:
                logger.warning(
                    f"Followup #{followup.get('id')}: bad email_sent_ids JSON: {exc}"
                )
            return []

        campaign_id = followup.get("campaign_id")
        if not campaign_id:
            return []
        db_profile = self._db_profile(followup)
        sent_rows = self._db.scheduled.get_scheduled_campaign_companies(
            campaign_id, status="sent"
        )
        company_ids = {r["company_id"] for r in sent_rows}
        if not company_ids:
            return []
        followup_rows = self._db.followups.get_companies_for_followup(
            days_since_sent=0, profile_name=db_profile
        )
        return [
            r["email_sent_id"]
            for r in followup_rows
            if r["company_id"] in company_ids
        ]

    def get_due(self) -> list[dict]:
        """Return pending followups that may start sending right now.

        On top of the DB filter (scheduled_date <= today, time_start
        reached) this enforces the send window: nothing starts before
        09:00 when time_start is unset (legacy rows), and nothing starts
        after the latest_send_time cutoff — a followup that became due
        late in the day stays pending and is marked 'missed' the next
        day instead of going out at night.
        """
        now = datetime.now().time()
        cutoff = self._send_cutoff()
        due = []
        for fu in self._db.followups.get_pending_followups_due():
            start = _parse_hhmm(fu.get("time_start"), _DEFAULT_SEND_START)
            if start <= now <= cutoff:
                due.append(fu)
        return due

    def detect_missed_followups(self, active_ids: set[int] | None = None) -> list[dict]:
        """Mark pending followups whose date fully passed as 'missed'.

        Prevents catch-up firing: a followup that was due while the app
        was closed must not start at a random moment (night/weekend) on
        the next app start. The user re-activates it via Reschedule.

        Also files orphans as 'failed': a followup still 'running' from an
        earlier day with no live worker here was cut off by an app exit or
        crash. Left 'running' it would never fire again and has no
        Reschedule button; 'failed' has one, and a retry skips every firm
        that already got its followup. Same-day runs are left alone — they
        may belong to another PC sharing the database.

        Args:
            active_ids: Followup IDs with a live worker in this app.

        Returns:
            The followup dicts that were just marked missed or failed.
        """
        today = date.today()
        active = active_ids or set()
        missed: list[dict] = []
        for fu in self._db.followups.get_scheduled_followups([STATUS_RUNNING]):
            if fu["id"] in active:
                continue
            started = fu.get("started_at")
            started_day = started.date() if hasattr(started, "date") else None
            if started_day is None:
                try:
                    started_day = date.fromisoformat(str(started or "")[:10])
                except ValueError:
                    started_day = None
            if started_day is not None and started_day < today:
                self._db.followups.update_scheduled_followup(
                    fu["id"], status=STATUS_FAILED,
                    last_error="interrupted: the app was closed while this followup ran",
                )
                fu["status"] = STATUS_FAILED
                missed.append(fu)
                logger.warning(
                    f"Scheduled followup #{fu['id']} was still 'running' from "
                    f"{started_day.isoformat()} without a worker — marked failed "
                    f"(Reschedule sends the rest)"
                )
        for fu in self._db.followups.get_scheduled_followups([STATUS_PENDING]):
            try:
                scheduled = date.fromisoformat(str(fu.get("scheduled_date", "")))
            except ValueError:
                continue
            if scheduled < today:
                self._db.followups.update_scheduled_followup(fu["id"], status=STATUS_MISSED)
                fu["status"] = STATUS_MISSED
                missed.append(fu)
                logger.warning(
                    f"Scheduled followup #{fu['id']} marked missed "
                    f"(was due {scheduled.isoformat()})"
                )
        return missed

    def hold_over_to_next_day(self) -> list[int]:
        """Move every pending follow-up that is due to tomorrow, same time.

        What the app-wide follow-up brake does instead of sending. Holding is
        not the same as skipping a turn:

        * the follow-up is NOT sent, and not marked missed either - its date is
          moved forward, so :meth:`detect_missed_followups` has nothing to flag
          and the queue survives however long the brake stays on;
        * ``time_start`` is kept, so when it finally runs it runs at its own
          hour. That is what keeps a held follow-up from going out at night the
          moment someone switches sending back on - it waits for its time on the
          next day, which is exactly how a follow-up behaves normally.

        Called once per scheduler poll while the brake is on. Idempotent within
        a day: only rows dated today or earlier are touched, and they land on
        tomorrow, so the next poll on the same day finds nothing to do.

        Returns:
            The ids held over, for the caller to log.
        """
        today = date.today()
        tomorrow = (today + timedelta(days=1)).isoformat()
        held: list[int] = []
        for fu in self._db.followups.get_scheduled_followups([STATUS_PENDING]):
            try:
                scheduled = date.fromisoformat(str(fu.get("scheduled_date", "")))
            except ValueError:
                continue
            if scheduled > today:
                continue
            self._db.followups.update_scheduled_followup(
                fu["id"], scheduled_date=tomorrow,
            )
            held.append(fu["id"])
        if held:
            logger.info(
                f"Follow-up sending is off: {len(held)} follow-up(s) held over to "
                f"{tomorrow} at their own time ({', '.join('#' + str(i) for i in held[:10])}"
                + (f" and {len(held) - 10} more" if len(held) > 10 else "") + ")"
            )
        return held

    def normalize_profile_names(self, profile_manager) -> int:
        """Repair legacy rows that stored the profile UUID in profile_name.

        Early manual followups saved profile_id into both profile_id and
        profile_name, so the Schedule tab displayed the UUID. Resolve the
        human-readable name via *profile_manager* and persist it.

        Args:
            profile_manager: ProfileManager (uses get_profile_name_by_id).

        Returns:
            Number of rows fixed.
        """
        fixed = 0
        try:
            for fu in self._db.followups.get_scheduled_followups():
                name = fu.get("profile_name") or ""
                profile_id = fu.get("profile_id") or ""
                if not name or name != profile_id:
                    continue
                resolved = profile_manager.get_profile_name_by_id(profile_id)
                if resolved and resolved != name:
                    self._db.followups.update_scheduled_followup(
                        fu["id"], profile_name=resolved
                    )
                    fixed += 1
            if fixed:
                logger.info(f"Normalized profile_name on {fixed} scheduled followup(s)")
        except Exception as exc:
            logger.warning(f"Could not normalize followup profile names: {exc}")
        return fixed

    def followup_exists_for_campaign(self, campaign_id: int) -> bool:
        """Return True if a non-cancelled followup already exists for the campaign."""
        all_for_campaign = [
            f for f in self._db.followups.get_scheduled_followups()
            if f.get("campaign_id") == campaign_id
            and f.get("status") != STATUS_CANCELLED
        ]
        return bool(all_for_campaign)

    # =========================================================================
    # STATUS TRANSITIONS
    # =========================================================================

    def mark_started(self, followup_id: int) -> None:
        """Transition followup to 'running'."""
        self._db.followups.update_scheduled_followup(
            followup_id,
            status=STATUS_RUNNING,
            started_at=datetime.now().isoformat(sep=" ", timespec="seconds"),
        )

    def mark_imap_done(self, followup_id: int) -> None:
        """Record that the IMAP check phase has completed."""
        self._db.followups.update_scheduled_followup(followup_id, imap_done=1)

    def mark_completed(self, followup_id: int, sent: int, failed: int) -> None:
        """Transition followup to 'completed' with final counts."""
        self._db.followups.update_scheduled_followup(
            followup_id,
            status=STATUS_COMPLETED,
            sent_count=sent,
            failed_count=failed,
            completed_at=datetime.now().isoformat(sep=" ", timespec="seconds"),
            last_error=None,
        )
        logger.info(
            f"Scheduled followup #{followup_id} completed: sent={sent}, failed={failed}"
        )

    def mark_failed(
        self,
        followup_id: int,
        sent: int = 0,
        failed: int = 0,
        reason: str | None = None,
    ) -> None:
        """Transition followup to 'failed'.

        Args:
            reason: Why — kept in ``last_error`` and shown in the Scheduled
                tab, so the user knows what to fix before Reschedule.
        """
        self._db.followups.update_scheduled_followup(
            followup_id,
            status=STATUS_FAILED,
            sent_count=sent,
            failed_count=failed,
            completed_at=datetime.now().isoformat(sep=" ", timespec="seconds"),
            last_error=(reason or None) and reason[:1000],
        )
        logger.warning(
            f"Scheduled followup #{followup_id} failed" + (f": {reason}" if reason else "")
        )

    def cancel(self, followup_id: int) -> None:
        """Close a followup for good, whatever state it is waiting in.

        Pending means it never goes out. Missed and failed would not have gone
        out anyway - the scheduler only ever picks up 'pending' rows, and only
        :meth:`reschedule` puts one back there - so cancelling them changes no
        sending behaviour. What it changes is the record: a row the user has
        finished with reads 'cancelled' instead of staying red in the table.
        """
        self._db.followups.update_scheduled_followup(followup_id, status=STATUS_CANCELLED)
        logger.info(f"Scheduled followup #{followup_id} cancelled")

    def cancel_all_pending(self) -> list[int]:
        """Cancel every scheduled followup that has not gone out yet.

        The bulk form of :meth:`cancel`, for when nobody can say which firms
        answered: everything still 'pending' is cancelled, so none of it is
        sent. History stays - completed, missed and failed followups are left
        as they are, and so is one that is running right now.

        Returns:
            The ids that were cancelled.
        """
        ids = self._db.followups.cancel_pending_scheduled_followups()
        if ids:
            logger.warning(
                f"All scheduled follow-ups cancelled by the user: {len(ids)} "
                f"({', '.join('#' + str(i) for i in ids[:10])}"
                + (f" and {len(ids) - 10} more" if len(ids) > 10 else "") + ")"
            )
        else:
            logger.info("Cancel all scheduled follow-ups: none were pending")
        return ids

    # =========================================================================
    # EDIT
    # =========================================================================

    def reschedule(
        self,
        followup_id: int,
        new_date: str,
        new_time: str | None = None,
        delay_seconds: int | None = None,
    ) -> None:
        """Change the schedule for a followup and re-activate it.

        Works for pending followups (move to another date) and for
        missed/failed ones (retry): the status is reset to 'pending' so
        the scheduler picks it up again. Emails already sent in a
        partial/failed run are at status 'sent_2' and are skipped on
        the retry.

        Args:
            followup_id:   Followup to update.
            new_date:      New date in 'YYYY-MM-DD' format.
            new_time:      Optional new 'HH:MM' start time.
            delay_seconds: Optional new delay between emails in seconds.
        """
        current = self._db.followups.get_scheduled_followup(followup_id) or {}
        updates: dict = {"scheduled_date": new_date}
        if new_time is not None:
            updates["time_start"] = new_time or None
        if delay_seconds is not None:
            updates["delay_seconds"] = delay_seconds
        old_status = current.get("status")
        if old_status in (STATUS_MISSED, STATUS_FAILED):
            updates["status"] = STATUS_PENDING
            updates["last_error"] = None
        self._db.followups.update_scheduled_followup(followup_id, **updates)
        logger.info(
            f"Scheduled followup #{followup_id} rescheduled to {new_date}"
            + (f" at {new_time}" if new_time else "")
            + (f" (re-activated from {old_status})" if "status" in updates else "")
        )

    def remove_companies(self, followup_id: int, email_sent_ids: list[int]) -> int:
        """Remove specific firms from a followup so they won't be emailed.

        The followup's effective recipient list is materialized into
        ``email_sent_ids`` minus the removed entries. For an auto (campaign)
        followup this snapshots the list — the worker then runs it via the
        manual path. Firms are not blocked or released; they simply stay at
        status 'sent_1' and receive no second email from this followup.

        Args:
            followup_id:    Followup to edit.
            email_sent_ids: emails_sent.id values to drop from the followup.

        Returns:
            Number of firms actually removed.
        """
        if not email_sent_ids:
            return 0
        followup = self._db.followups.get_scheduled_followup(followup_id)
        if not followup:
            return 0
        current = self._effective_email_sent_ids(followup)
        remove_set = {int(i) for i in email_sent_ids}
        remaining = [i for i in current if i not in remove_set]
        self._db.followups.update_scheduled_followup(
            followup_id, email_sent_ids=json.dumps(remaining)
        )
        removed = len(current) - len(remaining)
        logger.info(
            f"Scheduled followup #{followup_id}: removed {removed} firm(s), "
            f"{len(remaining)} remaining"
        )
        return removed

    def delete(self, followup_id: int) -> None:
        """Permanently delete a followup record."""
        self._db.followups.delete_scheduled_followup(followup_id)
        logger.info(f"Scheduled followup #{followup_id} deleted")

    # =========================================================================
    # HELPERS
    # =========================================================================

    def is_due_now(self, followup: dict) -> bool:
        """Return True if a pending followup's scheduled_date <= today."""
        if followup.get("status") != STATUS_PENDING:
            return False
        try:
            return date.fromisoformat(followup["scheduled_date"]) <= date.today()
        except (KeyError, ValueError):
            return False

"""Background scheduler service for automatic campaign execution.

Polls every 60 seconds for pending scheduled campaigns.  When a campaign's
time window opens the service emits ``campaign_due(campaign_id)`` so that
MainWindow can prepare companies, build a CampaignSession, and start the
EmailWorker.  Auto-stop is handled here via a one-shot QTimer registered at
the moment the campaign starts.

This module intentionally has NO direct UI access — all communication goes
through Qt signals.
"""

from __future__ import annotations

import logging
from datetime import datetime
from typing import TYPE_CHECKING, Callable

from PyQt6.QtCore import QObject, QTimer, pyqtSignal

if TYPE_CHECKING:
    from controllers.scheduled_campaign_controller import ScheduledCampaignController
    from controllers.scheduled_followup_controller import ScheduledFollowupController

logger = logging.getLogger(__name__)

_POLL_INTERVAL_MS = 60_000  # 60 s


class CampaignSchedulerService(QObject):
    """QTimer-based service that polls for scheduled campaigns and followups.

    Signals:
        campaign_due(int): Emitted when a pending campaign enters its time
            window.  Carries the campaign_id — MainWindow must start it.
        campaign_timed_out(int): Emitted when a running campaign's time_end
            has passed and the worker should be stopped.
        campaigns_missed(list): Emitted (once per poll) with the list of
            campaign dicts that were just marked missed or timed_out.
        followup_due(int): Emitted when a pending followup enters its send
            window.  Carries the followup_id — MainWindow must start it.
        followups_missed(list): Emitted (once per poll) with followup dicts
            whose scheduled_date passed — they were marked 'missed' instead
            of catch-up firing.
    """

    campaign_due = pyqtSignal(int)          # campaign_id to start
    campaign_timed_out = pyqtSignal(int)    # campaign_id to stop
    campaigns_missed = pyqtSignal(list)     # list[dict] newly missed
    followup_due = pyqtSignal(int)          # followup_id to start
    followups_missed = pyqtSignal(list)     # list[dict] newly missed followups

    def __init__(
        self,
        controller: "ScheduledCampaignController",
        followup_controller: "ScheduledFollowupController | None" = None,
        parent: QObject | None = None,
        followups_enabled: "Callable[[], bool] | None" = None,
    ) -> None:
        super().__init__(parent)
        self._ctrl = controller
        self._followup_ctrl = followup_controller
        # Asked on every poll, not cached: the switch takes effect at the next
        # tick without a restart. A callable rather than the config object so
        # this service still knows nothing about where settings live.
        self._followups_enabled = followups_enabled or (lambda: True)
        self._followups_were_enabled = True
        self._running_ids: set[int] = set()  # campaigns we already signalled as due
        self._running_followup_ids: set[int] = set()  # followups already signalled

        self._poll_timer = QTimer(self)
        self._poll_timer.setInterval(_POLL_INTERVAL_MS)
        self._poll_timer.timeout.connect(self._poll)

        # One-shot timers registered per campaign_id to fire at time_end
        self._stop_timers: dict[int, QTimer] = {}

    # -------------------------------------------------------------------------
    # Lifecycle
    # -------------------------------------------------------------------------

    def start(self) -> None:
        """Start polling immediately and then every 60 s."""
        self._poll()  # immediate first check
        self._poll_timer.start()
        logger.info("CampaignSchedulerService started (60 s poll)")

    def poll_now(self) -> None:
        """Run one poll tick immediately, outside the 60 s cadence.

        Called after a campaign is created to start right now: its window is
        already open, so waiting for the next tick would only add up to a
        minute of dead time.
        """
        self._poll()

    def stop(self) -> None:
        """Stop polling and clean up all registered stop timers."""
        self._poll_timer.stop()
        for t in self._stop_timers.values():
            t.stop()
        self._stop_timers.clear()
        logger.info("CampaignSchedulerService stopped")

    # -------------------------------------------------------------------------
    # Called by MainWindow after a campaign has been successfully started
    # -------------------------------------------------------------------------

    def register_running(self, campaign_id: int) -> None:
        """Record that *campaign_id* is now running and schedule auto-stop.

        MainWindow calls this right after starting the EmailWorker so the
        scheduler knows not to fire ``campaign_due`` again and can register the
        time_end auto-stop timer.
        """
        self._running_ids.add(campaign_id)
        self._schedule_auto_stop(campaign_id)

    def unregister_running(self, campaign_id: int) -> None:
        """Remove a campaign from the running set (on completion or cancellation)."""
        self._running_ids.discard(campaign_id)
        t = self._stop_timers.pop(campaign_id, None)
        if t:
            t.stop()

    def register_followup_running(self, followup_id: int) -> None:
        """Record that *followup_id* worker is now running."""
        self._running_followup_ids.add(followup_id)

    def unregister_followup_running(self, followup_id: int) -> None:
        """Remove a followup from the running set."""
        self._running_followup_ids.discard(followup_id)

    # -------------------------------------------------------------------------
    # Internal helpers
    # -------------------------------------------------------------------------

    def _poll(self) -> None:
        """Single poll tick — detect missed/timed_out, fire due campaigns."""
        try:
            # 1. Detect campaigns that became missed or timed_out since last poll.
            # Pass active IDs so orphaned running campaigns (app restart) are caught.
            missed = self._ctrl.detect_missed_campaigns(
                active_campaign_ids=set(self._running_ids)
            )
            if missed:
                self.campaigns_missed.emit(missed)
                for c in missed:
                    self._running_ids.discard(c["id"])

            # 2. Look for pending campaigns whose time window just opened
            candidates = self._ctrl.get_pending_and_running()
            for campaign in candidates:
                cid = campaign["id"]
                if campaign.get("status") == "pending" and cid not in self._running_ids:
                    if self._ctrl.is_due_now(campaign):
                        logger.info(f"Campaign #{cid} is due — emitting campaign_due")
                        self.campaign_due.emit(cid)

            # 3. Followups: while the brake is on, hold every due one over to
            #    tomorrow at its own time - FIRST, so the rest of this block then
            #    finds nothing due and nothing date-passed to mark missed. That
            #    is the difference between holding and dropping: the queue
            #    survives, and when sending is switched back on each follow-up
            #    runs at its own hour on the next day rather than all at once at
            #    whatever time the switch was flipped.
            #
            #    The block still runs, because its other job - filing followups
            #    left 'running' by a crash - has nothing to do with the brake.
            if self._followup_ctrl and not self._followups_allowed():
                self._followup_ctrl.hold_over_to_next_day()

            # Mark date-passed ones missed (no catch-up firing at random times),
            # then fire those in their window.
            if self._followup_ctrl:
                missed_fu = self._followup_ctrl.detect_missed_followups(
                    active_ids=set(self._running_followup_ids)
                )
                if missed_fu:
                    self.followups_missed.emit(missed_fu)
                    for fu in missed_fu:
                        self._running_followup_ids.discard(fu["id"])

                due_followups = self._followup_ctrl.get_due()
                for fu in due_followups:
                    fid = fu["id"]
                    if fid not in self._running_followup_ids:
                        logger.info(f"Followup #{fid} is due — emitting followup_due")
                        self._running_followup_ids.add(fid)
                        self.followup_due.emit(fid)
        except Exception as exc:
            # DB may be temporarily unavailable (reconnecting) — skip this tick.
            logger.warning(f"CampaignSchedulerService poll skipped: {exc}")

    def _followups_allowed(self) -> bool:
        """Is follow-up sending switched on? Logged when the answer changes.

        Logged on the transition only: a poll runs every 60 s, and a line per
        tick would bury everything else in the log of a customer who leaves the
        brake on for a week.
        """
        try:
            allowed = bool(self._followups_enabled())
        except Exception as exc:
            # A broken provider must not silently release the brake.
            logger.warning(f"Followup brake state unreadable ({exc}) - treating as OFF")
            allowed = False
        if allowed != self._followups_were_enabled:
            logger.info(
                "Followup sending is now ON - scheduled followups resume"
                if allowed else
                "Followup sending is OFF - no followup is started and none is "
                "marked missed; scheduled ones wait for it to be switched back on"
            )
            self._followups_were_enabled = allowed
        return allowed

    def _schedule_auto_stop(self, campaign_id: int) -> None:
        """Register a one-shot QTimer to emit campaign_timed_out at time_end."""
        campaign = self._ctrl.get_by_id(campaign_id)
        if not campaign:
            return

        time_end_str = campaign.get("time_end", "")
        scheduled_date_str = campaign.get("scheduled_date", "")
        if not time_end_str or not scheduled_date_str:
            return

        try:
            end_dt = datetime.strptime(
                f"{scheduled_date_str} {time_end_str}", "%Y-%m-%d %H:%M"
            )
        except ValueError:
            logger.warning(
                f"Cannot parse time_end for campaign #{campaign_id}: "
                f"date={scheduled_date_str!r} time={time_end_str!r}"
            )
            return

        ms_remaining = int((end_dt - datetime.now()).total_seconds() * 1000)
        if ms_remaining <= 0:
            # Window already closed — fire immediately
            logger.info(
                f"Campaign #{campaign_id} time_end already passed — "
                "emitting campaign_timed_out immediately"
            )
            self.campaign_timed_out.emit(campaign_id)
            return

        timer = QTimer(self)
        timer.setSingleShot(True)
        timer.setInterval(ms_remaining)
        timer.timeout.connect(lambda cid=campaign_id: self._on_time_end(cid))
        timer.start()
        self._stop_timers[campaign_id] = timer
        logger.info(
            f"Auto-stop timer registered for campaign #{campaign_id} "
            f"in {ms_remaining // 1000} s (at {end_dt.strftime('%H:%M')})"
        )

    def _on_time_end(self, campaign_id: int) -> None:
        """Fired by the one-shot stop timer when time_end is reached."""
        self._stop_timers.pop(campaign_id, None)
        self._running_ids.discard(campaign_id)
        logger.info(f"Time window closed for campaign #{campaign_id} — emitting campaign_timed_out")
        self.campaign_timed_out.emit(campaign_id)

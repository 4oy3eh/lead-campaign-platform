#!/usr/bin/env python3
"""One watch over the one SES account every profile sends through.

A bad list in one profile can cost all ~94 of them their sending: AWS reviews
the account at 5 % hard bounces and may pause it at 10 %. At the old 120 s delay
a list took a day, and someone noticed. At one mail a second it is gone before
the first bounce report has been read, so the check has to run alongside.

Everything here is account-wide on purpose. There is one guard however many
campaigns run, so one ``GetAccount`` per tick, and when it stops, it stops every
mail session of every profile, because they all share what is at risk.

Bounces are counted against firm addresses only. Silent BCC copies are left out
of the denominator: whether AWS counts them is not documented, so this reads the
real share of dead addresses, the worst case of the two.

The guard decides and says so; ``ui.main_window`` does the pausing and talks to
the operator.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from typing import Any, Callable, Optional

from PyQt6.QtCore import QObject, QTimer, pyqtSignal

from shared.ses_sender import (
    ENFORCEMENT_HEALTHY,
    ENFORCEMENT_PAUSED,
    AccountState,
)
from workers.async_runner import AsyncRunner

logger = logging.getLogger(__name__)

#: How often the account and the bounces are looked at during a campaign.
#: Sets the worst case: at 1 mail/s up to 300 mails go out between two looks.
TICK_MS = 5 * 60_000

#: Why sending stopped. PAUSED and QUOTA cannot be overridden: SES refuses the
#: mail either way. REVIEW and BOUNCES are the operator's call, since AWS still
#: accepts mail.
STOP_PAUSED = "paused"
STOP_QUOTA = "quota"
STOP_REVIEW = "review"
STOP_BOUNCES = "bounces"

_ACCOUNT_STOPS = frozenset({STOP_PAUSED, STOP_QUOTA, STOP_REVIEW})


@dataclass(frozen=True)
class GuardLimits:
    """When the bounce count stops sending.

    Attributes:
        bounce_percent: Share of hard bounces that stops. Below the 5 % at which
            AWS opens a review, so there is room to act.
        min_sent: Sends before the share means anything. One bounce in five test
            mails is 20 % and says nothing about a list.
    """

    bounce_percent: float = 4.0
    min_sent: int = 50


class SesAccountGuard(QObject):
    """Watches the account while mail is going out.

    Signals:
        stop_required(code, detail, can_continue): Sending must stop. *code* is
            a ``STOP_*`` value and *detail* the figures for the message.
        quota_short(remaining, pending): What is queued will not fit the 24-hour
            quota. A warning: sending goes on until SES says otherwise.

    Args:
        read_state: Returns the account's state. Runs off the GUI thread.
        pending_recipients: Recipients still to go across all mail sessions.
        start_bounce_pass: Starts a pass over the reply mailboxes.
        limits: The bounce thresholds.
        parent: Qt parent.
    """

    stop_required = pyqtSignal(str, str, bool)
    quota_short = pyqtSignal(int, int)

    def __init__(
        self,
        read_state: Callable[[], AccountState],
        pending_recipients: Callable[[], int],
        start_bounce_pass: Callable[[], None],
        limits: GuardLimits,
        parent: Optional[QObject] = None,
    ) -> None:
        super().__init__(parent)
        self._read_state = read_state
        self._pending_recipients = pending_recipients
        self._start_bounce_pass = start_bounce_pass
        self._limits = limits
        self._active = False
        self._stop: Optional[str] = None
        self._sent = 0
        self._bounced = 0
        self._review_accepted = False
        self._quota_warned = False
        self._runner: Any = AsyncRunner(parent=self)
        self._runner.result.connect(self._on_state)
        self._timer = QTimer(self)
        self._timer.setInterval(TICK_MS)
        self._timer.timeout.connect(self._tick)

    @property
    def stopped(self) -> bool:
        """True while new mail sessions must start paused."""
        return self._stop is not None

    def set_active(self, active: bool) -> None:
        """Follow whether any mail session is running.

        The counts cover one stretch of sending, so a bounce of last week's
        campaign does not weigh on today's. A stop ends with the sessions it
        stopped.

        Args:
            active: True while a mail session is running over SES.
        """
        if active == self._active:
            return
        self._active = active
        if active:
            self._timer.start()
            self._tick()
            return
        self._timer.stop()
        self._reset()

    def note_sent(self) -> None:
        """Count one mail accepted for a firm."""
        self._sent += 1

    def note_bounced(self, count: int) -> None:
        """Count hard bounces found by a pass over the reply mailboxes.

        Args:
            count: Rows the pass retired as undeliverable.
        """
        if not self._active or count <= 0:
            return
        self._bounced += count
        limits = self._limits
        if self._sent < limits.min_sent or self._stop is not None:
            return
        if self._bounced * 100 >= limits.bounce_percent * self._sent:
            self._raise_stop(STOP_BOUNCES, f"{self._bounced}/{self._sent}", True)

    def release(self) -> None:
        """Take the operator's decision to go on.

        The bounce count restarts, so only new bounces can stop the run again,
        and an accepted review stays accepted until sending ends.
        """
        if self._stop == STOP_REVIEW:
            self._review_accepted = True
        self._stop = None
        self._sent = 0
        self._bounced = 0

    def _reset(self) -> None:
        self._stop = None
        self._sent = 0
        self._bounced = 0
        self._review_accepted = False
        self._quota_warned = False

    def _tick(self) -> None:
        self._runner.run(self._read_state)
        self._start_bounce_pass()

    def _raise_stop(self, code: str, detail: str, can_continue: bool) -> None:
        self._stop = code
        logger.error(f"SES guard stops sending: {code} ({detail})")
        self.stop_required.emit(code, detail, can_continue)

    def _on_state(self, state: Optional[AccountState]) -> None:
        """Judge a fresh account state, on the GUI thread.

        Args:
            state: The account's state. A failed read arrives as nothing at all
                from ``AsyncRunner``: it says nothing about the account, and the
                next tick asks again.
        """
        if state is None or not self._active:
            return
        logger.info(
            f"SES account: {state.enforcement or '?'}, sent "
            f"{state.sent_24h:.0f} of {state.max_24h:.0f} in 24 h, "
            f"max {state.max_rate:g}/s"
        )
        stop = self._judge(state)
        if stop is None:
            if self._stop in _ACCOUNT_STOPS:
                logger.info(f"SES guard: {self._stop} no longer applies")
                self._stop = None
            self._warn_about_quota(state)
            return
        code, detail, can_continue = stop
        if self._stop != code:
            self._raise_stop(code, detail, can_continue)

    def _judge(self, state: AccountState) -> Optional[tuple[str, str, bool]]:
        """Return what this state forbids, as ``(code, detail, can_continue)``."""
        if state.enforcement == ENFORCEMENT_PAUSED or not state.sending_enabled:
            return STOP_PAUSED, state.enforcement, False
        if state.remaining_24h == 0:
            return STOP_QUOTA, f"{state.max_24h:.0f}", False
        healthy = state.enforcement in ("", ENFORCEMENT_HEALTHY)
        if not healthy and not self._review_accepted:
            return STOP_REVIEW, state.enforcement, True
        return None

    def _warn_about_quota(self, state: AccountState) -> None:
        remaining = state.remaining_24h
        if remaining is None or self._quota_warned:
            return
        pending = self._pending_recipients()
        if pending > remaining:
            self._quota_warned = True
            logger.warning(
                f"SES quota: {remaining:.0f} left, {pending} recipients queued"
            )
            self.quota_short.emit(int(remaining), pending)

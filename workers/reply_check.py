#!/usr/bin/env python3
"""The reply check, once: load pending → scan → record → advance the watermark.

Four callers used to write this cycle out by hand — the manual button, both
follow-up senders and the periodic watch — and they had already diverged once:
two of them read a different mailbox than the other two. This is the cycle, and
they all run it.

**A pass is scoped to a mailbox, never to a single profile.** ``ScanState``
remembers how far a folder has been read as ``host|user|folder``; it does not
record *whose* pending rows were in the matcher. So a pass that carried one
profile's rows, found nothing and advanced the mark would hide a reply meant for
another profile of the same mailbox — permanently, because UIDs below the mark
are never fetched again. Covering the whole account makes the mark honest, and
it costs nothing: the profiles share one connection and one query.

**The watermark is advanced only when the answers are safe.** The scanner hands
its marks out in :attr:`ScanResult.folder_marks` and writes nothing itself; this
module applies them after the matches are recorded, and only when the pass was
whole: not stopped, no failed write, and no row appearing underneath it. A mark
saved over an unrecorded reply puts that UID below the watermark for good.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass, field
from typing import Any, Callable, List, Optional

from shared.reply_mailbox import MailboxGroup
from workers.reply_scanner import ReplyCheckError, ReplyMatcher, ReplyScanner, ScanState

logger = logging.getLogger(__name__)

__all__ = ["CheckReport", "ReplyCheck"]

#: What a failing mailbox does to the rest of the pass.
ON_ERROR_RAISE = "raise"      # pre-send: a check that could not run stops the send
ON_ERROR_COLLECT = "collect"  # the watch: one bad mailbox must not stop the others


@dataclass
class CheckReport:
    """What one run of the check did.

    Attributes:
        recorded: Pending rows marked ``in_process``.
        bounced: Pending rows retired as undeliverable after a hard bounce.
        accounts: Mailboxes actually opened (an account with nothing pending is
            not one of them).
        scanned: Messages inspected across all of them.
        errors: Mailboxes that could not be read, as text. Empty in
            ``raise`` mode, because the first one aborts.
        marks_withheld: Accounts whose watermark was deliberately NOT advanced,
            and why. Not a failure — the window is simply read again next time.
    """

    recorded: int = 0
    bounced: int = 0
    accounts: int = 0
    scanned: int = 0
    errors: List[str] = field(default_factory=list)
    marks_withheld: List[str] = field(default_factory=list)


class ReplyCheck:
    """Run the reply check over one or more mailbox accounts.

    Args:
        db: Database manager. Used for
            ``get_pending_emails_all_profiles`` and ``update_email_status``.
        state: Where the per-folder watermarks live. Pass ``ScanState()`` for a
            deliberate full re-scan.
        scanner_factory: Test hook; builds the scanner for an account.
    """

    def __init__(
        self,
        db,
        state: Optional[ScanState] = None,
        scanner_factory: Optional[Callable[..., Any]] = None,
    ) -> None:
        self.db = db
        self.state = state if state is not None else ScanState.default()
        self._scanner_factory = scanner_factory or ReplyScanner

    def run(
        self,
        groups: List[MailboxGroup],
        is_stopped: Callable[[], bool] = lambda: False,
        on_error: str = ON_ERROR_COLLECT,
        progress: Optional[Callable[[int, int], None]] = None,
        on_recorded: Optional[Callable[[dict], None]] = None,
    ) -> CheckReport:
        """Check every account in *groups*.

        Args:
            groups: From ``shared.reply_mailbox.group_by_account``.
            is_stopped: Polled between messages and accounts; True ends the run.
            on_error: ``"raise"`` — a mailbox that cannot be read raises, so a
                caller about to send stops. ``"collect"`` — record it and carry
                on to the next mailbox.
            progress: Passed to the scanner, ``(current, total)``.
            on_recorded: Called with each row as it is marked answered.

        Returns:
            What the run did.

        Raises:
            ReplyCheckError: In ``raise`` mode, when a mailbox cannot be read.
        """
        report = CheckReport()
        for group in groups:
            if is_stopped():
                break
            self._check_account(group, report, is_stopped, on_error, progress, on_recorded)
        self.state.save()
        return report

    # ── one account ───────────────────────────────────────────────────────

    def _check_account(
        self,
        group: MailboxGroup,
        report: CheckReport,
        is_stopped: Callable[[], bool],
        on_error: str,
        progress: Optional[Callable[[int, int], None]],
        on_recorded: Optional[Callable[[dict], None]],
    ) -> None:
        account = group.account
        pending = self._pending(group)
        if pending is None:
            message = f"pending rows for {account.user} could not be loaded"
            if on_error == ON_ERROR_RAISE:
                raise ReplyCheckError(message)
            report.errors.append(message)
            return
        if not pending:
            # Nothing is waiting for an answer here, so nothing needs reading.
            # The common case, and it costs no network at all.
            logger.debug(f"Reply check: nothing pending for {account.user}")
            return

        scanner = self._scanner_factory(
            account, set(account.own), is_stopped=is_stopped, progress=progress,
            # The SAME store this service advances. Without it the scanner
            # builds its own from the default file, reads watermarks nobody is
            # writing and re-reads the whole window on every pass.
            state=self.state,
        )
        try:
            result = scanner.scan(pending)
        except ReplyCheckError as exc:
            if on_error == ON_ERROR_RAISE:
                raise
            logger.warning(f"Reply check: {account.user}: {exc}")
            report.errors.append(f"{account.user}: {exc}")
            return

        report.accounts += 1
        report.scanned += result.scanned

        failures = 0
        for record in result.matched:
            if is_stopped():
                break
            # Replies found before a Stop are real replies: record them.
            if self._record(record):
                report.recorded += 1
                if on_recorded:
                    on_recorded(record)
            else:
                failures += 1

        # Hard bounces retire the row. Under SMTP a dead mailbox was refused
        # at RCPT TO and recorded as failed on the spot; Amazon SES has no such
        # stage, so this notice is the only thing that ever says the address is
        # gone. Left unrecorded it meant a follow-up two weeks later and the
        # firm excluded from every later campaign as already written to.
        for record in result.bounced:
            if is_stopped():
                break
            if self._record_bounce(record):
                report.bounced += 1
            else:
                failures += 1

        self._advance(
            group, result, report, failures,
            stopped=is_stopped(), seen=set(pending_keys(pending)),
        )

    def _pending(self, group: MailboxGroup) -> Optional[List[dict]]:
        """The account's pending rows, or None when they could not be read.

        None rather than an empty list on purpose: "nothing is waiting" and
        "the question could not be asked" must not look alike — answering the
        second as the first is how a firm that replied gets a follow-up anyway.
        """
        try:
            return self.db.sending.get_pending_emails_all_profiles(list(group.db_keys))
        except Exception as exc:
            logger.error(f"Reply check: pending rows for {group.account.user}: {exc}")
            return None

    def _record(self, record: dict) -> bool:
        """Mark one row answered. False when the write failed."""
        try:
            self.db.sending.update_email_status(
                record["id"], "in_process", profile_name=record.get("profile_name"),
            )
            return True
        except Exception as exc:
            logger.error(
                f"Reply check: could not mark id={record.get('id')} "
                f"({record.get('profile_name')}) in_process: {exc}"
            )
            return False

    def _record_bounce(self, record: dict) -> bool:
        """Retire one row whose address is permanently undeliverable.

        ``failed`` and not a new status: it drops the row out of
        ``get_pending_emails`` so no follow-up is sent, it shows in Tracking
        beside the other delivery failures, and a later successful send to the
        same company replaces it — ``mark_email_sent`` clears a company's
        previous failed row.

        Returns:
            False when the write failed, so the caller can withhold the
            watermark and look at this bounce again next time.
        """
        reason = (
            f"Hard bounce ({record.get('bounce_status') or '5.x.x'})"
            + (f" for {record['bounce_recipient']}"
               if record.get("bounce_recipient") else "")
        )
        try:
            self.db.sending.update_email_status(
                record["id"], "failed", error_message=reason,
                profile_name=record.get("profile_name"),
            )
            return True
        except Exception as exc:
            logger.error(
                f"Reply check: could not retire id={record.get('id')} "
                f"({record.get('profile_name')}) after a bounce: {exc}"
            )
            return False

    def _advance(
        self,
        group: MailboxGroup,
        result,
        report: CheckReport,
        failures: int,
        stopped: bool,
        seen: set,
    ) -> None:
        """Advance the watermarks, but only if this pass may be trusted with them.

        Three ways a pass forfeits that trust, all of them meaning "some message
        in this window has not been judged":

        * it was stopped part-way;
        * an answer it found could not be written down;
        * a row appeared underneath it - a campaign sent while it was reading,
          so its matcher never knew about that mail and cannot have matched a
          reply to it.

        Withholding a mark costs one re-read of the window. Advancing one
        wrongly costs the reply, permanently.
        """
        account = group.account
        reason = None
        if stopped:
            reason = "the pass was stopped part-way"
        elif failures:
            reason = f"{failures} answer(s) could not be recorded"
        else:
            rows = self._pending(group)
            if rows is None:
                reason = "the pending set could not be re-read"
            elif set(pending_keys(rows)) - seen:
                reason = "mail was sent while the pass was reading"

        if reason:
            report.marks_withheld.append(f"{account.user}: {reason}")
            logger.info(
                f"Reply check: watermark for {account.user} not advanced - {reason}. "
                f"That window is read again next time."
            )
            return
        self.state.apply(account, result.folder_marks)


def pending_keys(rows: List[dict]):
    """Identity of each pending row, matching ``ReplyMatcher.record_key``."""
    return [ReplyMatcher.record_key(row) for row in rows]

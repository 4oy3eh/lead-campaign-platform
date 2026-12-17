#!/usr/bin/env python3
"""The one QThread that runs a reply check — periodic or on demand.

Replaces ``imap_worker.IMAPWorker`` and ``reply_watch_worker.ReplyWatchWorker``,
which were two QThreads around the same cycle and had already drifted: they
resolved the mailbox differently, so the "Check replies" button and the periodic
watch could read different mailboxes for the same profile.

The cycle itself is ``workers.reply_check.ReplyCheck``; this only supplies a
thread, a database connection of its own and Qt signals.

**Scope is a mailbox, not a profile**, even when one profile asked for the
check. ``ScanState`` remembers how far a folder was read per mailbox, not per
profile, so a pass that carried one profile's rows and advanced the mark would
hide another profile's reply for good. The button reports its own profile's
count separately, so covering the whole account is invisible to the user.
"""

from __future__ import annotations

import logging
from typing import Callable, List, Optional

from PyQt6.QtCore import QThread, pyqtSignal

from shared.reply_mailbox import MailboxGroup, group_by_account
from workers.reply_check import ON_ERROR_COLLECT, ReplyCheck
from workers.worker_base import WorkerBase

logger = logging.getLogger(__name__)

__all__ = ["ReplyCheckWorker", "groups_for_all_profiles"]


def groups_for_all_profiles(profile_manager, app_config) -> List[MailboxGroup]:
    """Every profile, grouped by the mailbox its replies arrive in.

    Reading ~100 small ``profile.json`` files takes a few milliseconds, and the
    caller runs this inside the worker thread, so a renamed or newly created
    profile is picked up on the next pass with no extra plumbing.

    Args:
        profile_manager: Shared ProfileManager. Only read from.
        app_config: The app's ConfigManager.

    Returns:
        One group per distinct mailbox.
    """
    entries = []
    for name in profile_manager.list_profiles():
        try:
            profile = profile_manager.load_profile(name)
            db_key = profile_manager.get_profile_id(name)
        except Exception as exc:
            logger.warning(f"Reply check: profile '{name}' unreadable: {exc}")
            continue
        entries.append((name, db_key, profile))
    return group_by_account(entries, app_config)


class ReplyCheckWorker(QThread):
    """Run a reply check off the GUI thread.

    Signals:
        log: Human-readable progress line.
        reply_found: ``(email_sent_id, profile_key, recipient_email)`` per
            answered row, as it is recorded.
        check_done: ``(recorded, accounts)`` on every exit path, so the caller
            can always re-enable its button or re-arm its timer.
        error: A mailbox that could not be read. One failure does not stop the
            others.
        progress: ``(current, total)`` from the scanner.

    Args:
        db_manager: Shared DB manager; the thread opens its own connection.
        groups: Callable returning the mailbox groups to check. Called inside
            the thread, so reading the profiles never touches the GUI thread.
        state: Where the watermarks live; defaults to the shared file.
    """

    log = pyqtSignal(str)
    reply_found = pyqtSignal(int, str, str)
    check_done = pyqtSignal(int, int)
    bounces_found = pyqtSignal(int)  # hard bounces retired by this pass
    error = pyqtSignal(str)
    progress = pyqtSignal(int, int)

    def __init__(
        self,
        db_manager,
        groups: Callable[[], List[MailboxGroup]],
        state=None,
        parent=None,
    ) -> None:
        super().__init__(parent)
        self._shared_db = db_manager
        self._groups = groups
        self._state = state
        self.should_stop = False

    def stop(self) -> None:
        """Ask the pass to finish early; it stops between messages."""
        self.should_stop = True

    def run(self) -> None:  # noqa: D102 - QThread entry point
        own_db = None
        recorded = accounts = 0
        try:
            # Dedicated connection: this thread writes statuses, and a psycopg2
            # connection must not be shared with the GUI thread.
            db, own_db = WorkerBase.open_dedicated_db(self._shared_db)
            groups = self._groups()
            if not groups:
                self.log.emit("Reply check: no profile has a usable reply mailbox")
                return

            logger.info(
                f"Reply check: {sum(len(g.profiles) for g in groups)} profile(s) "
                f"in {len(groups)} mailbox group(s)"
            )
            report = ReplyCheck(db, self._state).run(
                groups,
                is_stopped=lambda: self.should_stop,
                on_error=ON_ERROR_COLLECT,
                progress=self.progress.emit,
                on_recorded=self._emit_recorded,
            )
            recorded, accounts = report.recorded, report.accounts
            if report.bounced:
                self.bounces_found.emit(report.bounced)
            for message in report.errors:
                self.error.emit(f"Reply check: {message}")
            self.log.emit(
                f"Reply check: {report.scanned} new message(s) in "
                f"{accounts} mailbox(es) — {recorded} firm(s) answered"
            )
        except Exception as exc:
            logger.error(f"Reply check failed: {exc}", exc_info=True)
            self.error.emit(f"Reply check failed: {exc}")
        finally:
            if own_db is not None:
                own_db.disconnect()
            self.check_done.emit(recorded, accounts)

    def _emit_recorded(self, record: dict) -> None:
        self.reply_found.emit(
            int(record["id"]),
            str(record.get("profile_name") or ""),
            str(record.get("recipient_email") or ""),
        )


def groups_for_profile(
    profile_manager, app_config, db_key: str,
) -> List[MailboxGroup]:
    """The mailbox *db_key*'s profile reads from — with all its co-tenants.

    Deliberately not "that profile alone": see the module docstring. The caller
    filters the RESULT when it wants to report one profile's count.

    Args:
        profile_manager: Shared ProfileManager.
        app_config: The app's ConfigManager.
        db_key: The profile's UUID.

    Returns:
        The one group containing *db_key*, or an empty list when it has no
        usable mailbox.
    """
    for group in groups_for_all_profiles(profile_manager, app_config):
        if db_key in group.db_keys:
            return [group]
    return []


def recorded_for_profile(records: List[dict], db_key: Optional[str]) -> int:
    """How many of *records* belong to one profile, for a per-profile badge."""
    if not db_key:
        return len(records)
    return sum(1 for r in records if r.get("profile_name") == db_key)

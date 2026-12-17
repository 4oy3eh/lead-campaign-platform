#!/usr/bin/env python3
"""
CampaignRegistry — single source of truth for all running campaign sessions.

Each profile may have at most one active campaign at a time (email, forms_send,
or followup). The registry stores live CampaignSession objects and emits Qt
signals when sessions are added, removed, or updated so that any subscriber
(e.g. CampaignManagerTab) can react without polling.

Usage::

    registry = CampaignRegistry(parent)
    session = CampaignSession(
        profile_id="uuid-...",
        profile_name="Muster GmbH",
        campaign_type="email",
        worker=my_email_worker,
    )
    registry.add_session(session)
    registry.update_session(session.profile_id, sent=5, current=5)
    registry.remove_session(session.profile_id)
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime
from typing import Dict, List, Optional

from PyQt6.QtCore import QObject, pyqtSignal


@dataclass
class CampaignSession:
    """Mutable state for one running campaign tied to a specific profile.

    Attributes:
        profile_id: Stable UUID of the profile (used as dict key in registry).
        profile_name: Human-readable profile display name.
        campaign_type: One of 'email', 'forms_send', 'followup'.
        worker: The running QThread subclass (typed as object to avoid
            circular imports between controllers/ and workers/).
        started_at: Timestamp when the campaign was started.
        total: Total number of companies to process.
        current: Index of the company currently being processed (1-based).
        sent: Count of successfully sent emails/forms.
        failed: Count of failed sends.
        skipped: Count of skipped companies (forms only).
        status_text: Latest status message from the worker.
        is_paused: Whether the worker is currently paused.
        next_send_at: When the next send is scheduled (for countdown display).
        rate_limit_until: Until when the worker is waiting due to a 429 error.
    """

    profile_id: str
    profile_name: str
    campaign_type: str
    worker: object  # QThread — untyped to avoid circular import
    started_at: datetime = field(default_factory=datetime.now)
    total: int = 0
    current: int = 0
    sent: int = 0
    failed: int = 0
    skipped: int = 0
    status_text: str = ""
    is_paused: bool = False
    next_send_at: Optional[datetime] = None
    rate_limit_until: Optional[datetime] = None
    company_ids: frozenset = field(default_factory=frozenset)
    scheduled_campaign_id: Optional[int] = None


class CampaignRegistry(QObject):
    """Thread-safe registry of all active campaign sessions.

    All mutating methods must be called from the main (GUI) thread because
    they emit Qt signals.  Workers update the registry via MainWindow slots
    that are connected to worker signals via Qt's queued connection mechanism.

    Signals:
        session_added(profile_id): Emitted when a new session is registered.
        session_removed(profile_id): Emitted when a session is removed.
        session_updated(profile_id): Emitted when a session field is mutated.
    """

    session_added = pyqtSignal(str)    # profile_id
    session_removed = pyqtSignal(str)  # profile_id
    session_updated = pyqtSignal(str)  # profile_id

    def __init__(self, parent: Optional[QObject] = None) -> None:
        super().__init__(parent)
        self._sessions: Dict[str, CampaignSession] = {}

    # -------------------------------------------------------------------------
    # Mutations
    # -------------------------------------------------------------------------

    def add_session(self, session: CampaignSession) -> None:
        """Register a new campaign session and notify subscribers.

        Args:
            session: A fully initialised CampaignSession. Its profile_id must
                not already be present in the registry.
        """
        self._sessions[session.profile_id] = session
        self.session_added.emit(session.profile_id)

    def remove_session(self, profile_id: str) -> None:
        """Deregister a finished or stopped campaign session.

        Args:
            profile_id: UUID of the profile whose session should be removed.
                No-op if the profile has no active session.
        """
        if profile_id in self._sessions:
            del self._sessions[profile_id]
            self.session_removed.emit(profile_id)

    def update_session(self, profile_id: str, **kwargs) -> None:
        """Patch one or more fields on an existing session and emit session_updated.

        Args:
            profile_id: UUID of the profile whose session to update.
            **kwargs: Field name → new value pairs. Silently ignored if the
                session does not exist (e.g. already removed on stop).
        """
        session = self._sessions.get(profile_id)
        if session is None:
            return
        for attr, value in kwargs.items():
            setattr(session, attr, value)
        self.session_updated.emit(profile_id)

    # -------------------------------------------------------------------------
    # Queries
    # -------------------------------------------------------------------------

    def get_session(self, profile_id: str) -> Optional[CampaignSession]:
        """Return the active session for the given profile, or None.

        Args:
            profile_id: UUID of the profile to look up.

        Returns:
            The CampaignSession, or None if no campaign is running.
        """
        return self._sessions.get(profile_id)

    def is_profile_running(self, profile_id: str) -> bool:
        """Return True if a campaign is currently active for the given profile.

        Args:
            profile_id: UUID of the profile to check.
        """
        return profile_id in self._sessions

    def has_active_sessions(self) -> bool:
        """Return True if any profile has an active campaign."""
        return bool(self._sessions)

    def get_all_sessions(self) -> List[CampaignSession]:
        """Return a snapshot list of all active sessions (insertion order)."""
        return list(self._sessions.values())

    def get_locked_company_ids(self) -> frozenset:
        """Return the union of company IDs held by all active sessions.

        Used to prevent the same company from being loaded into a second
        profile's campaign while it is still queued in another.
        """
        result: set = set()
        for s in self._sessions.values():
            result.update(s.company_ids)
        return frozenset(result)



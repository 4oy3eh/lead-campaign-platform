"""Controller for releasing test sends by recipient address.

In test mode every campaign email is redirected to the configured test address
but is recorded exactly like a real send, which permanently excludes the
affected companies from future campaigns. This controller deletes those records
so the companies become selectable again.

Only email records are touched — contact forms are really submitted to the
company website even in test mode, so deleting them would cause a duplicate
real submission.
"""

from __future__ import annotations

import logging

logger = logging.getLogger(__name__)

#: Key used by the DB layer for the legacy non-profile emails_sent table.
BASE_PROFILE_KEY = "__base__"


class TestReleaseController:
    """Preview and delete sent-email records addressed to a given recipient.

    Args:
        db: The connected ``Database``.
    """

    def __init__(self, db) -> None:
        self._db = db

    def set_db(self, db) -> None:
        """Swap the DB manager after a reconnect.

        Args:
            db: New connected manager.
        """
        self._db = db

    @staticmethod
    def normalize(email: str) -> str:
        """Trim and lower-case *email*, rejecting anything unusable.

        Args:
            email: Raw address as typed by the user.

        Returns:
            The normalised address.

        Raises:
            ValueError: The address is blank or has no '@'. Guarantees the
                caller can never trigger an unscoped delete.
        """
        cleaned = (email or "").strip().lower()
        if not cleaned or "@" not in cleaned:
            raise ValueError(f"Invalid recipient address: {email!r}")
        return cleaned

    def preview(self, email: str) -> dict[str, int]:
        """Return how many sent-email records exist for *email*, per profile.

        Args:
            email: Recipient address to look up.

        Returns:
            ``{profile_key: row_count}``; empty when nothing matches.

        Raises:
            ValueError: The address is blank or has no '@'.
        """
        cleaned = self.normalize(email)
        counts = self._db.sending.count_sends_to_recipient(cleaned)
        logger.info(
            f"Release preview for '{cleaned}': {sum(counts.values())} row(s) "
            f"in {len(counts)} table(s)"
        )
        return counts

    def release(self, email: str) -> dict[str, int]:
        """Delete every sent-email record addressed to *email*.

        Args:
            email: Recipient address to release.

        Returns:
            ``{profile_key: rows_deleted}``; empty when nothing matched.

        Raises:
            ValueError: The address is blank or has no '@'.
        """
        cleaned = self.normalize(email)
        deleted = self._db.sending.delete_sends_to_recipient(cleaned)
        logger.info(
            f"Released sends to '{cleaned}': {sum(deleted.values())} row(s) deleted"
        )
        return deleted

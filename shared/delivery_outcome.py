"""A send whose outcome nobody knows, and how it is recorded.

Not a refusal: the mail or the form may have reached the firm. It is never
handed over again, and the record keeps the firm out of automatic selection.
"""

from __future__ import annotations

from typing import Optional

from shared.i18n import tr
from shared.i18n_keys import K

#: Starts the stored error text of such a send. The contact-form queries look
#: for it in the database, so it must not change.
MAY_HAVE_ARRIVED = "[may have arrived] "


class DeliveryUnknownError(Exception):
    """The connection broke after the hand-over began.

    Deliberately not an ``smtplib`` type: those may be retried. The text of the
    exception is the error text to store.
    """

    def __init__(self, detail: object) -> None:
        """Mark the text.

        Args:
            detail: What broke.
        """
        super().__init__(f"{MAY_HAVE_ARRIVED}{detail}")


def may_have_arrived(error_message: Optional[str]) -> bool:
    """Tell whether a send with this error text may have reached the firm.

    Args:
        error_message: The text as reported or stored.

    Returns:
        True when it must not be sent again.
    """
    return (error_message or "").startswith(MAY_HAVE_ARRIVED)


def shown_error(error_message: Optional[str]) -> str:
    """Return a stored error text as the user reads it.

    Args:
        error_message: The ``error_message`` column.

    Returns:
        The text, its mark translated; empty when there is none.
    """
    text = error_message or ""
    if not may_have_arrived(text):
        return text
    return tr(K.status.may_have_arrived, detail=text.removeprefix(MAY_HAVE_ARRIVED))


class UnknownOutcomes:
    """Counts the sends in a row whose outcome nobody knows.

    One of them is a connection that broke. Several in a row mean the mail
    server or Amazon SES is not answering, and every further firm would be
    lost the same way: recorded as may-have-arrived, never mailed again. Only
    a mail that goes out ends the row.
    """

    #: Unknown outcomes in a row at which a run pauses or stops.
    LIMIT = 3

    def __init__(self) -> None:
        """Start with none."""
        self.in_a_row = 0

    def note(self, delivered: bool, error_message: Optional[str]) -> bool:
        """Count one send.

        Args:
            delivered: Whether the mail went out.
            error_message: The error text when it did not.

        Returns:
            True when the run must not go on to the next firm by itself.
        """
        if delivered:
            self.in_a_row = 0
        elif may_have_arrived(error_message):
            self.in_a_row += 1
        return self.in_a_row >= self.LIMIT


class NotTakenInARow:
    """Counts the firms in a row whose mail the server would not take for now.

    One of them is that firm's problem. Several in a row mean the server is
    throttling (an Amazon SES sending rate, a provider's 4xx at RCPT TO for
    everyone): the run would go through the whole list, three attempts each,
    and leave every firm unsent. Only a mail that goes out ends the row.
    """

    #: Firms in a row at which a run pauses or stops.
    LIMIT = 3

    def __init__(self) -> None:
        """Start with none."""
        self.in_a_row = 0

    def note(self, delivered: bool, not_taken: bool) -> bool:
        """Count one firm.

        Args:
            delivered: Whether its mail went out.
            not_taken: Whether the server would not take it in three attempts.

        Returns:
            True when this firm makes the row long enough to pause or stop.
        """
        if delivered:
            self.in_a_row = 0
        elif not_taken:
            self.in_a_row += 1
        return not_taken and self.in_a_row >= self.LIMIT

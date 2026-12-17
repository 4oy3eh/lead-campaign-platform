"""Why a letter text could not be written, when it was not the LLM client's failure.

The LLM client classifies every AI failure itself (:mod:`shared.llm.errors`).
What is left for the letter text are the website it is written from and the
answer it reads: each gets a 1000-series code and a parseable database
message ``STATUS (code): detail``.

Also here: whether a failed letter text was the AI's failure and why
(:func:`ai_failure_reason`), the reason shown for any failed letter text
(:func:`ki_text_reason`), whether it was about the firm's content
(:func:`is_content_failure`), :class:`AIFailuresInARow`, the count after
which a campaign pauses, and the three-days rule: a firm without a letter
text is filed failed only on its third distinct day (:data:`KI_TEXT_DAYS`,
counted in German calendar days by :func:`berlin_today`).
"""

from __future__ import annotations

import re
from dataclasses import dataclass, replace
from datetime import date, datetime
from zoneinfo import ZoneInfo

from shared.i18n_keys import K
from shared.llm.errors import ErrorKind, LLMError

#: Longest exception text kept in a message; it goes into the database.
DETAIL_LIMIT = 300


@dataclass(frozen=True)
class TextFailure:
    """One classified failure of a letter text outside the LLM client.

    Attributes:
        code: The 1000-series code, or 0 when unclassified.
        status: Stable status name (``WEBSITE_FETCH_FAILED``, ...).
        user_message: Short English line for the log.
        detail: The concrete cause (HTTP status and URL, exception text).
    """

    code: int
    status: str
    user_message: str
    detail: str = ""

    def db_message(self) -> str:
        """``STATUS (code): detail`` for the database; the prefix is stable."""
        base = f"{self.status} ({self.code})"
        return f"{base}: {self.detail}" if self.detail else base


class TextRefusedError(Exception):
    """Every answer held something a letter text must not contain.

    Args:
        company_name: The firm, for the log.
        kind: What the last answer held (``workers.paragraph_check.Refusal``).
            The refused text itself is never part of the message.
    """

    def __init__(self, company_name: str, kind: str) -> None:
        """Record the message and the kind."""
        super().__init__(f"AI_TEXT_REFUSED: {company_name}: {kind}")
        self.kind = kind


class WebsiteFetchError(Exception):
    """Website fetch failure carrying a 1000-series classification code.

    Args:
        message: Human-readable detail (should include HTTP status and URL,
            e.g. ``"HTTP 403 (WAF/bot protection) https://example.de"``).
        http_code: Classification code of :data:`CATALOG`
            (1001/1002/1005/1006). Never a raw HTTP status: a website's 403
            is not a rejected AI key.
        url: The URL that failed.
    """

    def __init__(self, message: str, http_code: int = 0, url: str = "") -> None:
        """Record the message, the code and the URL."""
        super().__init__(message)
        self.http_code = http_code
        self.url = url


#: The website and answer failures of a letter text.
CATALOG: dict[int, TextFailure] = {
    1001: TextFailure(1001, "WEBSITE_FETCH_FAILED",
                      "Website blocked request - skipping company"),
    1002: TextFailure(1002, "WEBSITE_NO_CONTENT",
                      "No extractable content on website - skipping company"),
    1003: TextFailure(1003, "AI_EMPTY_RESPONSE",
                      "AI returned empty response - skipping company"),
    1004: TextFailure(1004, "AI_JSON_PARSE_ERROR",
                      "AI response format invalid - skipping company"),
    1005: TextFailure(1005, "WEBSITE_TIMEOUT", "Website timed out - skipping company"),
    1006: TextFailure(1006, "WEBSITE_CONNECTION_ERROR",
                      "Website unreachable - skipping company"),
    # The answer still held a placeholder of the privacy filter after the
    # last attempt (shared.llm.pii): it must never reach a letter.
    1007: TextFailure(1007, "AI_PLACEHOLDER_LEFT",
                      "AI text contained placeholders - skipping company"),
    # The answer held a foreign link, contact data, markup or far too many
    # words (workers.paragraph_check): the mail goes out without a text.
    1008: TextFailure(1008, "AI_TEXT_REFUSED",
                      "AI text failed the content check - sending without it"),
}
_STATUS_TO_CODE = {failure.status: code for code, failure in CATALOG.items()}
_STATUS_RE = re.compile(r"\b(" + "|".join(_STATUS_TO_CODE) + r")\b")


def failure_code(exc: BaseException) -> int:
    """The 1000-series code of a letter-text failure, 0 when unclassified.

    A :class:`WebsiteFetchError` carries its code (a raw HTTP status in it
    counts as 1001), a :class:`TextRefusedError` is 1008; the answer checks raise with the status name at the
    start of their message (``AI_EMPTY_RESPONSE: ...``).

    Args:
        exc: What the letter text raised.
    """
    if isinstance(exc, WebsiteFetchError):
        return exc.http_code if exc.http_code >= 1000 else 1001
    if isinstance(exc, TextRefusedError):
        return 1008
    match = _STATUS_RE.search(str(exc))
    if match:
        return _STATUS_TO_CODE[match.group(1)]
    return 1001 if "No website content" in str(exc) else 0


def failure_info(exc: BaseException) -> TextFailure:
    """The classified failure, its detail filled from *exc*.

    Args:
        exc: What the letter text raised (not an ``LLMError``).

    Returns:
        A copy of the catalog entry with the detail, or an ``UNCLASSIFIED``
        failure keeping the exception type and text.
    """
    detail = str(exc).strip()[:DETAIL_LIMIT]
    known = CATALOG.get(failure_code(exc))
    if known is not None:
        return replace(known, detail=detail)
    return TextFailure(0, "UNCLASSIFIED",
                       f"❌ Unclassified error ({type(exc).__name__}) - skipping company",
                       f"{type(exc).__name__}: {detail}" if detail else type(exc).__name__)


#: The reason shown for a failed letter text, per LLM error kind;
#: any other kind is the AI service's disruption.
_REASON_OF_KIND = {
    ErrorKind.TIMEOUT: K.campaign.ki_reason_timeout,
    ErrorKind.REFUSED: K.campaign.ki_reason_refused,
    ErrorKind.EMPTY: K.campaign.ki_reason_unusable,
    ErrorKind.TRUNCATED: K.campaign.ki_reason_unusable,
}

#: Website codes, the unreadable JSON and a refused text: not the AI service's failure.
_NOT_THE_AI = (1001, 1002, 1004, 1005, 1006, 1008)


def ai_failure_reason(exc: Exception) -> str | None:
    """Say whether a failed letter text was the AI's failure, and why.

    Args:
        exc: What ``generate_personalization`` raised.

    Returns:
        The translation key of the reason (``campaign.ki_reason_*``), or None
        when the website failed, the answer was not readable JSON or the
        app refused its text.
    """
    if isinstance(exc, LLMError):
        return _REASON_OF_KIND.get(exc.kind, K.campaign.ki_reason_service)
    code = failure_code(exc)
    if code in _NOT_THE_AI:
        return None
    if code == 1003:
        return K.campaign.ki_reason_unusable
    if code == 1007:
        return K.campaign.ki_reason_placeholders
    return K.campaign.ki_reason_service


#: The reason of a failed letter text that was not the AI's failure, per code.
_REASON_OF_CODE = {
    1001: K.campaign.ki_reason_website_unreachable,
    1005: K.campaign.ki_reason_website_unreachable,
    1006: K.campaign.ki_reason_website_unreachable,
    1002: K.campaign.ki_reason_website_no_text,
    1004: K.campaign.ki_reason_unusable,
    1008: K.campaign.ki_reason_unusable,
}


def ki_text_reason(exc: Exception) -> str:
    """Say why a letter text failed, the website's failures included.

    Args:
        exc: What ``generate_personalization`` raised.

    Returns:
        The translation key of the reason (``campaign.ki_reason_*``).
    """
    reason = ai_failure_reason(exc)
    if reason is not None:
        return reason
    return _REASON_OF_CODE.get(failure_code(exc), K.campaign.ki_reason_service)


#: On this many distinct days without a letter text a firm is filed failed;
#: before, it stays sendable for another day.
KI_TEXT_DAYS = 3

#: The days of the three-days rule are German calendar days.
_BERLIN = ZoneInfo("Europe/Berlin")


def berlin_today() -> date:
    """Today's date in Germany, the day a failed letter text is counted on."""
    return datetime.now(_BERLIN).date()


#: The AI's failures with this one firm's content: its request or the answer.
#: Asked again after Resume, such a firm fails the same way, so it is filed.
_CONTENT_KINDS = frozenset({ErrorKind.REFUSED, ErrorKind.TRUNCATED, ErrorKind.EMPTY,
                            ErrorKind.BAD_REQUEST})


def is_content_failure(exc: Exception) -> bool:
    """Say whether a failed letter text was about this firm's content, not an outage.

    Args:
        exc: What ``generate_personalization`` raised.

    Returns:
        True for a refusal, a cut-off, empty or unusable answer, an answer
        that kept a placeholder and a rejected request (``AI_EMPTY_RESPONSE``
        and ``AI_PLACEHOLDER_LEFT`` too); False for a timeout, a server error
        and anything else.
    """
    if isinstance(exc, LLMError):
        return exc.kind in _CONTENT_KINDS
    return failure_code(exc) in (1003, 1007)


class AIFailuresInARow:
    """Counts the firms in a row whose letter text the AI could not write.

    One of them is that firm's problem. Several in a row mean the AI service
    is disrupted: the run would file the whole list failed. A website failure
    neither counts nor ends the row; an answer of the AI ends it, a written
    text or one the content check refused.

    The firm that made the row long enough is held: the campaign pauses and
    asks for it again after Resume; no failed day is counted for it then. If
    the AI fails it again on its content, it goes through the three-days rule
    like any failed firm and the row stands one short of the limit, so the
    next failure pauses again; after an outage the campaign pauses again.
    """

    #: Firms in a row at which the campaign pauses.
    LIMIT = 3

    def __init__(self) -> None:
        """Start with none."""
        self.in_a_row = 0
        self.held = False

    def note(self, written: bool, ai_failed: bool, content: bool = False) -> bool:
        """Count one firm.

        Args:
            written: Whether the AI answered: its letter text was written,
                or refused by the content check.
            ai_failed: Whether the AI failed it (not its website).
            content: Whether the AI failed on the firm's content
                (``is_content_failure``), not on an outage.

        Returns:
            True when the campaign pauses and holds this firm.
        """
        if written:
            self.in_a_row = 0
        elif ai_failed and self.held and content:
            self.in_a_row = self.LIMIT - 1
            self.held = False
            return False
        elif ai_failed:
            self.in_a_row += 1
        self.held = ai_failed and self.in_a_row >= self.LIMIT
        return self.held

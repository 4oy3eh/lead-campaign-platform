"""What an LLM failure means, one kind per failure.

Every provider adapter turns its SDK's errors into an :class:`LLMError` with
one :class:`ErrorKind`; the retry engine and the failover list act on the
kind alone. A kind is read from typed errors, status codes and detail fields,
never from the message text.
"""

from __future__ import annotations

from enum import Enum
from typing import TypeGuard

#: Longest provider text kept in a message; it goes into the database.
DETAIL_LIMIT = 300


class ErrorKind(Enum):
    """The kinds of LLM failure the client tells apart, each with its own handling."""

    #: Per-minute limit; the server usually says how long to wait.
    RATE_MINUTE = "rate_minute"
    #: A 429 that names no quota; treated like a minute limit of 60 s.
    RATE_UNKNOWN = "rate_unknown"
    #: Daily quota used up; the entry is skipped until the provider's reset.
    QUOTA_DAY = "quota_day"
    #: Spend limit or credit used up; skipped until the next local midnight.
    SPEND_CAP = "spend_cap"
    #: The daily quota of Google search (grounding) is used up. Only calls
    #: with the search fail; the entry stays in the list for every other task,
    #: whose own quota is left. The run that searches stops.
    SEARCH_QUOTA = "search_quota"
    #: 5xx: retried on the same entry, then the next entry takes over.
    SERVER = "server"
    #: The request never reached the provider (connect error).
    NOT_SENT = "not_sent"
    #: No answer in time. The request may have been billed: never repeated
    #: on the same entry.
    TIMEOUT = "timeout"
    #: Key rejected (401, 403); skipped until restart.
    AUTH = "auth"
    #: Model missing (404); skipped until restart.
    MODEL = "model"
    #: The request itself is wrong (400); the item fails.
    BAD_REQUEST = "bad_request"
    #: The model refused the content.
    REFUSED = "refused"
    #: The answer was cut off at the output limit.
    TRUNCATED = "truncated"
    #: No usable text, or JSON that does not parse.
    EMPTY = "empty"
    #: Ten minutes without an answer on any entry, only limits or outages.
    STALLED = "stalled"
    #: The user pressed Stop during a wait.
    STOPPED = "stopped"
    #: The privacy filter is on but cannot load its model (shared.llm.pii):
    #: nothing is sent.
    PRIVACY_GATE = "privacy_gate"


#: Kinds after which the entry cools for a while and the next one is used.
RATE_KINDS = frozenset({ErrorKind.RATE_MINUTE, ErrorKind.RATE_UNKNOWN})
#: Kinds after which the entry is skipped until a reset or a restart.
OUT_KINDS = frozenset({ErrorKind.QUOTA_DAY, ErrorKind.SPEND_CAP,
                       ErrorKind.AUTH, ErrorKind.MODEL})
#: Kinds retried on the same entry with a backoff before the next one.
RETRY_SAME_KINDS = frozenset({ErrorKind.SERVER, ErrorKind.NOT_SENT})


class LLMError(Exception):
    """One classified failure of an LLM call.

    Attributes:
        kind: What happened.
        detail: The provider's own words, capped at :data:`DETAIL_LIMIT`.
        code: HTTP status when there was one.
        retry_after: Seconds the provider asked to wait, if it said.
        provider: ``"gemini"``, ``"openai"`` or ``"claude"``.
        entry: The list entry the call ran on, set by the retry engine.
        reset_at: Epoch seconds when a skipped entry is usable again.
        cause: For ``STALLED``, the kind of the last failure before it.
    """

    def __init__(
        self,
        kind: ErrorKind,
        detail: str = "",
        *,
        code: int | None = None,
        retry_after: float | None = None,
        provider: str = "gemini",
    ) -> None:
        """Build the error.

        Args:
            kind: What happened.
            detail: The provider's text; longer text is cut.
            code: HTTP status, if any.
            retry_after: Seconds the provider asked to wait, if any.
            provider: The provider that raised it.
        """
        self.kind = kind
        self.detail = detail[:DETAIL_LIMIT]
        self.code = code
        self.retry_after = retry_after
        self.provider = provider
        self.entry: object | None = None
        self.reset_at: float | None = None
        self.cause: ErrorKind | None = None
        super().__init__(self.db_message)

    @property
    def db_message(self) -> str:
        """``KIND (code): detail`` for the database; the prefix is stable."""
        head = self.kind.name if self.code is None else f"{self.kind.name} ({self.code})"
        return f"{head}: {self.detail}" if self.detail else head


class AllEntriesOut(LLMError):
    """Every entry of the list is skipped: daily quota, spend limit, key or model.

    Its ``kind`` is the one of the entry that comes back first; when the
    causes are mixed (one key rejected, another at its daily quota) a text
    follows ``earliest_reset``: any reset time means "limit, again from
    {time}", none means "key rejected or model not available".

    Attributes:
        earliest_reset: Epoch seconds when the first entry is usable again;
            None when no provider named a time (rejected keys, missing models).
        kinds: Why each entry is out (the mix).
    """

    def __init__(self, last: LLMError, earliest_reset: float | None,
                 kinds: frozenset[ErrorKind] = frozenset()) -> None:
        """Build it from the failure that names the entry coming back first.

        Args:
            last: That failure (the last one when no entry has a reset).
            earliest_reset: When the first entry comes back, if known.
            kinds: Why each entry is out.
        """
        super().__init__(last.kind, last.detail, code=last.code, provider=last.provider)
        self.entry = last.entry
        self.earliest_reset = earliest_reset
        self.kinds = kinds or frozenset({last.kind})


def no_answer_now(exc: BaseException) -> TypeGuard[LLMError]:
    """True when no AI entry can answer now, the run was stopped or the privacy filter is out.

    Such a failure says nothing about the firm or its site: a caller must not
    record it as the firm's result.

    Args:
        exc: What an LLM call raised.
    """
    return isinstance(exc, AllEntriesOut) or (
        isinstance(exc, LLMError)
        and exc.kind in (ErrorKind.STALLED, ErrorKind.STOPPED, ErrorKind.PRIVACY_GATE))

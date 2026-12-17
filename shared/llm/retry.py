"""The retry engine: one LLM call over the ordered entry list.

:func:`run` tries the first usable entry. What happens after a failure depends
only on its :class:`~shared.llm.errors.ErrorKind`:

* minute limit: the entry cools for the server's wait, the next entry is used
  at once; when every entry is cooling, the engine waits for the first free one;
* daily quota, spend limit, rejected key, missing model: the entry is skipped;
  when none is left, :class:`~shared.llm.errors.AllEntriesOut` is raised;
* server error: the same entry again after 10 s and 20 s, then it is down for
  60 s and the next entry takes over (connect errors: 2, 4 and 8 s);
* timeout: the request may have been billed, so it is never repeated on the
  same entry; another free entry gets it once;
* refusal: the item is asked once more, of a free entry of another provider
  (never the same provider again); a second refusal fails it;
* everything else fails the item at once.

Ten minutes of nothing but limits and outages end the call with ``STALLED``.
tenacity drives the loop; its sleep hook is :meth:`Gate.wait`, which raises
on Stop. (tenacity's own ``sleep_using_event`` returns on Stop and the next
attempt would run anyway.)
"""

from __future__ import annotations

import logging
import time
from collections.abc import Callable, Collection
from dataclasses import dataclass
from typing import Generic, Protocol, TypeVar

import tenacity

from shared.llm.errors import (
    OUT_KINDS,
    RATE_KINDS,
    RETRY_SAME_KINDS,
    AllEntriesOut,
    ErrorKind,
    LLMError,
)
from shared.llm.gate import Gate

logger = logging.getLogger(__name__)

#: Seconds of only limits and outages after which a call gives up.
STALL_SECONDS = 600.0
#: Waits before the same entry is tried again, per kind.
SAME_ENTRY_WAITS = {ErrorKind.SERVER: (10.0, 20.0), ErrorKind.NOT_SENT: (2.0, 4.0, 8.0)}
#: Seconds an entry is left alone after its same-entry retries failed.
DOWN_SECONDS = 60.0

ResultT = TypeVar("ResultT")


class Entry(Protocol):
    """What the engine reads of a list entry (read-only, so frozen entries fit)."""

    @property
    def id(self) -> str:
        """Stable id of the entry."""

    @property
    def number(self) -> int:
        """Position in the list, 1-based."""

    @property
    def label(self) -> str:
        """Name shown in status lines."""

    @property
    def provider(self) -> str:
        """The provider the entry calls."""


#: The entry type of one list; the engine hands *call* the entries of *entries*.
EntryT = TypeVar("EntryT", bound=Entry)


class EntryList(Protocol[EntryT]):
    """The failover list as the engine uses it (see ``failover.FailoverList``)."""

    last_used: EntryT | None

    @property
    def entries(self) -> list[EntryT]:
        """The entries in list order."""

    def pick(self, providers: Collection[str] | None = None,
             exclude: Collection[str] = ()) -> EntryT | None:
        """First usable entry, None while all are cooling; AllEntriesOut when none is left."""

    def first(self, providers: Collection[str] | None = None) -> EntryT | None:
        """Entry 1 of the list (of these providers)."""

    def mark(self, entry: EntryT, error: LLMError) -> ErrorKind:
        """Record a failure; returns the kind it was counted as."""

    def mark_down(self, entry: EntryT, seconds: float) -> None:
        """Leave the entry alone for *seconds*."""

    def mark_success(self, entry: EntryT) -> None:
        """Record an answer."""

    def seconds_until_free(self, providers: Collection[str] | None = None,
                           exclude: Collection[str] = ()) -> float | None:
        """0 when an entry is usable now; None when none can be used before a reset."""


@dataclass(frozen=True)
class LLMEvent:
    """Something the user should see in the status line.

    Attributes:
        kind: ``"failover"`` (the next entry takes over), ``"back"`` (entry 1
            is used again) or ``"wait"``.
        entry: The entry that failed, or entry 1 for ``"back"``.
        next_entry: The entry that takes over (``"failover"`` only).
        seconds: Length of the wait (``"wait"`` only).
        reason: ``"limit"``, ``"outage"`` or ``"refused"`` (the model refused,
            another provider is asked) for a failover, ``"rate"`` or
            ``"server"`` for a wait.
    """

    kind: str
    entry: Entry | None = None
    next_entry: Entry | None = None
    seconds: float = 0.0
    reason: str = ""


class _Again(Exception):
    """An attempt failed in a way the engine retries after *wait* seconds."""

    def __init__(self, wait: float) -> None:
        super().__init__(f"again in {wait:.1f}s")
        self.wait = wait


class _Run(Generic[EntryT, ResultT]):
    """The state of one call: retries per entry, the failover once, the stall clock."""

    def __init__(self, call: Callable[[EntryT], ResultT],
                 classify: Callable[[BaseException], LLMError | None],
                 entries: EntryList[EntryT], on_event: Callable[[LLMEvent], None] | None,
                 providers: Collection[str] | None, clock: Callable[[], float]) -> None:
        self.call, self.classify, self.entries = call, classify, entries
        self.on_event, self.providers, self.clock = on_event, providers, clock
        self.same_tries: dict[str, int] = {}
        self.avoid: frozenset[str] = frozenset()
        self.timeout_used = False
        self.refusal_used = False
        # After a refusal: the entries of the refusing provider, out for the
        # rest of this call, and the refusal itself.
        self.refused_by: frozenset[str] = frozenset()
        self.refusal: LLMError | None = None
        self.troubled_since: float | None = None
        self.failed: tuple[EntryT, str] | None = None
        self.last_error: LLMError | None = None

    def attempt(self) -> ResultT:
        """One attempt on the first usable entry."""
        entry = self._next_entry()
        try:
            result = self.call(entry)
        except Exception as exc:
            error = exc if isinstance(exc, LLMError) else self.classify(exc)
            if error is None:
                raise
            error.entry = entry
            outcome = self._after(entry, error)
            if outcome is exc:
                raise
            raise outcome from exc
        self.entries.mark_success(entry)
        return result

    def _next_entry(self) -> EntryT:
        """Pick the entry for this attempt; raise :class:`_Again` while all are cooling."""
        previous = self.entries.last_used
        try:
            entry = self.entries.pick(self.providers, self.avoid | self.refused_by)
        except AllEntriesOut:
            if self.refusal is not None:
                raise self.refusal from None  # the other provider cannot answer either
            raise
        self.avoid = frozenset()
        if entry is None:
            self._check_stall()
            wait = self.entries.seconds_until_free(self.providers, self.refused_by) or 0.0
            reason = ("server" if self.last_error is not None
                      and self.last_error.kind in RETRY_SAME_KINDS else "rate")
            self._emit(LLMEvent("wait", seconds=wait, reason=reason))
            raise _Again(wait)
        if self.failed is not None and self.failed[0].id != entry.id:
            self._emit(LLMEvent("failover", self.failed[0], entry, reason=self.failed[1]))
        elif (previous is not None and previous.id != entry.id
              and entry is self.entries.first(self.providers)):
            self._emit(LLMEvent("back", entry))
        self.failed = None
        return entry

    def _after(self, entry: EntryT, error: LLMError) -> Exception:
        """What a failure leads to: :class:`_Again` with its wait, or the error itself."""
        kind = self.entries.mark(entry, error)
        self.last_error = error
        logger.warning(f"LLM entry {entry.number} ({entry.label}): {error.db_message}")
        outage = kind in RETRY_SAME_KINDS or kind is ErrorKind.TIMEOUT
        self.failed = (entry, "outage" if outage else "limit")
        if kind in RATE_KINDS or kind in RETRY_SAME_KINDS:
            self._trouble()
        if kind in RATE_KINDS or kind in OUT_KINDS:
            return _Again(0.0)
        if kind in RETRY_SAME_KINDS:
            return self._again_on_the_same(entry, kind)
        if (kind is ErrorKind.TIMEOUT and not self.timeout_used
                and self.entries.seconds_until_free(
                    self.providers, {entry.id} | self.refused_by) == 0.0):
            self.timeout_used, self.avoid = True, frozenset({entry.id})
            return _Again(0.0)
        if kind is ErrorKind.REFUSED and not self.refusal_used:
            return self._ask_another_provider(entry, error)
        self.failed = None
        return error

    def _ask_another_provider(self, entry: EntryT, error: LLMError) -> Exception:
        """After a refusal: a free entry of another provider gets the item once.

        The refusing provider's entries stay out for the rest of the call, so
        a limit or an outage on the other provider never leads back to it.
        """
        same = frozenset(other.id for other in self.entries.entries
                         if other.provider == entry.provider)
        self.refusal_used = True
        if self.entries.seconds_until_free(self.providers, same) != 0.0:
            self.failed = None
            return error
        self.refused_by, self.refusal = same, error
        self.failed = (entry, "refused")
        return _Again(0.0)

    def _again_on_the_same(self, entry: EntryT, kind: ErrorKind) -> _Again:
        """Back off on the same entry; after the last wait it is down for a while."""
        waits = SAME_ENTRY_WAITS[kind]
        tries = self.same_tries.get(entry.id, 0)
        if tries < len(waits):
            self.same_tries[entry.id] = tries + 1
            self._emit(LLMEvent("wait", entry, seconds=waits[tries], reason="server"))
            return _Again(waits[tries])
        self.same_tries[entry.id] = 0
        self.entries.mark_down(entry, DOWN_SECONDS)
        return _Again(0.0)

    def _trouble(self) -> None:
        """Start the stall clock at the first limit or outage; raise when it ran out."""
        if self.troubled_since is None:
            self.troubled_since = self.clock()
        self._check_stall()

    def _check_stall(self) -> None:
        """Raise ``STALLED`` after :data:`STALL_SECONDS` of limits and outages."""
        if (self.troubled_since is not None
                and self.clock() - self.troubled_since >= STALL_SECONDS):
            last = self.last_error
            error = LLMError(ErrorKind.STALLED, last.db_message if last else "",
                             provider=last.provider if last else "gemini")
            error.entry = last.entry if last else None
            error.cause = last.kind if last else None
            raise error

    def _emit(self, event: LLMEvent) -> None:
        if self.on_event is not None:
            self.on_event(event)


def _wait_of(retry_state: tenacity.RetryCallState) -> float:
    """tenacity wait: the seconds the failed attempt asked for."""
    exc = retry_state.outcome.exception() if retry_state.outcome else None
    return exc.wait if isinstance(exc, _Again) else 0.0


def run(
    call: Callable[[EntryT], ResultT],
    classify: Callable[[BaseException], LLMError | None],
    entries: EntryList[EntryT],
    gate: Gate,
    on_event: Callable[[LLMEvent], None] | None = None,
    *,
    providers: Collection[str] | None = None,
    clock: Callable[[], float] = time.time,
) -> ResultT:
    """Run *call* on the first usable entry, retrying as the error kinds say.

    Args:
        call: Sends the request on the given entry and returns the answer.
            It may raise an :class:`LLMError` or the SDK's own errors.
        classify: Turns an SDK error into an :class:`LLMError`; None means it
            is not an LLM failure and propagates unchanged.
        entries: The failover list.
        gate: Stop and Pause of the run.
        on_event: Gets failovers, waits and the return to entry 1.
        providers: Only entries of these providers; None means all.
        clock: Epoch seconds, for the stall clock; injectable for tests.

    Returns:
        What *call* returned.

    Raises:
        LLMError: The item failed (bad request, timeout, empty, ...), Stop was
            pressed (``STOPPED``) or nothing answered for ten minutes (``STALLED``).
        AllEntriesOut: No entry is left before a reset.
    """
    state = _Run(call, classify, entries, on_event, providers, clock)
    retrying = tenacity.Retrying(
        retry=tenacity.retry_if_exception_type(_Again),
        wait=_wait_of,
        stop=tenacity.stop_never,
        sleep=gate.wait,
        before=lambda _state: gate.hold(),
        reraise=True,
    )
    return retrying(state.attempt)

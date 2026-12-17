"""The ordered failover list of LLM entries (provider + API key + model).

Entry 1 is always used first. The next entry is used only while entry 1 is
cooling after a limit, down after an outage, or out (daily quota, spend
limit, rejected key, missing model); as soon as entry 1 is usable again it is
used again. One list per process, so a campaign and an enrichment run share
the cooldowns; it is thread-safe, because enrichment runs eight threads.

The entries come from the settings (``llm.entries``, in the user's order,
any provider), then the old per-profile Gemini keys of ``profile.json``
(``gemini_api_key``) not in the list yet.
"""

from __future__ import annotations

import hashlib
import logging
import math
import random
import threading
import time
from collections import deque
from collections.abc import Callable, Collection, Iterable, Sequence
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

from shared.app_config import LlmConfig
from shared.llm.catalog import default_model
from shared.llm.errors import RATE_KINDS, AllEntriesOut, ErrorKind, LLMError

logger = logging.getLogger(__name__)

#: Google resets the daily Gemini quota at midnight Pacific time.
GEMINI_DAY_ZONE = ZoneInfo("America/Los_Angeles")
#: Bounds of the server's wait after a minute limit, and the wait when it names none.
MIN_COOL, MAX_COOL, DEFAULT_COOL = 1.0, 120.0, 60.0
#: Bad requests in a row on one entry after which its model counts as unusable.
BAD_REQUESTS_AS_MODEL = 3


@dataclass(frozen=True)
class ListEntry:
    """One entry of the list.

    Attributes:
        id: Stable id: a hash of provider, key and model, never the key itself.
        number: Position in the list, 1-based, as the user sees it.
        provider: ``"gemini"``, ``"openai"`` or ``"claude"``.
        api_key: The key; never shown or logged.
        model: Model id the entry runs.
        label: Name shown in status lines.
    """

    id: str
    number: int
    provider: str
    api_key: str = field(repr=False)
    model: str
    label: str


@dataclass(frozen=True)
class EntryStatus:
    """What one entry is doing now.

    Attributes:
        entry: The entry.
        state: ``"ready"``, ``"cooling"`` (minute limit), ``"down"`` (outage),
            or the value of the :class:`ErrorKind` that took it out
            (``"quota_day"``, ``"spend_cap"``, ``"auth"``, ``"model"``).
        until: Epoch seconds when it is usable again; None when ready or
            skipped until restart.
    """

    entry: ListEntry
    state: str
    until: float | None


def key_fingerprint(api_key: str) -> str:
    """A short, stable name of *api_key* that does not reveal it (sha256, 12 hex)."""
    return hashlib.sha256(api_key.encode()).hexdigest()[:12]


def make_entry(number: int, provider: str, api_key: str, model: str, label: str) -> ListEntry:
    """Build an entry; an empty label becomes the start of the key.

    Args:
        number: Position in the list, 1-based.
        provider: The provider.
        api_key: The key.
        model: The model id.
        label: The user's name for it, may be empty.

    Returns:
        The entry with its stable id.
    """
    digest = hashlib.sha256(f"{provider}\0{api_key}\0{model}".encode()).hexdigest()
    return ListEntry(id=digest[:12], number=number, provider=provider, api_key=api_key,
                     model=model, label=label.strip() or f"{api_key[:8]}…")


#: The providers an entry may name.
PROVIDERS = ("gemini", "openai", "claude")


def list_entries(llm: LlmConfig,
                 profile_keys: Iterable[tuple[str, str]] = ()) -> list[ListEntry]:
    """The entries of the settings, in the order the AI uses them.

    Args:
        llm: The AI settings (``llm.entries`` in the user's order).
        profile_keys: ``(profile name, key)`` of the old per-profile Gemini
            keys; each key not yet in a Gemini entry is appended with the
            profile's name, on the model of the first Gemini entry.

    Returns:
        The usable entries: an entry without a key or of an unknown provider
        is left out, and so is a repeat of provider, key and model.
    """
    seen: set[tuple[str, str, str]] = set()
    entries: list[ListEntry] = []
    for item in llm.entries:
        key, model = item.api_key.strip(), item.model.strip()
        if not key or item.provider not in PROVIDERS:
            continue
        model = model or default_model(item.provider)
        if (item.provider, key, model) in seen:
            continue
        seen.add((item.provider, key, model))
        entries.append(make_entry(len(entries) + 1, item.provider, key, model, item.label))
    gemini = [entry for entry in entries if entry.provider == "gemini"]
    model = gemini[0].model if gemini else default_model("gemini")
    keys = {entry.api_key for entry in gemini}
    for name, key in profile_keys:
        key = (key or "").strip()
        if key and key not in keys:
            keys.add(key)
            entries.append(make_entry(len(entries) + 1, "gemini", key, model, name))
    return entries


def next_gemini_reset(now: float) -> float:
    """Epoch seconds of the next midnight in America/Los_Angeles.

    That is 09:00 German time, 08:00 in the weeks where only one side has
    switched to summer time.

    Args:
        now: Epoch seconds.
    """
    local = datetime.fromtimestamp(now, GEMINI_DAY_ZONE)
    midnight = datetime.combine(local.date() + timedelta(days=1), datetime.min.time(),
                                tzinfo=GEMINI_DAY_ZONE)
    return midnight.timestamp()


def next_local_midnight(now: float) -> float:
    """Epoch seconds of the next midnight of this computer's time zone."""
    local = datetime.fromtimestamp(now)
    return datetime.combine(local.date() + timedelta(days=1), datetime.min.time()).timestamp()


def _jitter(seconds: float) -> float:
    """Up to 10 % more, so threads cooled by the same answer do not return together."""
    return random.uniform(0.0, seconds * 0.1)


@dataclass
class _State:
    """What the list knows about one entry; kept across rebuilds by entry id."""

    cool_until: float = 0.0
    #: The cooldown is an outage (``mark_down``), not a limit.
    down: bool = False
    out_until: float = 0.0
    out_error: LLMError | None = None
    out_kind: ErrorKind | None = None
    bad_requests: int = 0
    requests: deque = field(default_factory=deque)

    def rpm_wait(self, limit: int, now: float) -> float:
        """Seconds until the minute window has room (0 when it has)."""
        while self.requests and now - self.requests[0] >= 60.0:
            self.requests.popleft()
        if limit <= 0 or len(self.requests) < limit:
            return 0.0
        return 60.0 - (now - self.requests[0])


class FailoverList:
    """The ordered entries and their cooldowns.

    Args:
        entries: The entries in the user's order.
        requests_per_minute: Cap per entry (``gemini.requests_per_minute``); 0 = none.
        clock: Epoch seconds; injectable for tests.
        jitter: Extra seconds on a cooldown; injectable for tests.
    """

    def __init__(self, entries: Sequence[ListEntry], *, requests_per_minute: int = 0,
                 clock: Callable[[], float] = time.time,
                 jitter: Callable[[float], float] = _jitter) -> None:
        """Build the list."""
        self._lock = threading.RLock()
        self._clock, self._jitter = clock, jitter
        self._entries: list[ListEntry] = []
        self._states: dict[str, _State] = {}
        self._rpm = 0
        self.last_used: ListEntry | None = None
        self.update(entries, requests_per_minute)

    @property
    def entries(self) -> list[ListEntry]:
        """The entries in list order."""
        with self._lock:
            return list(self._entries)

    def update(self, entries: Sequence[ListEntry], requests_per_minute: int = 0) -> None:
        """Take the entries of new settings; an entry's state stays by its id.

        Args:
            entries: The new entries in order.
            requests_per_minute: The new cap per entry.
        """
        with self._lock:
            known = {entry.id for entry in self._entries}
            for entry in entries:
                if entry.id not in known:
                    logger.info(f"LLM list: entry {entry.number} ({entry.label}, "
                                f"{entry.provider}, {entry.model})")
            self._entries = list(entries)
            self._states = {entry.id: self._states.get(entry.id) or _State()
                            for entry in entries}
            self._rpm = requests_per_minute

    def first(self, providers: Collection[str] | None = None) -> ListEntry | None:
        """Entry 1 of the list, or of the entries of *providers*."""
        with self._lock:
            return next(iter(self._candidates(providers, ())), None)

    def pick(self, providers: Collection[str] | None = None,
             exclude: Collection[str] = ()) -> ListEntry | None:
        """The first usable entry, with a request slot reserved on it.

        Args:
            providers: Only entries of these providers; None means all.
            exclude: Entry ids not to use for this attempt.

        Returns:
            The entry, or None while every live entry is cooling or capped.

        Raises:
            AllEntriesOut: No entry can be used before a reset or a restart.
        """
        with self._lock:
            now = self._clock()
            live = self._live(providers, exclude, now)
            for entry in live:
                state = self._states[entry.id]
                if state.cool_until <= now and state.rpm_wait(self._rpm, now) == 0.0:
                    state.requests.append(now)
                    self.last_used = entry
                    return entry
            return None

    def seconds_until_free(self, providers: Collection[str] | None = None,
                           exclude: Collection[str] = ()) -> float | None:
        """Seconds until an entry can be used; 0 when one can now.

        Returns:
            The shortest wait, or None when every entry is out.
        """
        with self._lock:
            now = self._clock()
            waits = [max(state.cool_until - now, state.rpm_wait(self._rpm, now), 0.0)
                     for state in (self._states[entry.id] for entry in
                                   self._candidates(providers, exclude)
                                   if self._states[entry.id].out_until <= now)]
            return min(waits) if waits else None

    def mark(self, entry: ListEntry, error: LLMError) -> ErrorKind:
        """Record a failure on *entry* and set ``error.reset_at``.

        Args:
            entry: The entry the call ran on.
            error: What happened.

        Returns:
            The kind it counts as: the third bad request in a row on one entry
            counts as a missing model.
        """
        with self._lock:
            state = self._states.get(entry.id)
            if state is None:  # the settings changed during the call
                return error.kind
            now, kind = self._clock(), error.kind
            state.bad_requests = state.bad_requests + 1 if kind is ErrorKind.BAD_REQUEST else 0
            if state.bad_requests >= BAD_REQUESTS_AS_MODEL:
                kind, state.bad_requests = ErrorKind.MODEL, 0
            if kind in RATE_KINDS:
                wait = (min(max(error.retry_after, MIN_COOL), MAX_COOL)
                        if error.retry_after else DEFAULT_COOL)
                state.cool_until, state.down = now + wait + self._jitter(wait), False
            elif kind in (ErrorKind.QUOTA_DAY, ErrorKind.SPEND_CAP, ErrorKind.AUTH,
                          ErrorKind.MODEL):
                self._take_out(entry, state, kind, error, now)
            return kind

    def mark_down(self, entry: ListEntry, seconds: float) -> None:
        """Leave *entry* alone for *seconds* after an outage."""
        with self._lock:
            state = self._states.get(entry.id)
            if state is not None:
                state.cool_until, state.down = self._clock() + seconds, True

    def mark_success(self, entry: ListEntry) -> None:
        """An answer: the bad-request count of *entry* starts over."""
        with self._lock:
            state = self._states.get(entry.id)
            if state is not None:
                state.bad_requests = 0

    def statuses(self) -> list[EntryStatus]:
        """What each entry is doing now, in list order, for a status list."""
        with self._lock:
            now = self._clock()
            return [self._status(entry, self._states[entry.id], now)
                    for entry in self._entries]

    @staticmethod
    def _status(entry: ListEntry, state: _State, now: float) -> EntryStatus:
        if state.out_until > now and state.out_kind is not None:
            until = state.out_until if math.isfinite(state.out_until) else None
            return EntryStatus(entry, state.out_kind.value, until)
        if state.cool_until > now:
            return EntryStatus(entry, "down" if state.down else "cooling", state.cool_until)
        return EntryStatus(entry, "ready", None)

    def reprobe(self) -> int:
        """Try again the entries skipped until restart (rejected key, missing model).

        Resume calls it: the user may have fixed the key or the model in the
        meantime, or the provider its account. A daily quota, a spend limit
        and the cooldowns stay.

        Returns:
            How many entries are back in the list.
        """
        with self._lock:
            back = 0
            for entry in self._entries:
                state = self._states[entry.id]
                if state.out_until == math.inf:
                    state.out_until, state.out_error, state.bad_requests = 0.0, None, 0
                    state.out_kind = None
                    back += 1
                    logger.info(f"LLM entry {entry.number} ({entry.label}) is tried again")
            return back

    def _take_out(self, entry: ListEntry, state: _State, kind: ErrorKind,
                  error: LLMError, now: float) -> None:
        """Skip *entry* until its reset; for a key or a model until restart."""
        if kind is ErrorKind.QUOTA_DAY:
            state.out_until = next_gemini_reset(now)
        elif kind is ErrorKind.SPEND_CAP:
            state.out_until = next_local_midnight(now)
        else:
            state.out_until = math.inf
        state.out_error, state.out_kind = error, kind
        error.reset_at = state.out_until if math.isfinite(state.out_until) else None
        logger.warning(f"LLM entry {entry.number} ({entry.label}) skipped "
                       f"({kind.name}) until "
                       + (datetime.fromtimestamp(state.out_until).isoformat(timespec="minutes")
                          if error.reset_at else "restart"))

    def _candidates(self, providers: Collection[str] | None,
                    exclude: Collection[str]) -> list[ListEntry]:
        return [entry for entry in self._entries
                if (providers is None or entry.provider in providers)
                and entry.id not in exclude]

    def _live(self, providers: Collection[str] | None, exclude: Collection[str],
              now: float) -> list[ListEntry]:
        """The candidates not out; raise AllEntriesOut when there are none."""
        candidates = self._candidates(providers, exclude)
        live = [entry for entry in candidates if self._states[entry.id].out_until <= now]
        if live:
            return live
        states = [self._states[entry.id] for entry in candidates]
        timed = [(state.out_until, state.out_error) for state in states
                 if math.isfinite(state.out_until) and state.out_error is not None]
        if timed:
            # The entry that comes back first names the kind, so a log line
            # and the text (which follows the reset time) agree.
            out_until, out_error = min(timed, key=lambda pair: pair[0])
            raise AllEntriesOut(out_error, out_until, self._out_kinds(states))
        last = next((state.out_error for state in reversed(states) if state.out_error),
                    LLMError(ErrorKind.AUTH, "no AI entry in the list"))
        raise AllEntriesOut(last, None, self._out_kinds(states))

    @staticmethod
    def _out_kinds(states: list[_State]) -> frozenset[ErrorKind]:
        """Why the entries are out."""
        return frozenset(state.out_kind for state in states if state.out_kind is not None)

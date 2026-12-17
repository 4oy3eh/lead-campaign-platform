"""The retry engine and the gate: waits, Stop and Pause, on a fake clock.

The list here is a one-entry stand-in; ``test_llm_failover.py`` runs the
engine over the real failover list. No request is sent and no real second
passes.
"""

from __future__ import annotations

from types import SimpleNamespace

import pytest

from shared.llm.errors import RATE_KINDS, ErrorKind, LLMError
from shared.llm.gate import Gate
from shared.llm.retry import STALL_SECONDS, run


class Clock:
    """Fake time: sleeping moves it; hooks run at given moments."""

    def __init__(self) -> None:
        self.now = 0.0
        self.sleeps: list[float] = []
        self.at: list[tuple[float, object]] = []

    def time(self) -> float:
        return self.now

    def sleep(self, seconds: float) -> None:
        self.sleeps.append(seconds)
        self.now += seconds
        for moment, hook in list(self.at):
            if self.now >= moment:
                self.at.remove((moment, hook))
                hook()

    def slept(self) -> float:
        return round(sum(self.sleeps), 3)


ENTRY = SimpleNamespace(id="e1", number=1, label="Konto 1", provider="gemini")


class OneEntry:
    """A list of one entry: it cools after a limit and goes down for a while."""

    def __init__(self, clock: Clock) -> None:
        self.clock = clock
        self.free_at = 0.0
        self.last_used = None
        self.marked: list[ErrorKind] = []

    @property
    def entries(self) -> list:
        return [ENTRY]

    def pick(self, providers=None, exclude=()):
        if self.clock.now < self.free_at or ENTRY.id in exclude:
            return None
        self.last_used = ENTRY
        return ENTRY

    def first(self, providers=None):
        return ENTRY

    def mark(self, entry, error: LLMError) -> ErrorKind:
        self.marked.append(error.kind)
        if error.kind in RATE_KINDS:
            self.free_at = self.clock.now + (error.retry_after or 60.0)
        return error.kind

    def mark_down(self, entry, seconds: float) -> None:
        self.free_at = self.clock.now + seconds

    def mark_success(self, entry) -> None:
        pass

    def seconds_until_free(self, providers=None, exclude=()):
        if ENTRY.id in exclude:
            return None
        return max(0.0, self.free_at - self.clock.now)


class Calls:
    """A call that raises the given errors one by one, then answers."""

    def __init__(self, *errors: Exception) -> None:
        self.errors = list(errors)
        self.count = 0

    def __call__(self, entry) -> str:
        self.count += 1
        if self.errors:
            raise self.errors.pop(0)
        return "Antwort"


@pytest.fixture
def clock() -> Clock:
    return Clock()


def _run(clock: Clock, calls: Calls, gate: Gate | None = None, events: list | None = None):
    gate = gate or Gate(clock=clock.time, sleep=clock.sleep)
    on_event = events.append if events is not None else None
    return run(calls, lambda exc: None, OneEntry(clock), gate, on_event, clock=clock.time)


def _error(kind: ErrorKind, retry_after: float | None = None) -> LLMError:
    return LLMError(kind, "synthetic", retry_after=retry_after)


def test_an_answer_needs_no_wait(clock):
    assert _run(clock, Calls()) == "Antwort"
    assert clock.sleeps == []


def test_a_server_error_is_retried_on_the_same_entry_after_10_and_20_seconds(clock):
    calls = Calls(_error(ErrorKind.SERVER), _error(ErrorKind.SERVER))
    assert _run(clock, calls) == "Antwort"
    assert (calls.count, clock.slept()) == (3, 30.0)


def test_after_its_retries_the_entry_is_down_for_a_minute(clock):
    calls = Calls(*[_error(ErrorKind.SERVER)] * 3)
    events: list = []
    assert _run(clock, calls, events=events) == "Antwort"
    assert (calls.count, clock.slept()) == (4, 90.0)
    assert [(e.kind, e.reason) for e in events] == [
        ("wait", "server"), ("wait", "server"), ("wait", "server")]
    assert [e.seconds for e in events] == [10.0, 20.0, 60.0]


def test_a_request_that_never_left_is_retried_after_2_4_and_8_seconds(clock):
    calls = Calls(*[_error(ErrorKind.NOT_SENT)] * 3)
    assert _run(clock, calls) == "Antwort"
    assert (calls.count, clock.slept()) == (4, 14.0)


def test_a_minute_limit_waits_the_servers_time(clock):
    calls = Calls(_error(ErrorKind.RATE_MINUTE, retry_after=7.0))
    assert _run(clock, calls) == "Antwort"
    assert (calls.count, clock.slept()) == (2, 7.0)


@pytest.mark.parametrize("kind", [ErrorKind.BAD_REQUEST, ErrorKind.REFUSED,
                                  ErrorKind.TRUNCATED, ErrorKind.EMPTY])
def test_an_item_error_is_not_retried(clock, kind):
    calls = Calls(_error(kind))
    with pytest.raises(LLMError) as raised:
        _run(clock, calls)
    assert (raised.value.kind, calls.count, clock.sleeps) == (kind, 1, [])
    assert raised.value.entry is ENTRY


def test_a_timeout_is_not_repeated_on_the_same_entry(clock):
    calls = Calls(_error(ErrorKind.TIMEOUT))
    with pytest.raises(LLMError) as raised:
        _run(clock, calls)
    assert (raised.value.kind, calls.count) == (ErrorKind.TIMEOUT, 1)


def test_a_bug_of_ours_propagates_unchanged(clock):
    calls = Calls(KeyError("paragraph"))
    with pytest.raises(KeyError):
        _run(clock, calls)
    assert calls.count == 1


def test_an_sdk_error_is_classified_by_the_given_function(clock):
    calls = Calls(RuntimeError("sdk"))

    def classify(exc: BaseException) -> LLMError | None:
        return _error(ErrorKind.SERVER) if isinstance(exc, RuntimeError) else None

    gate = Gate(clock=clock.time, sleep=clock.sleep)
    assert run(calls, classify, OneEntry(clock), gate, clock=clock.time) == "Antwort"
    assert clock.slept() == 10.0


def test_ten_minutes_of_bare_429s_end_the_call_as_stalled(clock):
    calls = Calls(*[_error(ErrorKind.RATE_UNKNOWN)] * 1000)
    with pytest.raises(LLMError) as raised:
        _run(clock, calls)
    assert raised.value.kind is ErrorKind.STALLED
    assert raised.value.cause is ErrorKind.RATE_UNKNOWN
    assert STALL_SECONDS <= clock.now < STALL_SECONDS + 61
    assert calls.count == 11


def test_ten_minutes_of_outage_end_the_call_as_stalled_too(clock):
    calls = Calls(*[_error(ErrorKind.SERVER)] * 1000)
    with pytest.raises(LLMError) as raised:
        _run(clock, calls)
    assert raised.value.kind is ErrorKind.STALLED
    assert raised.value.cause is ErrorKind.SERVER
    assert STALL_SECONDS <= clock.now < STALL_SECONDS + 61


# --------------------------------------------------------------------------- #
# Stop and Pause
# --------------------------------------------------------------------------- #

def test_stop_in_a_retry_wait_makes_no_further_call(clock):
    """tenacity runs the next attempt when its sleep returns; ours raises."""
    stop = SimpleNamespace(pressed=False)
    clock.at.append((3.0, lambda: setattr(stop, "pressed", True)))
    gate = Gate(lambda: stop.pressed, clock=clock.time, sleep=clock.sleep)
    calls = Calls(_error(ErrorKind.SERVER))
    with pytest.raises(LLMError) as raised:
        _run(clock, calls, gate)
    assert raised.value.kind is ErrorKind.STOPPED
    assert calls.count == 1


def test_stop_ends_a_long_cool_wait_within_a_second(clock):
    stop = SimpleNamespace(pressed=False)
    clock.at.append((30.0, lambda: setattr(stop, "pressed", True)))
    gate = Gate(lambda: stop.pressed, clock=clock.time, sleep=clock.sleep)
    calls = Calls(_error(ErrorKind.RATE_MINUTE, retry_after=120.0))
    with pytest.raises(LLMError) as raised:
        _run(clock, calls, gate)
    assert raised.value.kind is ErrorKind.STOPPED
    assert clock.now - 30.0 <= 1.0
    assert calls.count == 1


def test_a_stopped_run_sends_nothing(clock):
    calls = Calls()
    with pytest.raises(LLMError):
        _run(clock, calls, Gate(lambda: True, clock=clock.time, sleep=clock.sleep))
    assert calls.count == 0


def test_pause_blocks_the_next_attempt_until_resume(clock):
    run_state = SimpleNamespace(paused=True)
    clock.at.append((50.0, lambda: setattr(run_state, "paused", False)))
    gate = Gate(paused=lambda: run_state.paused, clock=clock.time, sleep=clock.sleep)
    assert _run(clock, Calls(), gate) == "Antwort"
    assert clock.now >= 50.0


def test_stop_releases_a_pause(clock):
    flags = SimpleNamespace(paused=True, stopped=False)
    clock.at.append((5.0, lambda: setattr(flags, "stopped", True)))
    gate = Gate(lambda: flags.stopped, lambda: flags.paused,
                clock=clock.time, sleep=clock.sleep)
    calls = Calls()
    with pytest.raises(LLMError) as raised:
        _run(clock, calls, gate)
    assert (raised.value.kind, calls.count) == (ErrorKind.STOPPED, 0)
    assert clock.now <= 5.0 + 1.0


def test_a_gate_from_an_event():
    import threading

    stop = threading.Event()
    gate = Gate.from_event(stop)
    gate.check()
    stop.set()
    with pytest.raises(LLMError):
        gate.check()


def test_the_wait_itself_raises_on_stop(clock):
    """Not only the hold before the next attempt: the wait ends within a tick."""
    stop = SimpleNamespace(pressed=False)
    clock.at.append((3.0, lambda: setattr(stop, "pressed", True)))
    gate = Gate(lambda: stop.pressed, clock=clock.time, sleep=clock.sleep)
    with pytest.raises(LLMError) as raised:
        gate.wait(60.0)
    assert raised.value.kind is ErrorKind.STOPPED
    assert 3.0 <= clock.now <= 3.0 + 0.2


def test_the_sleep_hook_alone_ends_the_retries_on_stop(clock):
    """With a hold that lets everything through, Stop in the wait still sends nothing more."""
    stop = SimpleNamespace(pressed=False)
    clock.at.append((3.0, lambda: setattr(stop, "pressed", True)))
    gate = Gate(lambda: stop.pressed, clock=clock.time, sleep=clock.sleep)
    gate.hold = lambda: None
    calls = Calls(_error(ErrorKind.SERVER), _error(ErrorKind.SERVER))
    with pytest.raises(LLMError) as raised:
        _run(clock, calls, gate)
    assert (raised.value.kind, calls.count) == (ErrorKind.STOPPED, 1)
    assert clock.now < 10.0

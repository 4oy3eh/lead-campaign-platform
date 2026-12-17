"""Stop and Pause for the waits of an LLM call.

A worker hands its Stop and Pause flags to the LLM client as a :class:`Gate`.
Every wait of the retry engine sleeps through :meth:`Gate.wait`, which raises
as soon as Stop is pressed, and every attempt first passes :meth:`Gate.hold`,
which blocks while the run is paused.
"""

from __future__ import annotations

import threading
import time
from collections.abc import Callable

from shared.llm.errors import ErrorKind, LLMError

#: How often a wait looks at Stop, in seconds.
TICK = 0.2


def _never() -> bool:
    return False


class Gate:
    """The Stop and Pause flags of one run, for the waits of the LLM client.

    Args:
        stopped: True once the user pressed Stop.
        paused: True while the run is paused.
        clock: Monotonic seconds; injectable for tests.
        sleep: Sleeps the given seconds; injectable for tests.
    """

    def __init__(
        self,
        stopped: Callable[[], bool] = _never,
        paused: Callable[[], bool] = _never,
        *,
        clock: Callable[[], float] = time.monotonic,
        sleep: Callable[[float], None] = time.sleep,
    ) -> None:
        """Build the gate from the run's flags."""
        self._stopped = stopped
        self._paused = paused
        self._clock = clock
        self._sleep = sleep

    @classmethod
    def from_event(cls, stop: threading.Event) -> Gate:
        """A gate that stops when *stop* is set; it never pauses.

        Args:
            stop: The worker's stop event.

        Returns:
            The gate.
        """
        return cls(stop.is_set)

    def check(self) -> None:
        """Raise when Stop was pressed.

        Raises:
            LLMError: Kind ``STOPPED``.
        """
        if self._stopped():
            raise LLMError(ErrorKind.STOPPED, "stopped while waiting for the AI")

    def wait(self, seconds: float) -> None:
        """Sleep *seconds*, looking at Stop every :data:`TICK` seconds.

        Also the sleep hook of tenacity: it must raise on Stop, because
        tenacity runs the next attempt whenever its sleep returns.

        Args:
            seconds: How long to wait; 0 only checks Stop.

        Raises:
            LLMError: Kind ``STOPPED``, at most one tick after Stop.
        """
        end = self._clock() + max(0.0, seconds)
        while True:
            self.check()
            remaining = end - self._clock()
            if remaining <= 0:
                return
            self._sleep(min(TICK, remaining))

    def hold(self) -> None:
        """Block while the run is paused; return at once otherwise.

        Raises:
            LLMError: Kind ``STOPPED``, also when Stop ends the pause.
        """
        self.check()
        while self._paused():
            self._sleep(TICK)
            self.check()

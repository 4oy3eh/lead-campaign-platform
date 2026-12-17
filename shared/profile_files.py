"""Reading a profile's files for a mail while others may be using them."""

from __future__ import annotations

import time
from collections.abc import Callable
from typing import TypeVar

#: A virus scanner, a backup or the user saving a file blocks it for a moment.
_RETRIES = 10
_RETRY_SECONDS = 0.5

_Files = TypeVar("_Files")


class ProfileFilesUnreadable(RuntimeError):
    """A file of the profile cannot be read, so no mail can be built for it."""


def read_patiently(read: Callable[[], _Files], is_stopped: Callable[[], bool]) -> _Files:
    """Read the files, for up to five seconds when they are unreadable.

    Args:
        read: Reads them; called again after each :class:`ProfileFilesUnreadable`.
        is_stopped: True ends the wait, because the run was stopped.

    Returns:
        What *read* returns.

    Raises:
        ProfileFilesUnreadable: They stayed unreadable, or the run was stopped.
    """
    for _ in range(_RETRIES):
        try:
            return read()
        except ProfileFilesUnreadable:
            if not is_stopped():
                time.sleep(_RETRY_SECONDS)
            if is_stopped():
                raise
    return read()

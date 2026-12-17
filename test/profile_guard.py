"""No test touches the app's real profiles: ``profiles/`` of the checkout.

In a source checkout the app-data directory is the repository root
(:func:`shared.paths.get_app_data_dir`), and its ``profiles/`` holds the
firms' real profile data: senders, SMTP logins, signatures. A test that
builds a ``ProfileManager`` or a ``TemplateLoader`` without a directory of
its own reads that data, and may write a ``default`` profile into it.

:func:`install` adds an audit hook (:func:`sys.addaudithook`) that refuses
every open, listing, creation, rename or removal of a path in those
directories with a :class:`ProfilesTouched` error, before the file is opened,
and remembers it: code that swallows the error still has its test failed by
the ``conftest`` fixture, through :func:`take`. A test whose code needs a
profile gives it a directory under ``tmp_path``, or stubs the loading.
"""

from __future__ import annotations

import os
import sys
from pathlib import Path

from shared.paths import get_app_data_dir

#: The repository root.
ROOT = Path(__file__).resolve().parent.parent
#: The audit events that name a path: per path argument, its position and the
#: position of the directory descriptor it is relative to (None: the event has none).
_PATH_ARGS: dict[str, tuple[tuple[int, int | None], ...]] = {
    "open": ((0, None),),
    "os.listdir": ((0, None),),
    "os.scandir": ((0, None),),
    "os.mkdir": ((0, 2),),
    "os.rename": ((0, 2), (1, 3)),
    "os.replace": ((0, 2), (1, 3)),
    "os.remove": ((0, 1),),
    "os.rmdir": ((0, 1),),
    "os.truncate": ((0, None),),
    "shutil.copyfile": ((0, None), (1, None)),
    "shutil.copytree": ((0, None), (1, None)),
    "shutil.move": ((0, None), (1, None)),
    "shutil.rmtree": ((0, 1),),
}


class ProfilesTouched(PermissionError):
    """A test tried to use a path in the app's real ``profiles/`` directory."""


def _protected() -> tuple[str, ...]:
    """The real profile directories, normalised: the checkout's and the app-data one's."""
    folders = {ROOT / "profiles", get_app_data_dir() / "profiles"}
    return tuple(sorted({os.path.normcase(os.path.abspath(folder)) for folder in folders}))


_PROTECTED = _protected()
_touched: list[str] = []
_installed: list[bool] = []


def is_protected(path: object) -> bool:
    """True when *path* is one of the real profile directories or lies inside one.

    Args:
        path: An audit event's path argument: a string, bytes, a path-like
            object, or a file descriptor (never protected).
    """
    if isinstance(path, int) or path is None:
        return False
    try:
        name = os.path.normcase(os.path.abspath(os.fsdecode(path)))
    except (TypeError, ValueError):
        return False
    return any(name == folder or name.startswith(folder + os.sep) for folder in _PROTECTED)


def refused(event: str, args: tuple) -> str | None:
    """The path of a real profile directory the audit event *event* names, if any.

    A relative path is resolved against the working directory only when it is
    relative to it. One given with a directory descriptor (``dir_fd``) is
    relative to that directory, and ``os.open`` never reports its ``dir_fd``
    (its event has the mode None): ``shutil.rmtree`` walks a tree that way on
    Linux, so the ``profiles`` folder of a settings backup reaches the hook as
    the bare name ``profiles``. Such a name is not judged; a walk into a real
    profile directory starts with an event that names it (``shutil.rmtree``,
    ``os.scandir`` or ``os.open`` of its path, or ``open``).

    Args:
        event: The audit event's name.
        args: Its arguments.

    Returns:
        The refused path as given, or None.
    """
    for position, dir_fd in _PATH_ARGS.get(event, ()):
        if position >= len(args):
            continue
        path = args[position]
        relative_to_a_descriptor = (
            (dir_fd is not None and dir_fd < len(args) and args[dir_fd] is not None)
            or (event == "open" and len(args) > 1 and args[1] is None))
        if relative_to_a_descriptor and not _is_absolute(path):
            continue
        if is_protected(path):
            return os.fsdecode(path)
    return None


def _is_absolute(path: object) -> bool:
    """True when *path* is an absolute path (False for anything that is no path)."""
    try:
        return os.path.isabs(os.fsdecode(path))
    except (TypeError, ValueError):
        return False


def _audit(event: str, args: tuple) -> None:
    """Refuse and remember an event that names a path in a real profile directory."""
    path = refused(event, args)
    if path is not None:
        _touched.append(f"{event} {path}")
        raise ProfilesTouched(f"a test must not touch the real profiles: {event} {path}")


def install() -> None:
    """Add the audit hook; once per process (an audit hook cannot be removed)."""
    if not _installed:
        sys.addaudithook(_audit)
        _installed.append(True)


def take() -> list[str]:
    """The refused events since the last call, and forget them.

    Returns:
        One ``"<event> <path>"`` line per refused event.
    """
    taken = list(_touched)
    _touched.clear()
    return taken

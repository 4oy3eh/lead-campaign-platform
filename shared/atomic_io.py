"""Crash-safe, corruption-resilient persistence for small JSON/text config files.

The app stores per-firm settings (``profile.json``) and global settings
(``config.json``) as plain files next to the executable. Two failure modes used
to make an interrupted or concurrent write **silently destroy** those files:

1. Non-atomic writes — writing straight into the target file. A crash, a kill,
   or two writers racing left a truncated / half-written file on disk.
2. Swallow-on-read — a corrupt file was read as ``{}`` / defaults, and the very
   next save overwrote the corrupt file with that empty value, making the loss
   permanent (and, for profiles, minting a brand-new UUID over the old data).

This module removes both:

- :func:`write_text_atomic` / :func:`write_json_atomic` write to a temp file in
  the same directory, ``fsync`` it, keep a ``.bak`` of the previous good file,
  then ``os.replace`` — an atomic rename, so a reader always sees either the
  complete old file or the complete new file, never a torn one.
- :func:`read_json_resilient` distinguishes *missing* from *corrupt*. On corrupt
  JSON it quarantines the bad bytes (``.corrupt-<ts>``), transparently recovers
  from ``.bak`` when possible, and never silently returns an empty value that a
  caller could persist over real data.
"""

from __future__ import annotations

import codecs
import json
import logging
import os
import shutil
import tempfile
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any, Callable, Literal, Tuple

logger = logging.getLogger(__name__)

ReadStatus = Literal["ok", "missing", "recovered", "corrupt"]


@dataclass(frozen=True)
class JsonRead:
    """What :func:`read_json_report` found.

    Attributes:
        data: The parsed JSON, or the fallback value.
        status: See :func:`read_json_resilient`.
        had_bom: The file starts with a UTF-8 byte order mark.
        error_line: Where a damaged file stops being UTF-8 JSON; None when it
            could not be opened at all.
        quarantine: The copy of a damaged file, if one could be made.
    """

    data: Any
    status: ReadStatus
    had_bom: bool = False
    error_line: int | None = None
    quarantine: Path | None = None


def write_text_atomic(
    path: str | Path,
    content: str,
    *,
    encoding: str = "utf-8",
    keep_backup: bool = True,
) -> None:
    """Atomically write *content* to *path*, keeping a ``.bak`` of the old file.

    Writes to a temp file in the same directory, flushes+fsyncs it, then
    ``os.replace``s it onto *path* (atomic on Windows and POSIX). On any error
    the temp file is removed and the original *path* is left untouched.

    Args:
        path: Destination file.
        content: Text to write.
        encoding: Text encoding.
        keep_backup: Copy the existing file to ``<path>.bak`` before replacing.
    """
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)

    if keep_backup and path.is_file():
        try:
            shutil.copy2(str(path), str(_backup_path(path)))
        except OSError as exc:  # backup is best-effort, never block the write
            logger.debug("Could not write backup for %s: %s", path, exc)

    fd, tmp_name = tempfile.mkstemp(
        dir=str(path.parent), prefix=f".{path.name}.", suffix=".tmp"
    )
    try:
        with os.fdopen(fd, "w", encoding=encoding) as handle:
            handle.write(content)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp_name, str(path))  # atomic rename
    except BaseException:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise


def write_json_atomic(path: str | Path, data: Any, **kwargs: Any) -> None:
    """Serialize *data* to pretty JSON and write it atomically (see write_text_atomic)."""
    write_text_atomic(
        path, json.dumps(data, indent=2, ensure_ascii=False), **kwargs
    )


def read_json_resilient(
    path: str | Path,
    *,
    default_factory: Callable[[], Any] = dict,
) -> Tuple[Any, ReadStatus]:
    """Read JSON from *path*, recovering from corruption instead of hiding it.

    Returns a ``(data, status)`` pair:

    - ``"ok"``        — file parsed cleanly.
    - ``"missing"``   — file does not exist; *data* is ``default_factory()``.
    - ``"recovered"`` — file was corrupt but ``<path>.bak`` parsed; *data* is the
      backup's content (the corrupt file is quarantined first).
    - ``"corrupt"``   — file was corrupt and no usable backup existed; the bad
      bytes are quarantined to ``<path>.corrupt-<timestamp>`` and *data* is
      ``default_factory()``. Callers MUST NOT blindly overwrite *path* in this
      case — the quarantine keeps the bytes, but the live file still holds them.

    Args:
        path: File to read.
        default_factory: Produces the fallback value for missing/corrupt files.
    """
    read = read_json_report(path, default_factory=default_factory)
    return read.data, read.status


def read_json_report(
    path: str | Path,
    *,
    default_factory: Callable[[], Any] = dict,
) -> JsonRead:
    """Read JSON like :func:`read_json_resilient` and say what was wrong.

    A UTF-8 byte order mark (Notepad, PowerShell) is accepted.

    Args:
        path: File to read.
        default_factory: Produces the fallback value for missing/corrupt files.

    Returns:
        The data and what is known about the file.
    """
    path = Path(path)
    if not path.exists():
        return JsonRead(default_factory(), "missing")
    try:
        raw = path.read_bytes()
        return JsonRead(_parse(raw), "ok", had_bom=raw.startswith(codecs.BOM_UTF8))
    except (ValueError, OSError) as exc:
        line = _error_line(exc)
        quarantine = _quarantine(path, exc, line)

    backup = _backup_path(path)
    if backup.is_file():
        try:
            data = _parse(backup.read_bytes())
            logger.warning("Recovered %s from backup %s", path, backup)
            return JsonRead(data, "recovered", error_line=line, quarantine=quarantine)
        except (ValueError, OSError):
            logger.error("Backup %s is also unreadable", backup)
    return JsonRead(default_factory(), "corrupt", error_line=line, quarantine=quarantine)


def _parse(raw: bytes) -> Any:
    """Parse UTF-8 JSON, with or without a byte order mark."""
    return json.loads(raw.decode("utf-8-sig"))


def _error_line(exc: Exception) -> int | None:
    """The line a parse error points at, None for any other error."""
    if isinstance(exc, json.JSONDecodeError):
        return exc.lineno
    if isinstance(exc, UnicodeDecodeError):
        return exc.object.count(b"\n", 0, exc.start) + 1
    return None


def _quarantine(path: Path, exc: Exception, line: int | None) -> Path | None:
    """Copy a damaged file to ``<path>.corrupt-<timestamp>``; None if that fails."""
    target = path.with_name(f"{path.name}.corrupt-{datetime.now():%Y%m%d-%H%M%S}")
    # The text of a UnicodeDecodeError quotes a byte of the file, possibly of a
    # password, so parse errors are named by type and line only.
    reason = exc if isinstance(exc, OSError) else f"{type(exc).__name__} in line {line}"
    try:
        shutil.copy2(str(path), str(target))
    except OSError:
        logger.error("Corrupt file %s could not be quarantined (%s)", path, reason)
        return None
    logger.error("Corrupt file %s quarantined to %s (%s)", path, target, reason)
    return target


def _backup_path(path: Path) -> Path:
    """Return the sibling ``.bak`` path for *path*."""
    return path.with_name(path.name + ".bak")

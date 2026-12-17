"""Shared library of static email-attachment files.

A single app-level folder (``<app_data>/attachments/``) holds every static file
that any firm might attach to its campaign emails. Each profile stores only the
*basenames* it wants (in ``profile.json['attachments']``); the actual bytes live
once in this shared library so several firms can reuse the same flyer/price list.

Importing copies external files into the library (de-duplicating names on
content collision). Resolving turns a profile's basename list into absolute
paths, silently dropping any file that has since been deleted.
"""

from __future__ import annotations

import builtins
import filecmp
import logging
import shutil
from pathlib import Path
from typing import Iterable, Optional

from shared.paths import get_app_data_dir

logger = logging.getLogger(__name__)


class AttachmentLibrary:
    """Manage the shared folder of static email attachments."""

    def __init__(self, base_dir: Optional[Path] = None) -> None:
        """Initialize the library.

        Args:
            base_dir: Override the library folder (defaults to
                ``<app_data>/attachments/``). Mainly for tests.
        """
        self._dir = Path(base_dir) if base_dir else get_app_data_dir() / "attachments"

    @property
    def dir(self) -> Path:
        """Return the library folder, creating it if necessary."""
        self._dir.mkdir(parents=True, exist_ok=True)
        return self._dir

    def path_for(self, name: str) -> Path:
        """Return the absolute path a basename maps to inside the library."""
        return self.dir / name

    # This method shadows the builtin in the class body, so the annotations
    # of the class name builtins.list.
    def list(self) -> builtins.list[str]:
        """Return the basenames of all files currently in the library, sorted."""
        return sorted(p.name for p in self.dir.iterdir() if p.is_file())

    def import_files(self, paths: Iterable[str]) -> builtins.list[str]:
        """Copy *paths* into the library and return their library basenames.

        A file whose name already exists is reused when the content is identical,
        otherwise stored under a de-duplicated name (``flyer (1).pdf``). Files
        that already live inside the library are returned unchanged.

        Args:
            paths: Absolute paths of files chosen by the user.

        Returns:
            The basenames under which the files are available in the library.
        """
        result: list[str] = []
        for raw in paths:
            src = Path(raw)
            if not src.is_file():
                logger.warning("Attachment import skipped (not a file): %s", raw)
                continue
            if src.parent.resolve() == self.dir.resolve():
                result.append(src.name)  # already in the library
                continue
            target_name = self._resolve_target_name(src)
            shutil.copy2(str(src), str(self.dir / target_name))
            result.append(target_name)
        return result

    def resolve(self, names: Iterable[str]) -> builtins.list[str]:
        """Turn basenames into absolute paths, dropping any that no longer exist."""
        resolved: list[str] = []
        for name in names:
            path = self.path_for(name)
            if path.is_file():
                resolved.append(str(path))
            else:
                logger.warning("Attachment '%s' missing from library — skipped", name)
        return resolved

    def _resolve_target_name(self, src: Path) -> str:
        """Pick a library filename for *src*, reusing/uniquifying on collision."""
        candidate = self.dir / src.name
        if not candidate.exists():
            return src.name
        if candidate.is_file() and filecmp.cmp(str(src), str(candidate), shallow=False):
            return src.name  # identical content already stored
        stem, suffix = src.stem, src.suffix
        counter = 1
        while (self.dir / f"{stem} ({counter}){suffix}").exists():
            counter += 1
        return f"{stem} ({counter}){suffix}"

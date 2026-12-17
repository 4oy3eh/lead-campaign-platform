"""The repository's own Python files, for the tests that scan the source.

A walk of the checkout (``Path.rglob``) also enters folders that hold no
source: ``.venv``, and the app's data next to ``main.py`` — ``profiles/`` with
the firms' real profile data, which ``profile_guard.py`` refuses to list.
:func:`python_files` asks git instead: the files it tracks and the new ones
it would track, so every ignored folder (``.gitignore``) is left out.
"""

from __future__ import annotations

import subprocess
from pathlib import Path

#: The repository root.
ROOT = Path(__file__).resolve().parent.parent


def python_files() -> list[Path]:
    """The ``*.py`` files git tracks or would track, sorted, as absolute paths.

    Returns:
        Every tracked Python file that still exists, and every untracked one
        that ``.gitignore`` does not exclude.
    """
    listed = subprocess.run(
        ["git", "ls-files", "--cached", "--others", "--exclude-standard", "-z", "--", "*.py"],
        cwd=ROOT, capture_output=True, check=True,
    ).stdout.decode("utf-8")
    # A tracked file deleted in the working tree is still in the index.
    paths = {ROOT / name for name in listed.split("\0") if name}
    return sorted(path for path in paths if path.is_file())

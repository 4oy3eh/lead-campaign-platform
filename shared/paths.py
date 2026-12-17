"""Where the app's writable data and its bundled resources live.

Both functions resolve the same way in a source checkout and in a frozen
(PyInstaller onedir) build. They used to live in ``config_manager``; they
are here so that ``shared`` and ``database`` can locate files without
importing the configuration layer above them.

Tests that redirect the app-data directory patch
``shared.paths.get_app_data_dir`` (for modules that import it lazily) or the
name in the importing module (for modules that import it at the top).
"""

import sys
from pathlib import Path

#: The repository root in a source checkout: this file is ``shared/paths.py``.
_SOURCE_ROOT = Path(__file__).parent.parent


def get_app_data_dir() -> Path:
    """Return the writable application data directory.

    This is the directory that contains config.json, data/, and logs/.
    It is always next to the .exe / .app — NOT inside _internal/ — so the
    user can read/write files there freely.

    Frozen app  → parent of sys.executable
    Development → the project root (the directory that holds main.py)

    Returns:
        The app-data directory.
    """
    if getattr(sys, 'frozen', False):
        return Path(sys.executable).parent
    return _SOURCE_ROOT


def get_resource_path(relative_path: str) -> Path:
    """Resolve a bundled resource path for both dev and frozen (PyInstaller) builds.

    PyInstaller onedir extracts bundled data to sys._MEIPASS at runtime:
      Windows : <dist>/<AppName>/_internal/
      macOS   : <AppName>.app/Contents/MacOS/_internal/

    Usage:
        logo       = get_resource_path('assets/header_logo.png')
        fonts_dir  = get_resource_path('assets/fonts')
        trans_dir  = get_resource_path('translations')
        tmpl_dir   = get_resource_path('templates')
        prompt_txt = get_resource_path('prompts/ki_personalization.txt')

    Args:
        relative_path: Path of the resource relative to the bundle root.

    Returns:
        The absolute path of the resource.
    """
    if getattr(sys, 'frozen', False):
        # Frozen app: PyInstaller sets sys._MEIPASS to the extraction dir
        base = Path(getattr(sys, '_MEIPASS', Path(sys.executable).parent))
    else:
        # Development: the project root (same directory as main.py)
        base = _SOURCE_ROOT
    return base / relative_path

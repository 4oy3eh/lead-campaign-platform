"""Playwright browser management utilities.

Playwright's Python package (bundled in the .exe via PyInstaller) relies on
browser binaries that must be installed separately into a system location:
  Windows : %LOCALAPPDATA%\\ms-playwright\\
  macOS   : ~/Library/Caches/ms-playwright/
  Linux   : ~/.cache/ms-playwright/

The browsers are ~150 MB and persist across app updates — the user only needs
to install them once.

Public API:
    is_chromium_installed() -> bool          Fast filesystem check, no subprocess.
    german_stealth() -> Stealth | None       playwright-stealth set up for German pages.
    PlaywrightInstallWorker(QThread)         Qt worker — runs install in background,
                                             emits lines and a done/error signal.
"""

from __future__ import annotations

import logging
import os
import subprocess
import sys
from pathlib import Path
from typing import TYPE_CHECKING

from PyQt6.QtCore import QThread, pyqtSignal

if TYPE_CHECKING:
    from playwright_stealth import Stealth

logger = logging.getLogger(__name__)

#: What ``navigator.languages`` reports: every browser context of the app
#: uses ``locale="de-DE"``, and stealth's own default is en-US.
GERMAN_LANGUAGES = ("de-DE", "de")


def _ms_playwright_dir() -> Path:
    """Return the platform-specific ms-playwright directory."""
    if sys.platform == "win32":
        return Path(os.environ.get("LOCALAPPDATA", "")) / "ms-playwright"
    if sys.platform == "darwin":
        return Path.home() / "Library" / "Caches" / "ms-playwright"
    return Path.home() / ".cache" / "ms-playwright"


def is_chromium_installed() -> bool:
    """Return True if a Playwright Chromium build is present on this system.

    Only checks the filesystem — no subprocess, safe to call from the UI thread.
    """
    base = _ms_playwright_dir()
    if not base.is_dir():
        return False
    return any(base.glob("chromium-*"))


def german_stealth() -> Stealth | None:
    """playwright-stealth (2.x) with the navigator languages of a German browser.

    The form analyser and the form sender apply it to their browser context
    (``apply_stealth_sync``) before the page opens, so both see the same
    page; the site extractor wraps its Playwright instance (``use_sync``).

    Returns:
        The configured ``Stealth``, or None when the package is not
        installed: the browser then runs without it (a warning is logged).
    """
    try:
        from playwright_stealth import Stealth
    except ImportError:
        logger.warning("playwright-stealth is not installed: the browser runs without stealth")
        return None
    return Stealth(navigator_languages_override=GERMAN_LANGUAGES)


def _build_install_command() -> tuple[list[str], dict]:
    """Return (command, env) to run 'playwright install chromium'.

    Playwright's CLI is a Node.js script.  The correct invocation is:
        node  playwright/driver/package/cli.js  install  chromium

    Dev mode (python main.py):
        node_exe and cli.js are resolved from the installed playwright package
        via playwright._impl._driver.compute_driver_executable().

    Frozen app (the PyInstaller onedir .exe):
        The pyinstaller-hooks-contrib playwright hook bundles
        node.exe + driver/package/ into _MEIPASS/playwright/driver/.
        sys.executable is the .exe itself — NOT a Python interpreter —
        so "sys.executable -m playwright" would re-launch the app.

    Raises:
        RuntimeError: In frozen mode when the bundled driver files are missing
            (indicates an incomplete PyInstaller build).
    """
    from playwright._impl._driver import compute_driver_executable, get_driver_env

    env = get_driver_env()

    if getattr(sys, "frozen", False):
        # Frozen: use node.exe + cli.js bundled inside _MEIPASS by the hook
        driver_dir = Path(getattr(sys, "_MEIPASS", "")) / "playwright" / "driver"
        node_exe = driver_dir / ("node.exe" if sys.platform == "win32" else "node")
        cli_js = driver_dir / "package" / "cli.js"
        if node_exe.exists() and cli_js.exists():
            return [str(node_exe), str(cli_js), "install", "chromium"], env
        raise RuntimeError(
            f"Playwright driver not found inside the bundled app.\n"
            f"Expected node binary : {node_exe}\n"
            f"Expected CLI script  : {cli_js}\n"
            "Rebuild the app with pyinstaller-hooks-contrib ≥ 2025.11 which "
            "ships the playwright hook that copies the driver automatically."
        )

    # Dev mode: playwright package resolves driver paths relative to __file__
    node_exe, cli_js = compute_driver_executable()
    return [node_exe, cli_js, "install", "chromium"], env


class PlaywrightInstallWorker(QThread):
    """Background worker that installs Playwright Chromium.

    Signals:
        output_line(str): One line of stdout/stderr output from the installer.
        finished_ok():    Install completed successfully.
        finished_err(str): Install failed; argument is the error message.
    """

    output_line = pyqtSignal(str)
    finished_ok = pyqtSignal()
    finished_err = pyqtSignal(str)

    def run(self) -> None:
        try:
            cmd, env = _build_install_command()
        except RuntimeError as exc:
            logger.error(f"❌ Cannot build Playwright install command: {exc}")
            self.finished_err.emit(str(exc))
            return

        logger.info(f"Playwright install: {' '.join(cmd)}")

        # Suppress a spurious terminal window on Windows when the parent app
        # was built with console=False (windowed mode).
        creation_flags = subprocess.CREATE_NO_WINDOW if sys.platform == "win32" else 0

        try:
            proc = subprocess.Popen(
                cmd,
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                text=True,
                bufsize=1,
                env=env,
                creationflags=creation_flags,
            )
            assert proc.stdout is not None
            for line in proc.stdout:
                line = line.rstrip()
                if line:
                    self.output_line.emit(line)
                    logger.info(f"[playwright] {line}")
            proc.wait()
            if proc.returncode == 0:
                logger.info("✅ Playwright Chromium installed successfully")
                self.finished_ok.emit()
            else:
                msg = f"Installer exited with code {proc.returncode}"
                logger.error(f"❌ {msg}")
                self.finished_err.emit(msg)
        except Exception as exc:
            logger.error(f"❌ Playwright install error: {exc}")
            self.finished_err.emit(str(exc))

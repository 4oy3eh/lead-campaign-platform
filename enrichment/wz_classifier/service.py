"""The WZ 2025 analysis as a process of its own, beside the app.

    python -m enrichment.wz_classifier.service [--config PATH]

The analysis runs for weeks while the user works in the app, so it does not
live inside it: a slow crawl never slows the interface, closing or updating
the app does not stop it, and a crash on one side leaves the other running.

The two talk through the one-row table ``wz_service``:

* **The app** (``controllers/wz_service_controller.py``) writes what it wants:
  ``desired`` run or stop, the selection, the budget of the whole request and
  the judge profile. It starts this process in a minimised console window.
* **This process** reports what it does, every :data:`HEARTBEAT_SECONDS`:
  its state, a heartbeat, the pipeline's counters, the money spent on the
  request (across restarts, so a restart never resets the budget) and the
  companies whose contacts it filled (cumulative, so the app knows when to
  reload its campaign data).

It holds an advisory lock for its whole life, so only one service runs per
database; a second one exits at once. When the app asks to stop, or Ctrl+C is
pressed in its window, it stops gracefully: the crawls in flight are stored and
jobs already at Google are collected by the next start. When its own code
changes on disk (``update.bat``) and has settled (the same new fingerprint at
two heartbeats in a row, so never in the middle of ``git reset --hard``), it
stops the same way, reports ``restarting`` and starts a fresh copy of itself,
so new code takes over without anyone pressing anything.
"""
from __future__ import annotations

import argparse
import hashlib
import logging
import os
import socket
import subprocess
import sys
import threading
from collections.abc import Callable
from dataclasses import asdict, dataclass
from datetime import datetime, timezone
from logging.handlers import RotatingFileHandler
from pathlib import Path

from config_manager import ConfigError, ReadOnlyConfig, default_config_path
from database.wz import WzStore

logger = logging.getLogger(__name__)

APP_DIR = Path(__file__).resolve().parents[2]
#: Title of the service's console window.
SERVICE_TITLE = "WZ-Analyse"
#: Seconds between two heartbeats (and checks for a stop or new code).
HEARTBEAT_SECONDS = 15
#: Log file, relative to the app directory.
LOG_PATH = "logs/wz_service.txt"
#: Code the service runs: a change to any of these files restarts it.
WATCHED_TREES = ("enrichment", "database", "shared")
WATCHED_DIRS = ("prompts", "data/wz2025")
WATCHED_FILES = ("config_manager.py",)
_WATCHED_SUFFIXES = (".py", ".txt", ".json", ".jsonl", ".npz")
#: Budget left below which a request counts as spent.
_BUDGET_EPSILON = 0.01
#: SW_SHOWMINNOACTIVE: the console starts minimised without taking focus.
_SW_SHOWMINNOACTIVE = 7

#: ``wz_service.last_error`` reasons the app shows translated (English here,
#: for the log and the command line; ``ui/widgets/wz_pipeline_group.py``
#: maps them to i18n keys). Any other reason is shown as it is.
REASON_REQUEST_BUDGET_SPENT = "the budget of this request is spent"
REASON_BUDGET_SPENT = "the budget is spent: raise it and start again"
REASON_JOBS_HELD = ("{n} job(s) finished at Google but are not collected (held, or "
                    "their results do not download): see 'batch status' and "
                    "'batch recollect'")
REASON_CRAWL_INTERRUPTED = "crawl: interrupted"


class ServiceNeedsSource(RuntimeError):
    """The app runs as a frozen build, which has no Python to start the service."""


# =========================================================================
# Helpers shared with the app
# =========================================================================

def code_fingerprint(app_dir: Path = APP_DIR) -> str:
    """A hash over the name, size and modification time of the service's code.

    Args:
        app_dir: The app directory.

    Returns:
        Hex digest; it changes when ``update.bat`` (or an editor) changes a
        watched file.
    """
    paths = [app_dir / name for name in WATCHED_FILES]
    for tree in WATCHED_TREES:
        paths.extend(p for p in (app_dir / tree).rglob("*")
                     if "__pycache__" not in p.parts)
    for folder in WATCHED_DIRS:
        paths.extend((app_dir / folder).glob("*"))
    digest = hashlib.sha256()
    for path in sorted(p for p in paths if p.suffix in _WATCHED_SUFFIXES):
        try:
            stat = path.stat()
        except OSError:
            continue
        digest.update(f"{path.relative_to(app_dir)}|{stat.st_size}|"
                      f"{stat.st_mtime_ns}\n".encode())
    return digest.hexdigest()


def selection_to_json(selection) -> dict:
    """A ``WZSelection`` as JSON-ready values."""
    return {key: list(value) if isinstance(value, tuple) else value
            for key, value in asdict(selection).items()}


def selection_from_json(data: dict):
    """The ``WZSelection`` stored by :func:`selection_to_json`.

    Raises:
        ValueError: An unknown scope.
    """
    from enrichment.wz_classifier.selection import WZSelection

    values = {key: tuple(value) if isinstance(value, list) else value
              for key, value in (data or {}).items()}
    return WZSelection(**values)


def launch(app_dir: Path = APP_DIR, config_path: Path | None = None) -> int:
    """Start the service in a minimised console window of its own.

    Args:
        app_dir: The app directory (working directory of the process).
        config_path: The app's ``config.json``; the default one when omitted.

    Returns:
        The new process id.

    Raises:
        ServiceNeedsSource: The app runs as a frozen build, which has no
            Python to start the service with.
    """
    if getattr(sys, "frozen", False):
        raise ServiceNeedsSource("the WZ analysis needs the app run from source "
                                 "(start.bat / python main.py)")
    args = [sys.executable, "-m", "enrichment.wz_classifier.service"]
    if config_path is not None:
        args += ["--config", str(config_path)]
    kwargs: dict = {"cwd": str(app_dir)}
    if os.name == "nt":
        startup = subprocess.STARTUPINFO()
        startup.dwFlags |= subprocess.STARTF_USESHOWWINDOW
        startup.wShowWindow = _SW_SHOWMINNOACTIVE
        kwargs.update(creationflags=subprocess.CREATE_NEW_CONSOLE,
                      startupinfo=startup)
    else:
        kwargs["start_new_session"] = True
    return subprocess.Popen(args, **kwargs).pid


# =========================================================================
# The service
# =========================================================================

class _Progress:
    """The pipeline's latest counters, written by its thread, read by the watcher."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._snapshot: dict = {}

    def update(self, event: dict) -> None:
        """Keep a pipeline tick's counters or the crawl's progress."""
        with self._lock:
            if "pipeline" in event:
                self._snapshot = {**self._snapshot, **event["pipeline"]}
            elif event.get("stage") == "crawl":
                self._snapshot = {**self._snapshot, "crawl_done": event.get("done"),
                                  "crawl_total": event.get("total")}

    def read(self) -> dict:
        """A copy of the latest counters."""
        with self._lock:
            return dict(self._snapshot)


@dataclass(frozen=True)
class _Base:
    """What earlier processes of the same request spent and filled."""

    spent_usd: float
    companies_updated: int

    def totals(self, snapshot: dict) -> dict:
        """The request's totals after *snapshot* of this process."""
        return {"spent_usd": round(self.spent_usd + float(snapshot.get("spent_usd") or 0), 5),
                "companies_updated": self.companies_updated
                + int(snapshot.get("companies_updated") or 0)}


def _run_pipeline(config, db, selection, budget_usd: float, profile: str | None,
                  stop: threading.Event, progress: Callable, host: str):
    """Build the run from the app's settings and run it (the default runner)."""
    from enrichment.wz_classifier.batch import load_resources, make_keys
    from enrichment.wz_classifier.pipeline import (
        app_contacts_settings,
        app_judge_settings,
        app_pipeline_options,
        run_pipeline,
    )

    settings = app_judge_settings(config, profile=profile)
    options = app_pipeline_options(config, selection, budget_usd)
    contacts = app_contacts_settings(config) if options.contacts else None
    logger.info("WZ 2025: %s; %s; budget left $%.2f", settings.describe(),
                selection.describe(), budget_usd)
    return run_pipeline(db, settings, load_resources(profile=settings.profile),
                        make_keys(config), options, contacts_settings=contacts,
                        stop_event=stop, progress=progress, host=host)


def _still_asked_to_run(watch) -> bool:
    """Whether the app still wants the request to run (it may have asked to stop)."""
    row = watch.get_wz_service()
    return bool(row) and row.get("desired") == "run"


def _disconnect(db) -> None:
    """Close a connection, logging a failure."""
    if db is None:
        return
    try:
        db.disconnect()
    except Exception as exc:  # noqa: BLE001 - closing only
        logger.warning(f"WZ service: closing a connection: {exc}")


class Service:
    """One service process: serve the app's request until it ends or stops.

    Args:
        config: The app's configuration, read only (``ReadOnlyConfig``).
        config_path: Its file, handed on to a restarted copy.
        open_db: Opens a connected ``Database``.
        run: Runs the pipeline (:func:`_run_pipeline`'s signature).
        launch_fn: Starts a fresh copy (:func:`launch`'s signature).
        fingerprint: Fingerprints the code (:func:`code_fingerprint`).
        heartbeat: Seconds between two heartbeats.
        app_dir: The app directory.
    """

    def __init__(self, config, config_path: Path | None, open_db: Callable,
                 run: Callable = _run_pipeline, launch_fn: Callable = launch,
                 fingerprint: Callable = code_fingerprint,
                 heartbeat: float = HEARTBEAT_SECONDS, app_dir: Path = APP_DIR) -> None:
        self.config = config
        self.config_path = config_path
        self._open_db = open_db
        self._run = run
        self._launch = launch_fn
        self._fingerprint = fingerprint
        self._heartbeat = heartbeat
        self.app_dir = app_dir
        self.host = socket.gethostname()
        self._done = threading.Event()

    def run(self) -> int:
        """Serve the request, then restart if the code changed.

        Returns:
            0 when the request finished, stopped or there was nothing to do;
            1 when it failed.
        """
        restart = False
        code = 0
        watch_db = self._open_db()
        watch = WzStore(watch_db)
        try:
            if not watch.try_lock_wz_service():
                logger.info("another WZ service is running; this one exits")
                return 0
            row = watch.get_wz_service()
            if not row or row["desired"] != "run":
                logger.info("nothing to do: the app has not asked for a run")
                if row and row.get("state") == "restarting":
                    # The app asked to stop while the previous copy restarted.
                    watch.report_wz_service(state="stopped")
                return 0
            code, restart = self._serve(watch, row)
        finally:
            _disconnect(watch_db)
        if restart:
            pid = self._launch(self.app_dir, self.config_path)
            logger.info("the code changed: a fresh service took over (pid %s)", pid)
        return code

    def _serve(self, watch, row: dict) -> tuple[int, bool]:
        """Run the pipeline for *row* with a watcher beside it."""
        base = _Base(float(row.get("spent_usd") or 0), int(row.get("companies_updated") or 0))
        budget_left = float(row.get("budget_usd") or 0) - base.spent_usd
        if budget_left < _BUDGET_EPSILON:
            watch.report_wz_service(state="stopped",
                                    last_error=REASON_REQUEST_BUDGET_SPENT)
            watch.set_wz_service_desired("stop")
            return 0, False
        watch.report_wz_service(
            state="starting", pid=os.getpid(), host=self.host,
            started_at=datetime.now(timezone.utc), last_error=None, snapshot=None)
        stop, restart, progress = threading.Event(), threading.Event(), _Progress()
        watcher = threading.Thread(target=self._watch, name="wz-service-watch",
                                   args=(watch, stop, restart, progress, base),
                                   daemon=True)
        watcher.start()
        summary, error = self._pipeline(row, budget_left, stop, progress)
        self._done.set()
        watcher.join()
        return self._finish(watch, summary, error, base, row, restart)

    def _pipeline(self, row: dict, budget_left: float, stop: threading.Event,
                  progress: _Progress) -> tuple[object | None, str | None]:
        """Open the work connection and run; return the summary or an error.

        A database whose WZ schema is older than this code is refused with
        :data:`SCHEMA_OUTDATED` as the reason the app shows; nothing runs.
        """
        from enrichment.wz_classifier.batch import SCHEMA_OUTDATED, _StopOnInterrupt

        db = None
        try:
            selection = selection_from_json(row.get("selection") or {})
            db = self._open_db()
            if not WzStore(db).wz_tables_exist(with_added_columns=True):
                logger.error("the WZ analysis cannot run: %s", SCHEMA_OUTDATED)
                return None, SCHEMA_OUTDATED
            with _StopOnInterrupt(stop):
                return self._run(self.config, db, selection, budget_left,
                                 row.get("judge_profile"), stop, progress.update,
                                 self.host), None
        except Exception as exc:  # noqa: BLE001 - reported to the app, logged
            logger.exception("the WZ analysis failed")
            return None, f"{type(exc).__name__}: {exc}"
        finally:
            _disconnect(db)

    def _watch(self, watch, stop: threading.Event, restart: threading.Event,
               progress: _Progress, base: _Base) -> None:
        """Heartbeat, counters, the app's stop and a code change, until done."""
        fingerprint = self._fingerprint(self.app_dir)
        pending: str | None = None
        while not self._done.wait(self._heartbeat):
            try:
                snapshot = progress.read()
                state = ("restarting" if restart.is_set()
                         else "stopping" if stop.is_set() else "running")
                watch.report_wz_service(state=state, snapshot=snapshot,
                                        **base.totals(snapshot))
                row = watch.get_wz_service()
                if row and row.get("desired") == "stop" and not stop.is_set():
                    logger.info("the app asked to stop: finishing the current step")
                    stop.set()
                if restart.is_set():
                    continue
                settled, pending = self._code_settled(fingerprint, pending)
                if settled:
                    logger.info("the code changed on disk and settled: stopping to restart")
                    restart.set()
                    stop.set()
                    watch.report_wz_service(state="restarting")
            except Exception:  # noqa: BLE001 - the next heartbeat retries
                logger.exception("WZ service: heartbeat failed")

    def _code_settled(self, running: str, pending: str | None) -> tuple[bool, str | None]:
        """Whether new code on disk has settled, so a restart is safe now.

        ``update.bat`` rewrites the tree file by file (``git reset --hard``);
        restarting at the first changed fingerprint could start the new copy
        on half-written code. So the new fingerprint must be the same at two
        heartbeats in a row.

        Args:
            running: The fingerprint of the code this process runs.
            pending: The changed fingerprint seen at the last heartbeat.

        Returns:
            ``(restart now, the changed fingerprint to compare next time)``.
        """
        current = self._fingerprint(self.app_dir)
        if current == running:
            return False, None
        if current == pending:
            return True, current
        logger.info("the code is changing on disk: waiting for it to settle")
        return False, current

    def _finish(self, watch, summary, error: str | None, base: _Base,
                row: dict, restart: threading.Event) -> tuple[int, bool]:
        """Report how the request ended; decide on a restart."""
        snapshot = summary.snapshot() if summary is not None else {}
        totals = base.totals(snapshot)
        status = summary.status if summary is not None else "failed"
        reason = error if summary is None else summary.reason
        # Spent, or too little left for the next request (the pipeline then
        # stops with "the budget is spent"): resuming would not get further.
        budget_spent = (totals["spent_usd"] >= float(row.get("budget_usd") or 0) - _BUDGET_EPSILON
                        or "budget" in str(reason or ""))
        if status == "completed":
            state, last_error, desired = "finished", None, "stop"
        elif status == "stopped":
            state = "stopped"
            last_error = None if reason in (None, "", "interrupted") else reason
            desired = "stop" if budget_spent else None
        else:
            state, last_error, desired = "failed", reason or status, None
        restarting = (restart.is_set() and state == "stopped" and not desired
                      and _still_asked_to_run(watch))
        if restarting:
            # Not a final state: with a fresh heartbeat the app sees the
            # request alive and does not offer to resume it meanwhile.
            state, last_error = "restarting", None
        watch.report_wz_service(state=state, last_error=last_error,
                                snapshot=snapshot or None, **totals)
        if desired:
            watch.set_wz_service_desired(desired)
        logger.info("WZ analysis %s%s", state, f": {last_error}" if last_error else "")
        return (1 if state == "failed" else 0), restarting


# =========================================================================
# Command line
# =========================================================================

def _setup_logging(app_dir: Path) -> None:
    """Log to the console and to :data:`LOG_PATH` (rotated)."""
    path = app_dir / LOG_PATH
    path.parent.mkdir(parents=True, exist_ok=True)
    formatter = logging.Formatter("%(asctime)s %(levelname)s %(message)s",
                                  datefmt="%Y-%m-%d %H:%M:%S")
    file_handler = RotatingFileHandler(path, maxBytes=5_000_000, backupCount=3,
                                       encoding="utf-8")
    console = logging.StreamHandler()
    root = logging.getLogger()
    root.setLevel(logging.INFO)
    for handler in (file_handler, console):
        handler.setFormatter(formatter)
        root.addHandler(handler)
    for noisy in ("httpx", "google_genai"):
        logging.getLogger(noisy).setLevel(logging.WARNING)


def _set_console_title() -> None:
    """Name the console window so it is easy to find in the taskbar."""
    if os.name == "nt":
        try:
            import ctypes

            ctypes.windll.kernel32.SetConsoleTitleW(SERVICE_TITLE)
        except Exception:  # noqa: BLE001 - cosmetic only
            pass


def main(argv: list[str] | None = None) -> int:
    """Run the service with the app's configuration.

    Args:
        argv: Arguments; ``sys.argv[1:]`` when omitted.

    Returns:
        The process exit code.
    """
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--config", type=Path, default=None,
                        help="the app's config.json (default: the app's own)")
    args = parser.parse_args(argv)
    sys.stdout.reconfigure(errors="backslashreplace")
    _setup_logging(APP_DIR)
    _set_console_title()
    from enrichment.wz_classifier.batch import open_database

    path = args.config or default_config_path()
    try:
        config = ReadOnlyConfig(path)
    except ConfigError as exc:
        raise SystemExit(str(exc)) from None
    logger.info("%s started (pid %s, config %s)", SERVICE_TITLE, os.getpid(), path)
    # Not refused at the door: the service reports an outdated schema to the
    # app as the request's reason (Service._pipeline) instead of exiting.
    service = Service(config, path,
                      open_db=lambda: open_database(config, refuse_outdated=False))
    return service.run()


if __name__ == "__main__":
    raise SystemExit(main())

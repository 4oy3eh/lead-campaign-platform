"""The app's side of the WZ analysis service.

The analysis runs as a process of its own
(:mod:`enrichment.wz_classifier.service`); app and service talk through the
one-row table ``wz_service``. This module starts and stops the service, reads
its state off the GUI thread and holds the pure decisions the app makes on
that state: is it alive, should the app offer to resume it, should it reload
its campaign data.
"""
from __future__ import annotations

import logging
from collections.abc import Callable

from database.wz import WzStore
from enrichment.wz_classifier.service import APP_DIR, launch, selection_to_json

logger = logging.getLogger(__name__)

#: A heartbeat older than this means the service is gone (it beats every 15 s).
STALE_HEARTBEAT_S = 120
#: States a service reports as its last word: its process is ending.
FINAL_STATES = ("stopped", "finished", "failed")


class WZServiceBusy(RuntimeError):
    """A service still runs another request; it has to be stopped first."""


def service_alive(service: dict | None) -> bool:
    """Whether a service process is running now.

    Args:
        service: A ``get_wz_service`` row, or None.

    Returns:
        True when a process holds the service lock, or beat recently and has
        not reported its end.
    """
    if not service:
        return False
    if service.get("alive"):
        return True
    age = service.get("heartbeat_age_s")
    ended = service.get("state") in FINAL_STATES
    return not ended and age is not None and age < STALE_HEARTBEAT_S


def display_state(service: dict | None) -> str:
    """The state the UI shows for a service row.

    A request that should run (``desired = run``) while no process runs it is
    ``interrupted``, whatever the last process reported (a Ctrl+C reports
    ``stopped``, a restart that never came back ``restarting``): it is what
    the app offers to resume. ``failed`` stays ``failed`` (with its error).

    Args:
        service: A ``get_wz_service`` row, or None.

    Returns:
        A ``wz_service.state`` value or ``interrupted``.
    """
    state = (service or {}).get("state") or "idle"
    if service_alive(service) or state in ("idle", "finished", "failed"):
        return state
    if state == "stopped" and (service or {}).get("desired") != "run":
        return state
    return "interrupted"


def offer_resume(service: dict | None) -> bool:
    """Whether the app should offer to continue an interrupted analysis.

    Args:
        service: A ``get_wz_service`` row, or None.

    Returns:
        True when the analysis was asked to run and no process runs it (the
        PC restarted, the console was closed, the service failed).
    """
    return bool(service) and service.get("desired") == "run" and not service_alive(service)


def unfinished_request(service: dict | None) -> bool:
    """Whether the last request ended before it was done, and no process runs it.

    Start then must not silently begin a new request (whose budget starts
    again from zero): the user chooses to continue it or to start anew.

    Args:
        service: A ``get_wz_service`` row, or None.

    Returns:
        True when the row holds a request that is stopped, failed or
        interrupted (not finished, not idle) and no service runs.
    """
    if not service or service_alive(service):
        return False
    return service.get("state") not in (None, "idle", "finished")


def budget_left(service: dict | None) -> float:
    """Dollars the current request may still spend (never below zero)."""
    service = service or {}
    return max(0.0, float(service.get("budget_usd") or 0) - float(service.get("spent_usd") or 0))


def should_refresh(new_companies: int, minutes_since: float, busy: bool,
                   after_companies: int, every_minutes: float) -> bool:
    """Whether to reload the campaign data the analysis has been filling.

    The campaign filter works from a snapshot of ``companies``; the analysis
    fills CEO, e-mail and address into it for weeks. A reload reads the
    whole table, so it waits for enough new companies, or for enough time
    with at least one.

    Args:
        new_companies: Companies the analysis filled since the last reload.
        minutes_since: Minutes since the last reload.
        busy: A reload or a modal dialog is in progress; try again later.
        after_companies: Reload once this many companies are new.
        every_minutes: Reload after this long when any company is new.

    Returns:
        True when the app should reload now.
    """
    if busy or new_companies <= 0:
        return False
    return new_companies >= after_companies or minutes_since >= every_minutes


def analysed_sites(service: dict | None) -> int | None:
    """Websites the running analysis has given a verdict (coded + refused).

    Args:
        service: A ``get_wz_service`` row, or None.

    Returns:
        The count from the service's progress snapshot, or None when the row
        has no snapshot yet.
    """
    snapshot = (service or {}).get("snapshot")
    if not isinstance(snapshot, dict):
        return None
    return int(snapshot.get("coded") or 0) + int(snapshot.get("refused") or 0)


def should_reload_wz_codes(analysed: int | None, analysed_at_load: int | None,
                           minutes_since: float, busy: bool,
                           every_minutes: float) -> bool:
    """Whether to re-read the WZ codes snapshot (tree counts + campaign filter).

    A full read costs seconds of database work, so it waits until the analysis
    has produced new verdicts and ``every_minutes`` have passed since the last
    read.

    Args:
        analysed: Verdicts the service reports now (:func:`analysed_sites`).
        analysed_at_load: The same figure when the snapshot was read.
        minutes_since: Minutes since the snapshot was read.
        busy: A load or a modal dialog is in progress; try again later.
        every_minutes: Minimum minutes between reads (``wz.codes_refresh_minutes``).

    Returns:
        True when the app should read the WZ codes again now.
    """
    if busy or analysed is None or analysed_at_load is None:
        return False
    return analysed != analysed_at_load and minutes_since >= every_minutes


def read_service(shared_db) -> dict | None:
    """The service row, read on a connection of the calling thread's own.

    Meant for a background thread (``AsyncRunner``): psycopg2 connections must
    not cross threads, so a failed private connection reads nothing rather
    than falling back to the shared one.

    Args:
        shared_db: The app's ``Database``, or None before one is set.

    Returns:
        The row, or None (no table yet, no connection).
    """
    from workers.worker_base import OwnConnectionError, WorkerBase

    if shared_db is None:
        return None
    try:
        own = WorkerBase.open_own_db(shared_db)
    except OwnConnectionError as exc:
        logger.warning(f"WZ service state not read, no own DB connection: {exc}")
        return None
    try:
        return WzStore(own).get_wz_service()
    except Exception as exc:  # noqa: BLE001 - shown as "unknown", retried
        logger.warning(f"Could not read the WZ service state: {exc}")
        return None
    finally:
        own.disconnect()


class WZServiceController:
    """Start, stop and resume the WZ analysis service.

    Runs on the GUI thread with the app's connection: every call is one short
    statement.

    Args:
        db_manager: The app's ``Database``.
        launcher: Starts the service process (:func:`launch`'s signature).
    """

    def __init__(self, db_manager, launcher: Callable = launch) -> None:
        self._wz = WzStore(db_manager)
        self._launch = launcher

    def set_db(self, db_manager) -> None:
        """Use a new database."""
        self._wz = WzStore(db_manager)

    def start(self, selection, budget_usd: float, profile: str) -> int | None:
        """Ask for a new analysis and start the service.

        Args:
            selection: ``WZSelection``.
            budget_usd: Budget of the whole request, across restarts.
            profile: Judge profile.

        Returns:
            The new process id, or None when a service already runs.

        Raises:
            WZServiceBusy: A service still runs another request.
            ServiceNeedsSource: The app runs as a frozen build.
        """
        if service_alive(self._wz.get_wz_service()):
            raise WZServiceBusy("the WZ analysis is still running: stop it first")
        self._wz.request_wz_service(selection_to_json(selection), budget_usd, profile)
        return self._launch(APP_DIR, None)

    def resume(self) -> int | None:
        """Continue the current request where it stopped.

        Returns:
            The new process id, or None when a service already runs.
        """
        self._wz.set_wz_service_desired("run")
        if service_alive(self._wz.get_wz_service()):
            return None
        return self._launch(APP_DIR, None)

    def stop(self) -> None:
        """Ask the service to stop after its current step."""
        self._wz.set_wz_service_desired("stop")

    def last_run_key(self, service: dict | None) -> str | None:
        """The classifier identity (``config_key``) of the last analysis.

        Args:
            service: A ``get_wz_service`` row, or None.

        Returns:
            The ``config_key`` of the run the service last worked on (from its
            progress snapshot), or None when there was none.
        """
        snapshot = (service or {}).get("snapshot")
        run_id = snapshot.get("run_id") if isinstance(snapshot, dict) else None
        if run_id is None:
            return None
        return next((run.get("config_key") for run in self._wz.list_wz_runs()
                     if run["id"] == run_id), None)

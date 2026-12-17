"""The main window re-reads the sent history off the GUI thread.

After every send the main window asks its ``SentHistoryRefresher``, which
reads on a pool thread with a connection of its own; the engine's counts
follow when the read is applied, and a Load (email, discovery batch, group
review) asked for meanwhile waits for it. A stand-in window (``MagicMock``)
carries only what the slots read.
"""

from __future__ import annotations

import ast
from pathlib import Path
from unittest.mock import MagicMock

import pytest

pytest.importorskip("PyQt6.QtWidgets")

from ui.main_window import MainWindow  # noqa: E402 - after the importorskip

UI_DIR = Path(__file__).resolve().parent.parent / "ui"
ENGINE_HISTORY_CALLS = {"reload_sent_history", "read_sent_history", "apply_sent_history"}


@pytest.fixture()
def host() -> MagicMock:
    """A stand-in MainWindow whose active profile is ``p1``."""
    window = MagicMock()
    window._get_active_profile_id.return_value = "p1"
    window.campaign_registry.get_session.return_value = None
    window._engine_loader.is_loading.return_value = False
    window._request_sent_history = lambda: MainWindow._request_sent_history(window)
    return window


def test_no_ui_file_reads_or_applies_the_sent_history_itself() -> None:
    """Only the refresher (workers/) calls the engine's history methods."""
    calls = []
    for path in sorted(UI_DIR.rglob("*.py")):
        tree = ast.parse(path.read_text(encoding="utf-8-sig"))
        calls += [f"{path.name}:{node.lineno}" for node in ast.walk(tree)
                  if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute)
                  and node.func.attr in ENGINE_HISTORY_CALLS]
    assert calls == []


@pytest.mark.parametrize("finish", [
    lambda host: MainWindow._on_email_finished_for(host, "p1", {}),
    lambda host: MainWindow._on_forms_send_finished_for(host, "p1"),
    lambda host: MainWindow._refresh_after_release(host),
])
def test_a_send_or_release_asks_for_a_read_and_queries_nothing(host, finish) -> None:
    finish(host)

    host._sent_history.request.assert_called_once_with()
    assert host._filter_engine.mock_calls == []
    host._show_busy.assert_called()


def test_another_profiles_send_reads_nothing(host) -> None:
    MainWindow._on_email_finished_for(host, "p2", {})
    host._sent_history.request.assert_not_called()


def test_the_counts_follow_when_the_history_is_applied(host) -> None:
    MainWindow._on_sent_history_applied(host)

    host.sending_tab._filter_widget.set_engine.assert_called_once_with(host._filter_engine)
    host.contact_forms_tab._filter_widget.set_engine.assert_called_once_with(
        host._filter_engine)


def test_the_busy_bar_goes_when_nothing_is_pending(host) -> None:
    MainWindow._on_sent_history_idle(host)
    host._hide_busy.assert_called_once()


def test_the_busy_bar_of_a_full_load_stays(host) -> None:
    host._engine_loader.is_loading.return_value = True
    MainWindow._on_sent_history_idle(host)
    host._hide_busy.assert_not_called()


def test_a_failed_read_reloads_the_whole_engine(host) -> None:
    """The engine must not keep the history from before the send unnoticed."""
    MainWindow._on_sent_history_failed(host, "connection refused")
    host._propagate_db_to_filters.assert_called_once()


@pytest.mark.parametrize("load", [
    lambda host: MainWindow.on_email_load_requested(host, 10, {"x": 1}),
    lambda host: MainWindow.on_discovery_companies_loaded(host, [3, 4]),
    lambda host: MainWindow._on_review_groups(host, "widget"),
])
def test_a_load_waits_while_a_read_is_pending(host, load) -> None:
    host._sent_history.when_fresh.return_value = True

    load(host)

    assert host._filter_engine.mock_calls == []
    host.campaign_controller.get_companies_by_ids.assert_not_called()
    host._sent_history.when_fresh.assert_called_once()


def test_the_waiting_load_runs_with_its_arguments(host) -> None:
    host._sent_history.when_fresh.return_value = True
    MainWindow.on_email_load_requested(host, 10, {"x": 1})

    kind, action = host._sent_history.when_fresh.call_args.args
    assert kind == "email_load"
    action()
    host.on_email_load_requested.assert_called_once_with(10, {"x": 1})


def test_a_full_load_that_saw_every_send_ends_the_wait(host) -> None:
    host._sent_history.requests = 3
    host._engine_load_requests = 3
    MainWindow._on_engine_loaded(host)

    host._sent_history.release.assert_called_once()
    host._sent_history.request.assert_not_called()


def test_a_send_during_a_full_load_is_read_again(host) -> None:
    """The load may have read the history before the send was recorded."""
    host._sent_history.requests = 4
    host._engine_load_requests = 3
    MainWindow._on_engine_loaded(host)

    host._sent_history.request.assert_called_once_with()
    host._sent_history.release.assert_not_called()


def test_a_failed_full_load_ends_the_wait(host) -> None:
    """The engine is then not loaded, and Load says so as before."""
    MainWindow._on_engine_load_failed(host, "boom")

    host._hide_busy.assert_called_once()
    host._sent_history.release.assert_called_once()


def test_a_failing_full_reload_still_ends_the_wait(host, caplog) -> None:
    """Otherwise the held Loads and the busy bar would stay for good."""
    host._propagate_db_to_filters.side_effect = RuntimeError("wz tab broke")
    with caplog.at_level("ERROR"):
        MainWindow._on_sent_history_failed(host, "connection refused")

    host._sent_history.release.assert_called_once()
    assert "wz tab broke" in caplog.text


def test_a_reload_that_raised_after_starting_its_load_keeps_the_wait(host, caplog) -> None:
    """Regression: the started load ends the wait when it lands, not before.

    Released early, a held Load would run on the snapshot from before the send.
    """
    host._propagate_db_to_filters.side_effect = RuntimeError("wz tab broke")
    host._engine_loader.is_loading.return_value = True
    with caplog.at_level("ERROR"):
        MainWindow._on_sent_history_failed(host, "connection refused")

    host._sent_history.release.assert_not_called()
    assert "wz tab broke" in caplog.text


def test_a_reload_that_raised_before_creating_a_loader_ends_the_wait(host) -> None:
    host._propagate_db_to_filters.side_effect = RuntimeError("no profile")
    host._engine_loader = None
    MainWindow._on_sent_history_failed(host, "connection refused")

    host._sent_history.release.assert_called_once()

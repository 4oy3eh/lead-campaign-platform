"""StatsController's Profile Manager counters, and the dialog's dash.

``ProfileManagerDialog`` reads the three ``*_counts_by_profile`` through
the controller. The controller adds nothing: the result comes back
as the repository returned it and a failure reaches the dialog, which still
renders its counters as "—" (the dialog opens either way). No PostgreSQL:
fakes play the repository and the controller.
"""

from __future__ import annotations

import os

import pytest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

QtWidgets = pytest.importorskip("PyQt6.QtWidgets")

from controllers.stats_controller import StatsController  # noqa: E402

_APP = QtWidgets.QApplication.instance() or QtWidgets.QApplication([])

COUNTERS = (
    "get_sent_counts_by_profile",
    "get_reply_counts_by_profile",
    "get_scheduled_counts_by_profile",
)


class _FakeStatsRepo:
    """Records each call and answers with a fixed result or raises."""

    def __init__(self, result: object = None, error: Exception | None = None) -> None:
        self.calls: list[tuple[str, tuple, dict]] = []
        self._result = result
        self._error = error

    def __getattr__(self, name: str):
        def method(*args: object, **kwargs: object) -> object:
            self.calls.append((name, args, kwargs))
            if self._error is not None:
                raise self._error
            return self._result

        return method


class _FakeDB:
    def __init__(self, repo: _FakeStatsRepo) -> None:
        self.stats = repo


@pytest.mark.parametrize("method", COUNTERS)
def test_counter_delegates_and_returns(method: str) -> None:
    result = {"p_1": 4}
    repo = _FakeStatsRepo(result=result)
    controller = StatsController(_FakeDB(repo), config={})
    assert getattr(controller, method)() is result
    assert repo.calls == [(method, (), {})]


@pytest.mark.parametrize("method", COUNTERS)
def test_counter_failure_reaches_the_caller(method: str) -> None:
    repo = _FakeStatsRepo(error=RuntimeError("connection lost"))
    controller = StatsController(_FakeDB(repo), config={})
    with pytest.raises(RuntimeError, match="connection lost"):
        getattr(controller, method)()


class _RaisingStats:
    """A stats controller whose counters all fail; records what was asked."""

    def __init__(self) -> None:
        self.asked: list[str] = []

    def __getattr__(self, name: str):
        def method(*args: object, **kwargs: object) -> object:
            self.asked.append(name)
            raise RuntimeError("connection lost")

        return method


def test_dialog_shows_a_dash_when_the_counters_fail(tmp_path, monkeypatch) -> None:
    import shared.paths as paths
    import shared.profile_manager as pm_mod
    import workers.template_loader as tl_mod
    import config_manager as cm

    for module in (paths, pm_mod, tl_mod):
        monkeypatch.setattr(module, "get_app_data_dir", lambda: tmp_path)
    config = cm.ConfigManager(config_file=str(tmp_path / "config.json"))
    manager = pm_mod.ProfileManager(
        config, tl_mod.TemplateLoader(), store=pm_mod.ProfileStore(tmp_path / "profiles")
    )
    manager.create_profile("Firma A")

    from ui.dialogs.profile_manager_dialog import (
        _COL_NAME,
        _COL_QUEUED,
        _COL_SENT,
        ProfileManagerDialog,
    )

    stats = _RaisingStats()
    dialog = ProfileManagerDialog(manager, stats=stats)
    assert stats.asked, "the dialog never asked the controller for its counters"
    rows = [
        row for row in range(dialog.table.rowCount())
        if dialog.table.item(row, _COL_NAME).text() == "Firma A"
    ]
    assert len(rows) == 1
    assert dialog.table.item(rows[0], _COL_SENT).text() == "—"
    assert dialog.table.item(rows[0], _COL_QUEUED).text() == "—"

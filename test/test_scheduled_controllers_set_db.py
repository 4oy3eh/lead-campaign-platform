"""The scheduled-campaign and followup controllers swap their database.

``MainWindow.on_database_reconnect`` calls ``set_db`` on both controllers
instead of writing their private ``_db``. After the
swap every read goes to the new database and none to the old one. No
PostgreSQL: fakes play the repositories.
"""

from __future__ import annotations

from controllers.scheduled_campaign_controller import ScheduledCampaignController
from controllers.scheduled_followup_controller import ScheduledFollowupController


class _FakeRepo:
    """Answers every call with a fixed result and records the calls."""

    def __init__(self, result: object) -> None:
        self.calls: list[str] = []
        self._result = result

    def __getattr__(self, name: str):
        def method(*args: object, **kwargs: object) -> object:
            self.calls.append(name)
            return self._result

        return method


class _FakeDB:
    def __init__(self, result: object) -> None:
        self.scheduled = _FakeRepo(result)
        self.followups = _FakeRepo(result)


def test_scheduled_campaign_controller_set_db() -> None:
    old, new = _FakeDB([{"id": 1}]), _FakeDB([{"id": 2}])
    controller = ScheduledCampaignController(old)
    controller.set_db(new)
    assert controller.get_all() == [{"id": 2}]
    assert old.scheduled.calls == []
    assert new.scheduled.calls == ["get_scheduled_campaigns"]


def test_scheduled_followup_controller_set_db() -> None:
    old, new = _FakeDB([{"id": 1}]), _FakeDB([{"id": 2}])
    controller = ScheduledFollowupController(old)
    controller.set_db(new)
    assert controller.get_all() == [{"id": 2}]
    assert old.followups.calls == []
    assert new.followups.calls == ["get_scheduled_followups"]

"""CampaignController's pass-throughs for the UI's sending and forms reads.

main_window, the contact forms tab and the tracking tab read through these
calls. The controller adds nothing: the arguments
reach the repository as given, the result comes back as returned, and a
failure reaches the UI caller, whose own error handling stays in charge.
No PostgreSQL: a fake plays the repositories.
"""

from __future__ import annotations

import pytest

from controllers.campaign_controller import CampaignController


class _FakeRepo:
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
    """The two repositories the pass-throughs use."""

    def __init__(self, repo: _FakeRepo) -> None:
        self.sending = repo
        self.forms = repo


def _controller(repo: _FakeRepo) -> CampaignController:
    return CampaignController(_FakeDB(repo), config={})


def test_count_failed_companies_delegates_and_returns() -> None:
    repo = _FakeRepo(result=3)
    assert _controller(repo).count_failed_companies([1, 2], profile_name="p-1") == 3
    assert repo.calls == [("count_failed_companies", ([1, 2],), {"profile_name": "p-1"})]


def test_get_companies_for_forms_fast_delegates_and_returns() -> None:
    rows = [{"id": 7}]
    repo = _FakeRepo(result=rows)
    controller = _controller(repo)
    assert controller.get_companies_for_forms_fast(
        profile_name="p-1", limit=50, test_address="t@example.com") is rows
    assert repo.calls == [("get_companies_for_forms_fast", (), {
        "profile_name": "p-1", "limit": 50, "test_address": "t@example.com"})]


def test_update_email_status_delegates() -> None:
    repo = _FakeRepo()
    _controller(repo).update_email_status(42, "in_process", profile_name="p-1")
    assert repo.calls == [
        ("update_email_status", (42, "in_process"), {"profile_name": "p-1"})
    ]


@pytest.mark.parametrize(
    ("method", "args", "kwargs"),
    [
        ("count_failed_companies", ([1],), {"profile_name": "p"}),
        ("get_companies_for_forms_fast", (), {"profile_name": "p", "limit": 5}),
        ("update_email_status", (1, "in_process"), {"profile_name": "p"}),
    ],
)
def test_a_failure_reaches_the_caller(method: str, args: tuple, kwargs: dict) -> None:
    repo = _FakeRepo(error=RuntimeError("connection lost"))
    with pytest.raises(RuntimeError, match="connection lost"):
        getattr(_controller(repo), method)(*args, **kwargs)

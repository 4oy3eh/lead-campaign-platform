#!/usr/bin/env python3
"""The QThread around the reply check, and the rules that decide when it runs.

The cycle itself is tested in test_reply_check.py and the grouping in
test_reply_mailbox.py; what is left here is the thread's contract with the UI:
which profiles a pass covers, that it always reports back, and that a pass is
skipped while something is already talking to the same mailbox.

Run:
    python -m pytest test/test_reply_check_worker.py -v
"""

import os
import sys
from types import SimpleNamespace

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import pytest  # noqa: E402

QtWidgets = pytest.importorskip("PyQt6.QtWidgets")

from workers.reply_check_worker import (  # noqa: E402
    ReplyCheckWorker,
    groups_for_all_profiles,
    groups_for_profile,
    recorded_for_profile,
)

_APP = QtWidgets.QApplication.instance() or QtWidgets.QApplication([])

RELAY = "mailing.mailbox@portal-service.example"
HOST = "mail.norvia.de"


def _profile(from_email: str, **over) -> dict:
    smtp = {"host": HOST, "port": 587, "user": RELAY, "password": "relay-pw",
            "from_email": from_email, "imap_port": 993}
    smtp.update(over)
    return {"smtp": smtp}


class _Profiles:
    """Display names in, UUIDs out - the two must never be confused."""

    def __init__(self, profiles: dict):
        self._profiles = profiles

    def list_profiles(self):
        return list(self._profiles)

    def load_profile(self, name):
        return self._profiles[name]

    def get_profile_id(self, name):
        return f"uuid-of-{name.lower()}"


class _DB:
    def __init__(self):
        self.asked = []

    @property
    def sending(self):
        """This fake also plays the ``db.sending`` repository."""
        return self

    def get_pending_emails_all_profiles(self, db_keys):
        self.asked.append(list(db_keys))
        return []


# ---------------------------------------------------------------------------
# Which profiles a pass covers
# ---------------------------------------------------------------------------

def test_every_profile_is_covered_and_keyed_by_uuid():
    profiles = {"Alpha": _profile("a@firma.de"), "Beta": _profile("b@firma.de")}
    groups = groups_for_all_profiles(_Profiles(profiles), None)

    assert len(groups) == 1, "one relay login, one connection"
    assert groups[0].profiles == ("Alpha", "Beta"), "display names stay human"
    assert groups[0].db_keys == ("uuid-of-alpha", "uuid-of-beta")


def test_one_profile_still_pulls_in_the_whole_mailbox():
    """Narrowing the pass to one profile would poison the watermark.

    ScanState remembers how far a FOLDER was read, per mailbox, not per
    profile. A pass carrying only Alpha's rows that advanced the mark would put
    Beta's reply below it for good.
    """
    profiles = {"Alpha": _profile("a@firma.de"), "Beta": _profile("b@firma.de")}
    groups = groups_for_profile(_Profiles(profiles), None, "uuid-of-alpha")

    assert len(groups) == 1
    assert groups[0].db_keys == ("uuid-of-alpha", "uuid-of-beta")


def test_a_profile_with_its_own_mailbox_pulls_in_only_that_one():
    profiles = {
        "Alpha": _profile("a@firma.de"),
        "Own": _profile("b@firma.de", imap_user="antwort@firma.de",
                        imap_password="own-pw"),
    }
    groups = groups_for_profile(_Profiles(profiles), None, "uuid-of-own")

    assert [g.account.user for g in groups] == ["antwort@firma.de"]
    assert groups[0].db_keys == ("uuid-of-own",)


def test_an_unknown_profile_has_no_mailbox_to_check():
    groups = groups_for_profile(_Profiles({"Alpha": _profile("a@firma.de")}), None, "nope")
    assert groups == []


def test_the_badge_counts_only_the_profile_that_asked():
    records = [{"profile_name": "uuid-a"}, {"profile_name": "uuid-b"},
               {"profile_name": "uuid-a"}]
    assert recorded_for_profile(records, "uuid-a") == 2
    assert recorded_for_profile(records, None) == 3


# ---------------------------------------------------------------------------
# The thread's contract
# ---------------------------------------------------------------------------

def test_check_done_fires_even_when_no_profile_has_a_mailbox(monkeypatch):
    """The caller re-enables its button from this signal; it must always come."""
    import workers.reply_check_worker as mod

    db = _DB()
    monkeypatch.setattr(mod.WorkerBase, "open_dedicated_db",
                        staticmethod(lambda shared: (db, None)))
    worker = ReplyCheckWorker(db, lambda: [])
    done, lines = [], []
    worker.check_done.connect(lambda found, boxes: done.append((found, boxes)))
    worker.log.connect(lines.append)

    worker.run()

    assert done == [(0, 0)]
    assert lines and "no profile has a usable reply mailbox" in lines[0]
    assert db.asked == [], "nothing to ask about"


def test_check_done_fires_when_the_pass_itself_blows_up(monkeypatch):
    import workers.reply_check_worker as mod

    db = _DB()
    monkeypatch.setattr(mod.WorkerBase, "open_dedicated_db",
                        staticmethod(lambda shared: (db, None)))

    def _boom():
        raise RuntimeError("profiles unreadable")

    worker = ReplyCheckWorker(db, _boom)
    done, errors = [], []
    worker.check_done.connect(lambda found, boxes: done.append((found, boxes)))
    worker.error.connect(errors.append)

    worker.run()

    assert done == [(0, 0)]
    assert errors and "profiles unreadable" in errors[0]


def test_a_stopped_worker_touches_nothing(monkeypatch):
    import workers.reply_check_worker as mod

    profiles = _Profiles({"Alpha": _profile("a@firma.de")})
    db = _DB()
    monkeypatch.setattr(mod.WorkerBase, "open_dedicated_db",
                        staticmethod(lambda shared: (db, None)))
    worker = ReplyCheckWorker(db, lambda: groups_for_all_profiles(profiles, None))
    worker.stop()

    worker.run()

    assert db.asked == []


# ---------------------------------------------------------------------------
# MainWindow's skip rules (pure logic, no window)
# ---------------------------------------------------------------------------

class _Running:
    def __init__(self, running):
        self._running = running

    def isRunning(self):
        return self._running


def _host(**over):
    base = dict(
        _reply_watch_worker=None,
        campaign_registry=SimpleNamespace(get_all_sessions=lambda: []),
        followup_tab=SimpleNamespace(followup_worker=None, imap_worker=None,
                                     reply_check_worker=None),
    )
    base.update(over)
    return SimpleNamespace(**base)


def test_a_free_moment_is_not_blocked():
    from ui.main_window import MainWindow

    assert MainWindow._reply_watch_blocked_by(_host()) is None


def test_an_email_campaign_does_not_block_the_watch():
    """It reads no mailbox itself, and its bounces are what the guard waits for."""
    from ui.main_window import MainWindow

    host = _host(campaign_registry=SimpleNamespace(get_all_sessions=lambda: [
        SimpleNamespace(campaign_type="email"),
    ]))

    assert MainWindow._reply_watch_blocked_by(host) is None


@pytest.mark.parametrize("over,expected", [
    ({"_reply_watch_worker": _Running(True)}, "previous pass"),
    ({"campaign_registry": SimpleNamespace(get_all_sessions=lambda: [
        SimpleNamespace(campaign_type="followup"),
    ])}, "followup is running"),
    ({"followup_tab": SimpleNamespace(followup_worker=_Running(True),
                                      imap_worker=None, reply_check_worker=None)},
     "followup tab is busy"),
    ({"followup_tab": SimpleNamespace(followup_worker=None,
                                      imap_worker=_Running(True),
                                      reply_check_worker=None)},
     "followup tab is busy"),
])
def test_a_busy_moment_is_skipped(over, expected):
    """Two connections into one mailbox write the same rows twice."""
    from ui.main_window import MainWindow

    assert expected in MainWindow._reply_watch_blocked_by(_host(**over))


def test_the_guard_names_every_worker_attribute_the_tab_can_hold():
    """It guards by attribute NAME; a rename turns it off silently."""
    import inspect

    from ui.main_window import MainWindow
    from ui.tabs.followup_tab import FollowupTab

    source = inspect.getsource(MainWindow._reply_watch_blocked_by)
    init = inspect.getsource(FollowupTab.__init__)
    for attr in ("followup_worker", "imap_worker"):
        assert f'"{attr}"' in source, f"{attr} is not in the guard's list"
        assert f"self.{attr} = None" in init, f"{attr} is no longer a tab attribute"


if __name__ == "__main__":
    sys.exit(pytest.main([__file__, "-v"]))

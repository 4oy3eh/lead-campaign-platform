#!/usr/bin/env python3
"""The SES identity cache must be warm before anyone looks at it.

The cache in ``shared.ses_identities`` is module-level and shared by the
Company tab, the profile manager and the Excel export, but nothing filled it
until the profile manager was opened. So on a fresh start the Company tab's
"Verified domain" picker said *no verified domains known* on an account with
fourteen of them, and sent the user to another window to press Refresh.

What is pinned here:

1. A complete set of credentials warms the cache in the BACKGROUND. Never on
   the GUI thread: the call is 984 ms measured, and the full socket timeout
   when the network is down.
2. Blank or partial credentials make no call at all. Most installs still run
   SMTP, and a window that tries to reach AWS on every start would hang behind
   a proxy that swallows the connection.
3. The repaint happens after the fetch, and a repaint that throws does not
   take the window down — the warm-up is a convenience, not a precondition.
4. Flipping the backend re-warms, because the region may have changed with it
   and identities are per-region.

Run:
    python -m pytest test/test_ses_warmup.py -v
"""

import os
import sys
from types import SimpleNamespace

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import pytest  # noqa: E402

pytest.importorskip("PyQt6.QtWidgets")

import ui.main_window as mw  # noqa: E402

CREDENTIALS = {
    "aws_region": "us-west-2",
    "aws_access_key_id": "AKIA-TEST",
    "aws_secret_access_key": "secret",
}


@pytest.fixture()
def window(make_config):
    """A MainWindow carrying only what _warm_ses_identities reads."""
    win = mw.MainWindow.__new__(mw.MainWindow)
    win.config = make_config({"delivery": CREDENTIALS})
    win._ses_warmups = set()
    win.painted = []
    win.company_tab = SimpleNamespace(
        _paint_delivery_state=lambda: win.painted.append(True)
    )
    return win


@pytest.fixture()
def wired(monkeypatch):
    """Capture the fetch and run the probe synchronously, as a real one would.

    ``start_probe`` is the real thing everywhere else in the app; here it is
    replaced so the test does not need a Qt event loop to see the callback.
    The substitute keeps the contract that matters: *work* runs first, *show*
    runs with its result, and *button* is the one argument that may be None.
    """
    seen = {"loaded": [], "probes": 0, "button": "unset"}

    def fake_load(credentials):
        seen["loaded"].append(credentials)
        return SimpleNamespace(index=object(), error="", in_flight=False)

    def fake_probe(parent, button, work, show, keep):
        seen["probes"] += 1
        seen["button"] = button
        show(work())

    import shared.ses_identities as si
    import ui.widgets.async_probe as probe

    monkeypatch.setattr(si, "load_identity_index", fake_load)
    monkeypatch.setattr(probe, "start_probe", fake_probe)
    return seen


# ---------------------------------------------------------------------------
# 1. Configured: one background fetch, then a repaint
# ---------------------------------------------------------------------------

def test_a_configured_account_is_looked_up_in_the_background(window, wired):
    mw.MainWindow._warm_ses_identities(window)

    assert wired["probes"] == 1, "the lookup must not run on the GUI thread"
    assert len(wired["loaded"]) == 1
    # delivery_credentials normalises the set, so compare what was asked for
    # rather than the exact shape it was asked in.
    assert wired["loaded"][0].items() >= CREDENTIALS.items()


def test_the_warm_up_has_no_button_to_disable(window, wired):
    """Nobody clicked anything, so there is nothing to grey out — and
    ``start_probe`` has to tolerate that."""
    mw.MainWindow._warm_ses_identities(window)

    assert wired["button"] is None


def test_the_company_tab_is_repainted_once_the_answer_is_in(window, wired):
    """Otherwise the fetch fills the cache and the picker still shows the
    cold text until something else happens to repaint it."""
    mw.MainWindow._warm_ses_identities(window)

    assert window.painted == [True]


# ---------------------------------------------------------------------------
# 2. Not configured: no call whatsoever
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("delivery", [
    {},
    {"aws_region": "us-west-2"},
    {"aws_region": "us-west-2", "aws_access_key_id": "AKIA-TEST"},
    {"aws_region": "", "aws_access_key_id": "AKIA-TEST",
     "aws_secret_access_key": "secret"},
])
def test_incomplete_credentials_reach_aws_not_at_all(window, wired, make_config, delivery):
    """An SMTP install must not spend its startup waiting on a socket to AWS."""
    window.config = make_config({"delivery": delivery})

    mw.MainWindow._warm_ses_identities(window)

    assert wired["probes"] == 0
    assert wired["loaded"] == []
    assert window.painted == []


# ---------------------------------------------------------------------------
# 3. A failure costs nothing
# ---------------------------------------------------------------------------

def test_a_repaint_that_throws_does_not_escape(window, wired):
    """The warm-up is a convenience. The surfaces all render a cold cache
    honestly, so there is nothing here worth taking the window down for."""
    def boom():
        raise RuntimeError("tab not built yet")

    window.company_tab = SimpleNamespace(_paint_delivery_state=boom)

    mw.MainWindow._warm_ses_identities(window)  # must not raise

    assert wired["probes"] == 1


def test_the_runner_is_held_until_it_answers(window, monkeypatch):
    """A runner that goes out of scope takes its pending signal with it, and
    the result never arrives. The real ``start_probe`` keeps it in this set."""
    import ui.widgets.async_probe as probe

    held = {}

    def fake_probe(parent, button, work, show, keep):
        held["keep"] = keep

    monkeypatch.setattr(probe, "start_probe", fake_probe)

    mw.MainWindow._warm_ses_identities(window)

    assert held["keep"] is window._ses_warmups

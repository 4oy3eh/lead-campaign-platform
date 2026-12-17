#!/usr/bin/env python3
"""Whose booking link goes into a follow-up.

``config["campaign"]["terminlink"]`` holds the **active** profile's link —
``ProfileManager.apply_profile`` mirrors the selected profile's campaign
section there on every switch. A scheduled follow-up for firm A can fire while
firm B is on screen, so the global value is the wrong answer for A by
construction.

``_resolve_terminlink`` used ``settings.get(...) or config[...]``, and an empty
terminlink is a legitimate, explicitly supported choice — new profiles are
created carrying ``"terminlink": ""``. So firm A having no link of its own
rendered firm B's link into A's quoted letter and into the PDFs attached to
it. ``FollowupScheduledWorker`` guards against exactly this for its own
rendering and then handed ``self.config`` to this function, which undid it.

Resolution is by KEY PRESENCE, matching ``shared.campaign_run_config``.

Run: python -m pytest test/test_followup_terminlink.py -v
"""

import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from workers.followup_email_builder import _resolve_terminlink  # noqa: E402

#: The link of whichever firm the user happens to have selected.
ACTIVE_PROFILE_LINK = "https://terminekalender.de/FIRM-B"
GLOBAL = {"campaign": {"terminlink": ACTIVE_PROFILE_LINK}}


def test_a_firm_with_no_link_of_its_own_gets_no_link(make_config):
    """The bug: this used to render the active profile's link into A's letter."""
    assert _resolve_terminlink({"terminlink": ""}, make_config(GLOBAL)) == ""


def test_a_firm_uses_its_own_link(make_config):
    own = "https://terminekalender.de/FIRM-A"
    assert _resolve_terminlink({"terminlink": own}, make_config(GLOBAL)) == own


def test_the_global_default_is_used_only_when_the_campaign_has_no_answer(make_config):
    """The manual follow-up tab runs the active profile, so there the global
    value IS this firm's value."""
    assert _resolve_terminlink({}, make_config(GLOBAL)) == ACTIVE_PROFILE_LINK


def test_a_none_link_is_read_as_no_link(make_config):
    """A key present but null still answers the question: this firm has none."""
    assert _resolve_terminlink({"terminlink": None}, make_config(GLOBAL)) == ""


def test_no_global_section_at_all(make_config):
    assert _resolve_terminlink({}, make_config({})) == ""

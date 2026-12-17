"""Silent BCC: every mail of a small run, an even sample of a large one."""

from __future__ import annotations

import os
import sys

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

import pytest  # noqa: E402

from shared.reply_mailbox import resolve_for_profile  # noqa: E402
from shared.smtp_sender import bcc_copy_due, bcc_copy_target  # noqa: E402


def _positions(total: int) -> list[int]:
    return [i for i in range(total) if bcc_copy_due(i, total)]


@pytest.mark.parametrize("total", [1, 10, 11, 100])
def test_a_small_run_copies_every_mail(total):
    assert _positions(total) == list(range(total))


@pytest.mark.parametrize(
    ("total", "target"),
    [
        (101, 100),
        (600, 100),
        (601, 200),
        (1000, 200),
        (1001, 300),
        (1500, 300),
        (1501, 500),
        (2000, 500),
        (4000, 500),
    ],
)
def test_a_large_run_stays_near_its_target(total, target):
    assert bcc_copy_target(total) == target
    assert abs(len(_positions(total)) - target) <= 10


@pytest.mark.parametrize("total", [101, 150, 600, 601, 2000])
def test_the_run_always_starts_with_ten_copies(total):
    assert _positions(total)[:10] == list(range(10))


@pytest.mark.parametrize("total", [101, 150, 180])
def test_a_run_just_above_a_threshold_is_not_copied_in_full(total):
    """A step of 1.1 rounded to 1 would copy every mail."""
    assert len(_positions(total)) < total


@pytest.mark.parametrize("total", [200, 500, 2000])
def test_the_rest_is_spread_evenly(total):
    positions = _positions(total)[10:]
    gaps = [b - a for a, b in zip(positions, positions[1:])]

    assert max(gaps) - min(gaps) <= 1


def test_the_copies_reach_the_end_of_the_run():
    """A sample that stopped halfway would monitor only half of it."""
    assert _positions(500)[-1] == 499


def test_silent_bcc_addresses_count_as_ours_in_the_reply_mailbox():
    """A bounce naming one must not retire the firm that was mailed."""
    profile = {
        "smtp": {
            "host": "mail.example.de",
            "user": "postfach@example.de",
            "password": "secret",
            "from_email": "max@example.de",
            "silent_bcc": "Kopie@mxmuster.de; zweite@mxmuster.de",
        }
    }

    account = resolve_for_profile(profile)

    assert {"kopie@mxmuster.de", "zweite@mxmuster.de"} <= account.own


def test_the_app_wide_silent_bcc_counts_too(make_config):
    profile = {
        "smtp": {
            "host": "mail.example.de",
            "user": "postfach@example.de",
            "password": "secret",
            "from_email": "max@example.de",
        }
    }

    account = resolve_for_profile(
        profile, make_config({"monitoring": {"silent_bcc": ["app@mxmuster.de"]}})
    )

    assert "app@mxmuster.de" in account.own

#!/usr/bin/env python3
"""Tests for the body gate: a firm never receives a mail with no content.

Two ways an empty or placeholder body used to reach a real recipient, both
recorded afterwards as a successful ``sent_1``:

  1. Content generation raised, and ``DesktopAppAdapter.prepare_companies``
     kept the raw database dict. ``compose_email`` then read ``email_1_body``
     with ``.get(..., '')`` and mailed the empty string.
  2. A profile whose templates were never filled in still holds the seed text
     ``TemplateLoader`` writes on creation. Only a completely empty body was
     rejected, so that placeholder went out as the message.

The PDF letters have their own gate (``workers.letter_diagnostics``), but a
campaign with ``pdf_count = 0`` never opens a report, so the body had none.

Run:
    python -m pytest test/test_body_gate.py -v
"""

import os
import sys
from types import SimpleNamespace

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import pytest  # noqa: E402

from workers.email_worker import _TEMPLATE_SEED_TEXT, EmailWorker  # noqa: E402


def _worker(profile_name: str = "firma1") -> SimpleNamespace:
    """A stand-in carrying only what the gate reads."""
    return SimpleNamespace(profile_name=profile_name)


def _company() -> dict:
    return {"firma": "Musterried GmbH", "company_id": 4242}


def _verify(worker, email_body, letter1="ok", letter2="ok", pdf_count=2):
    return EmailWorker._verify_body_is_sendable(
        worker, _company(), email_body, letter1, letter2, pdf_count
    )


# ============================================================================
# An empty body is never sendable
# ============================================================================


@pytest.mark.parametrize("body", ["", "   ", "\n", "\t \n "])
def test_empty_body_is_refused(body):
    with pytest.raises(ValueError) as exc:
        _verify(_worker(), body)

    message = str(exc.value)
    assert "Empty email body" in message
    # The message is what lands in the failed row, so it must name the firm.
    assert "Musterried GmbH" in message
    assert "4242" in message


def test_a_real_body_passes():
    assert _verify(_worker(), "Guten Tag, hier ist unser Angebot.") is None


# ============================================================================
# The template seed text is never sendable
# ============================================================================


def test_seed_text_in_the_email_body_is_refused():
    with pytest.raises(ValueError) as exc:
        _verify(_worker(), _TEMPLATE_SEED_TEXT)

    message = str(exc.value)
    assert "email_1" in message
    # Names the profile whose template needs filling in, not just the firm.
    assert "firma1" in message


def test_seed_text_surrounded_by_real_text_is_still_refused():
    body = f"Guten Tag,\n\n{_TEMPLATE_SEED_TEXT}\n\nMit freundlichen Grüßen"
    with pytest.raises(ValueError):
        _verify(_worker(), body)


@pytest.mark.parametrize(
    ("pdf_count", "letter1", "letter2", "refused"),
    [
        # The letter that will be attached carries the placeholder → refuse.
        (1, _TEMPLATE_SEED_TEXT, "ok", True),
        (2, "ok", _TEMPLATE_SEED_TEXT, True),
        # A body that is never rendered into an attachment is not the
        # recipient's problem: letter_2 is not attached at pdf_count=1.
        (1, "ok", _TEMPLATE_SEED_TEXT, False),
        (0, _TEMPLATE_SEED_TEXT, _TEMPLATE_SEED_TEXT, False),
    ],
)
def test_letter_bodies_are_checked_only_when_attached(pdf_count, letter1, letter2, refused):
    if refused:
        with pytest.raises(ValueError):
            _verify(_worker(), "real body", letter1, letter2, pdf_count)
    else:
        assert _verify(_worker(), "real body", letter1, letter2, pdf_count) is None


def test_the_failing_template_is_named():
    with pytest.raises(ValueError) as exc:
        _verify(_worker(), "real body", "ok", _TEMPLATE_SEED_TEXT, pdf_count=2)

    assert "letter_2" in str(exc.value)

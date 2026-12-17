#!/usr/bin/env python3
"""Tests for the one-time address.txt return-address migration.

address.txt used to open with the firm's own postal address followed by a blank
line. The return address now lives in the PDF blank letterhead and address.txt
is printed verbatim, so a profile still carrying that header would print it
inside the recipient block. ``ProfileManager`` rewrites such files once.
"""

import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from shared.profile_manager import _strip_return_address_header  # noqa: E402

_BLOCK = "{firma}\n{ceo_gender} {ceo_name}\n{strasse}\n{plz} {ort}"


def test_legacy_header_is_removed():
    legacy = f"Muster Beratung - Postfach 123456 - 12345 Musterstadt\n\n{_BLOCK}"
    assert _strip_return_address_header(legacy) == _BLOCK + "\n"


def test_multi_line_header_is_removed():
    legacy = f"Muster Beratung\nPostfach 123456\n12345 Musterstadt\n\n{_BLOCK}"
    assert _strip_return_address_header(legacy) == _BLOCK + "\n"


@pytest.mark.parametrize(
    "content",
    [
        _BLOCK,                                            # already correct
        "Marketing Team\n{firma}\n{plz} {ort}",            # static first line
        "Marketing Team\nPostfach 1234\n44137 Dortmund",   # fully static
        "{firma}\n\n{plz} {ort}",                          # blank line, but header has {}
        "\n{firma}\n{plz} {ort}",                          # leading blank line
        "",
    ],
    ids=["already-correct", "static-first-line", "fully-static",
         "placeholder-before-blank", "leading-blank", "empty"],
)
def test_files_without_a_header_are_left_alone(content):
    # None means "nothing to do" — the caller skips the write, so a user's own
    # static block is never truncated.
    assert _strip_return_address_header(content) is None


def test_migration_is_idempotent():
    legacy = f"Muster Beratung - Postfach 123456\n\n{_BLOCK}"
    once = _strip_return_address_header(legacy)
    assert once is not None
    assert _strip_return_address_header(once) is None


def test_a_header_with_nothing_after_it_is_not_removed():
    # Dropping it would leave an empty block and silently fall back to the
    # built-in layout; better to leave the file for the user to fix.
    assert _strip_return_address_header("Muster Beratung\n\n") is None
    assert _strip_return_address_header("Muster Beratung\n\n   \n") is None


def test_bundled_default_no_longer_carries_a_header():
    from shared.paths import get_resource_path

    bundled = Path(str(get_resource_path("templates"))) / "default" / "address.txt"
    content = bundled.read_text(encoding="utf-8")
    assert content.lstrip().startswith("{firma}")
    assert _strip_return_address_header(content) is None

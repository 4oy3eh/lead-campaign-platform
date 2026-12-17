#!/usr/bin/env python3
"""Tests for the recipient address block: fitting, shape and geometry.

Scraped association directories hold company names of 150+ characters. Rather
than cutting them at a fixed length, ``workers.address_block`` lays them out
over two lines of the DIN 5008 address field, the second running longer than
the first. Never three — that reads as a paragraph, not an addressee.

Every ``PDFConfig`` here is the shipped one: the app-data folder is an empty
``tmp_path``, so the templates, margins and logo come from the bundled
defaults, never from a profile in ``profiles/``.
"""

import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from workers.address_block import (  # noqa: E402
    MM,
    AddressField,
)
from workers.pdf_generator import PDFConfig, PDFGenerator  # noqa: E402

FIELD = AddressField(
    width=80 * MM, line_height=14.4, reserved_height=137.54,
    font="Helvetica", font_size=12, max_name_lines=2,
)


def widths(lines):
    return [FIELD.text_width(ln) for ln in lines]


@pytest.fixture(autouse=True)
def _bundled_defaults(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """An app-data folder without profiles: PDFConfig falls back to the bundled defaults."""
    # PDFConfig imports get_app_data_dir lazily, so the patch goes to shared.paths.
    monkeypatch.setattr("shared.paths.get_app_data_dir", lambda: tmp_path)


# =============================================================================
# _build_address — end to end, both layout paths
# =============================================================================

_BASE_COMPANY = {
    "ceo_gender": "Herr",
    "ceo_name": "Max Mustermann",
    "strasse": "Musterstr. 1",
    "plz": "44137",
    "ort": "Dortmund",
}

_LONG_NAME = (
    "Bundesverband der Selbststaendigen Fachverband fuer Handwerk Gewerbe und "
    "Dienstleistungen in Nordrhein-Westfalen Regionalgruppe Dortmund Unna Hamm e.V."
)


@pytest.mark.parametrize(
    "overrides",
    [
        {"firma": _LONG_NAME},
        {"firma": "Muster GmbH", "ceo_name": "Dr. Dr. h.c. " + "Maximilian " * 8},
        {"firma": "Muster GmbH", "strasse": "Bundesautobahnanschlussstelle " * 4},
        {"firma": "Muster GmbH", "ort": "Schmedeswurtherwesterdeich " * 4},
    ],
    ids=["long-company", "long-ceo", "long-street", "long-city"],
)
def test_no_address_line_exceeds_what_the_page_can_hold(overrides):
    # A line may reach past the DIN field when that is what keeps the text
    # complete, but never past the width ReportLab would wrap at.
    cfg = PDFConfig()
    field = cfg.address_field
    limit = max(field.width, field.overflow_width)
    lines = PDFGenerator(cfg)._build_address({**_BASE_COMPANY, **overrides})
    for line in lines:
        assert field.text_width(line) <= limit, line
        assert field.text_width(line) <= cfg.address_text_frame_width, line


def test_a_long_name_costs_lines_but_never_the_body_position():
    # The name is laid out instead of cut, so the block grows — which is safe
    # only because block + gap keep a constant reserved height.
    cfg = PDFConfig()
    generator = PDFGenerator(cfg)
    short = generator._build_address({**_BASE_COMPANY, "firma": "Muster GmbH"})
    long_ = generator._build_address({**_BASE_COMPANY, "firma": _LONG_NAME})
    assert len(short) == 4
    assert 4 < len(long_) <= 4 - 1 + cfg.max_name_lines
    assert len(long_) <= cfg.max_address_lines


# A real name from the corpus that needs two lines and fits them.
_WRAPPABLE_NAME = "Gütegemeinschaft für Blitzschutzsysteme e.V."


def test_a_name_that_fits_the_allowed_lines_is_printed_in_full():
    cfg = PDFConfig()
    lines = PDFGenerator(cfg)._build_address(
        {**_BASE_COMPANY, "firma": _WRAPPABLE_NAME}
    )
    joined = " ".join(lines)
    for word in _WRAPPABLE_NAME.split():
        assert word in joined, word


def test_a_company_name_never_takes_a_third_line():
    # Three lines read as a paragraph rather than an addressee. The limit holds
    # even for the longest name in the corpus, which is cut instead.
    cfg = PDFConfig()
    assert cfg.max_name_lines == 2
    lines = PDFGenerator(cfg)._build_address({**_BASE_COMPANY, "firma": _LONG_NAME})
    # firma / CEO / street / city, with the name on at most two of them
    assert len(lines) <= 5


def test_a_name_too_long_for_two_lines_is_cut_on_a_word_boundary():
    # ~25% of the corpus, the accepted price of the two-line rule: the name is
    # shortened, never broken mid-word.
    cfg = PDFConfig()
    lines = PDFGenerator(cfg)._build_address({**_BASE_COMPANY, "firma": _LONG_NAME})
    name_lines = lines[:cfg.max_name_lines]
    assert len(name_lines) == cfg.max_name_lines
    for word in " ".join(name_lines).split():
        assert word in _LONG_NAME, word


# =============================================================================
# address.txt is used verbatim — no header stripping, no special cases
# =============================================================================

_PLACEHOLDER_BLOCK = "{firma}\n{ceo_gender} {ceo_name}\n{strasse}\n{plz} {ort}"


@pytest.mark.parametrize(
    "source, expected",
    [
        (_PLACEHOLDER_BLOCK, ["Muster GmbH", "Herr Max Mustermann",
                              "Musterstr. 1", "44137 Dortmund"]),
        ("Marketing Team\n{firma}\n{strasse}\n{plz} {ort}",
         ["Marketing Team", "Muster GmbH", "Musterstr. 1", "44137 Dortmund"]),
        ("Marketing Team\nPostfach 1234\n44137 Dortmund",
         ["Marketing Team", "Postfach 1234", "44137 Dortmund"]),
        ("Marketing Team", ["Marketing Team"]),
    ],
    ids=["placeholders", "static-first-line", "fully-static", "one-line"],
)
def test_address_template_is_rendered_verbatim(source, expected):
    # Every line is printed as written; fixed wording replaces a placeholder
    # wherever a profile should not address the managing director.
    cfg = PDFConfig()
    cfg.address_override = source
    lines = PDFGenerator(cfg)._build_address({**_BASE_COMPANY, "firma": "Muster GmbH"})
    assert lines == expected


def test_a_leading_static_line_is_no_longer_treated_as_a_return_address():
    # The return address belongs to the PDF blank letterhead. address.txt that
    # still carried it was corrected on disk by ProfileManager, so nothing is
    # stripped at render time — a first line must survive even when followed by
    # a blank line.
    cfg = PDFConfig()
    cfg.address_override = "Marketing Team\n\n{firma}\n{plz} {ort}"
    lines = PDFGenerator(cfg)._build_address({**_BASE_COMPANY, "firma": "Muster GmbH"})
    assert lines[0] == "Marketing Team"


@pytest.mark.parametrize("source", ["", "   ", "\n  \n"], ids=["empty", "spaces", "blanks"])
def test_blank_template_falls_back_to_the_built_in_layout(source):
    cfg = PDFConfig()
    cfg.address_override = source
    lines = PDFGenerator(cfg)._build_address({**_BASE_COMPANY, "firma": "Muster GmbH"})
    assert lines == ["Muster GmbH", "Herr Max Mustermann",
                     "Musterstr. 1", "44137 Dortmund"]


# =============================================================================
# The block fits a reserved height — the body may not move
# =============================================================================
#
# Regression for the 18.08 class of fault seen from the editable-template side:
# the block sat above a FIXED gap, so each extra line pushed the letter down by
# one leading, spilled the closing onto page 2 and printed it under the wrong
# letterhead — or on a white page for a profile with no pdf_blank_2.pdf. Now
# block + gap occupy a constant height, so the body start cannot move.


def test_reserved_height_matches_the_calibrated_geometry():
    cfg = PDFConfig()
    assert cfg.address_block_reserved_height == pytest.approx(
        4 * cfg.recipient_leading + cfg.address_block_gap
    )


def test_more_lines_only_eat_into_the_gap_never_the_body():
    cfg = PDFConfig()
    reserved = cfg.address_block_reserved_height
    for count in range(1, cfg.max_address_lines + 1):
        gap = reserved - count * cfg.recipient_leading
        assert gap >= 0, count
        # block + gap is the same height for every allowed line count
        assert count * cfg.recipient_leading + gap == pytest.approx(reserved)


@pytest.mark.parametrize("count", [1, 2, 4, 6, 9, 12, 40])
def test_line_count_is_capped_to_what_the_reserved_height_holds(count):
    cfg = PDFConfig()
    cfg.address_override = "\n".join(f"Zeile {i}" for i in range(count))
    lines = PDFGenerator(cfg)._build_address({**_BASE_COMPANY, "firma": "Muster GmbH"})
    assert len(lines) == min(count, cfg.max_address_lines)
    assert len(lines) * cfg.recipient_leading <= cfg.address_block_reserved_height


def test_the_capacity_leaves_room_for_the_designed_block():
    # Whatever the profile's address_gap_mm, the four designed lines must fit.
    assert PDFConfig().max_address_lines >= 4

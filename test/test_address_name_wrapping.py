#!/usr/bin/env python3
"""Tests for laying a long company name over the DIN 5008 address field.

The rules, in order of how badly breaking them reads on a printed letter:
each line runs longer than the one above it (the customer's wedge), no line
ends on a preposition or a suspended compound, no line opens with a bare legal
form, and strong separators beat plain spaces. All are weighted preferences
over one hard constraint: every line must fit the field.
"""

import sys
from pathlib import Path

import pytest
from dataclasses import replace

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from workers.address_block import (  # noqa: E402
    BAND_HI,
    BAND_LO,
    MM,
    AddressField,
    clamp_to_one_line,
    fit_address_lines,
    fit_company_name,
)
from workers.pdf_generator import PDFConfig  # noqa: E402

FIELD = AddressField(
    width=80 * MM, line_height=14.4, reserved_height=137.54,
    font="Helvetica", font_size=12, max_name_lines=2,
)


@pytest.fixture
def shipped_config(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> PDFConfig:
    """The PDFConfig the app ships: built on an app-data folder without profiles.

    The patch stays for the whole test, so a ``replace()`` of the config, which
    runs ``__post_init__`` again, resolves the bundled defaults too.
    """
    # PDFConfig imports get_app_data_dir lazily, so the patch goes to shared.paths.
    monkeypatch.setattr("shared.paths.get_app_data_dir", lambda: tmp_path)
    return PDFConfig()


def _w(text: str) -> float:
    return FIELD.text_width(text)


def _is_wedge(lines) -> bool:
    return all(_w(lines[i]) < _w(lines[i + 1]) for i in range(len(lines) - 1))


# Real names from the 9507-row corpus that fit the two allowed lines in full.
_CORPUS = [
    "Gütegemeinschaft für Blitzschutzsysteme e.V.",
    "Bund freiberuflicher Hebammen Deutschlands e.V. (BFHD)",
    "Bund für deutsche Schrift und Sprache e.V.",
    "Bund Güteschutz Beton- und Stahlbetonfertigteile e.V.",
    "Bundesarbeitsgemeinschaft für Haltungs- und Bewegungsförderung e.V. (BAG)",
    "Landesinnungsverband Fass- und Weinküferhandwerk Baden-Württemberg",
]

# Real names too long for two lines — about a quarter of the corpus, the
# accepted price of never using a third line.
_TOO_LONG = [
    "Deutscher Camping-Club e.V. - Landesverband Mecklenburg-Vorpommern",
    "Bundesverband der Dolmetscher und Übersetzer e.V. (BDÜ) - Landesverband Ost",
    "Bundes-SGK e.V. – Sozialdemokratische Gemeinschaft für Kommunalpolitik",
]


# =============================================================================
# The hard constraint
# =============================================================================


@pytest.mark.parametrize("name", _CORPUS)
def test_every_line_fits_the_field(name):
    for line in fit_company_name(name, FIELD):
        assert FIELD.fits(line), line


@pytest.mark.parametrize("name", _CORPUS)
def test_never_more_lines_than_allowed(name):
    assert 1 <= len(fit_company_name(name, FIELD)) <= FIELD.max_name_lines


def test_a_name_that_fits_is_left_on_one_line():
    assert fit_company_name("Muster GmbH", FIELD) == ["Muster GmbH"]


@pytest.mark.parametrize("value", ["", "   ", None])
def test_empty_name_yields_no_lines(value):
    assert fit_company_name(value, FIELD) == []


def test_internal_whitespace_is_normalised():
    assert fit_company_name("Muster    GmbH", FIELD) == ["Muster GmbH"]


# =============================================================================
# The shape the customer asked for
# =============================================================================


@pytest.mark.parametrize("name", _CORPUS)
def test_no_word_of_the_name_is_lost(name):
    # Laying out replaces cutting: the whole name must still be there.
    joined = " ".join(fit_company_name(name, FIELD))
    for word in name.split():
        assert word in joined, word


def test_the_wedge_holds_for_most_of_the_corpus():
    # The wedge is priority 1, but on an 80mm field some names admit no
    # arrangement that forms one — measured at ~80% across the full 9507-name
    # corpus. Guard the rate so a weighting change cannot quietly abandon it.
    wrapped = [fit_company_name(n, FIELD) for n in _CORPUS]
    multi = [lines for lines in wrapped if len(lines) > 1]
    assert multi, "corpus should contain names that need wrapping"
    rate = sum(_is_wedge(lines) for lines in multi) / len(multi)
    assert rate >= 0.70, [lines for lines in multi if not _is_wedge(lines)]


def test_the_second_line_is_longer_than_the_first():
    lines = fit_company_name("Gütegemeinschaft für Blitzschutzsysteme e.V.", FIELD)
    assert len(lines) == 2
    assert _w(lines[0]) < _w(lines[1])


def test_the_first_line_is_not_a_stub():
    for name in _CORPUS:
        lines = fit_company_name(name, FIELD)
        if len(lines) > 1:
            total = sum(_w(ln) for ln in lines)
            assert _w(lines[0]) / total > BAND_LO - 0.10, name


def test_the_first_line_is_not_half_the_name():
    # "not 50/50" — the whole point of the wedge.
    lines = fit_company_name("Bund für deutsche Schrift und Sprache e.V.", FIELD)
    total = sum(_w(ln) for ln in lines)
    assert _w(lines[0]) / total < 0.5


def test_band_constants_describe_a_wedge():
    assert 0 < BAND_LO < BAND_HI < 0.5


# =============================================================================
# German typographic rules
# =============================================================================


def test_a_suspended_compound_keeps_its_hyphen():
    # "Haltungs- und Bewegungsförderung": stripping the Ergänzungsbindestrich
    # would corrupt the name, not merely reshape it.
    lines = fit_company_name(
        "Bundesarbeitsgemeinschaft für Haltungs- und Bewegungsförderung e.V. (BAG)",
        FIELD,
    )
    joined = " ".join(lines)
    assert "Haltungs-" in joined
    assert "Haltungs " not in joined


_FUNCTION_ENDINGS = {"für", "und", "der", "die", "von", "zur", "im"}
_LEGAL_STARTS = {"gmbh", "mbh", "ag", "kg", "e.v.", "co."}


def test_dangling_endings_are_the_exception_not_the_rule():
    # Priority 5: avoided wherever it does not cost the wedge. On an 80mm field
    # a few names have no arrangement that satisfies both.
    offenders = [
        n for n in _CORPUS
        if any(ln.split()[-1].rstrip(",").lower() in _FUNCTION_ENDINGS
               for ln in fit_company_name(n, FIELD)[:-1])
    ]
    assert len(offenders) <= 1, offenders


def test_orphan_legal_form_starts_are_the_exception_not_the_rule():
    offenders = [
        n for n in _CORPUS
        if any(ln.split()[0].rstrip(",").lower() in _LEGAL_STARTS
               for ln in fit_company_name(n, FIELD)[1:])
    ]
    assert len(offenders) <= 1, offenders


def test_the_wedge_wins_when_it_conflicts_with_a_dangling_ending():
    # Documented trade-off: no arrangement of this name both forms a wedge and
    # avoids ending a line on "und". Priority order says the wedge wins.
    lines = fit_company_name(
        "Landesinnungsverband Fass- und Weinküferhandwerk Baden-Württemberg", FIELD
    )
    assert _is_wedge(lines)


def test_a_strong_separator_is_preferred_over_a_plain_space():
    lines = fit_company_name(
        "Zentralverband Gartenbau e.V. (ZVG) - Geschäftsstelle Berlin", FIELD
    )
    # The " - " seam is taken and the dash consumed, not left dangling.
    assert len(lines) == 2
    assert not any(ln.rstrip().endswith(("-", "–", "/")) for ln in lines)


# =============================================================================
# Two lines, never three
# =============================================================================


@pytest.mark.parametrize("name", _CORPUS + _TOO_LONG)
def test_a_name_never_takes_three_lines(name):
    # A name over three lines reads as a paragraph rather than an addressee.
    assert len(fit_company_name(name, FIELD)) <= 2


def test_the_shipped_config_allows_two_name_lines(shipped_config):
    assert shipped_config.max_name_lines == 2


@pytest.mark.parametrize("name", _TOO_LONG)
def test_a_name_too_long_for_two_lines_is_cut_not_stretched(name):
    lines = fit_company_name(name, FIELD)
    assert len(lines) == 2
    for line in lines:
        assert FIELD.fits(line)
    # Whole words only, and never a line left hanging on its separator.
    for word in " ".join(lines).split():
        assert word in name, word
    assert not any(ln.rstrip().endswith(("-", "–", "—", "/", ",", "&")) for ln in lines)


def test_a_cut_line_keeps_the_period_of_a_legal_form():
    # "e.V." must not lose its full stop to the dangling-separator strip.
    lines = fit_company_name(
        "Deutscher Camping-Club e.V. - Landesverband Mecklenburg-Vorpommern", FIELD
    )
    assert lines[0] == "Deutscher Camping-Club e.V."


# =============================================================================
# clamp_to_one_line — the last resort
# =============================================================================


def test_a_line_that_fits_is_untouched():
    assert clamp_to_one_line("Musterstr. 1", FIELD) == "Musterstr. 1"


def test_clamp_keeps_whole_words():
    text = "Bundesverband der Deutschen Industrie und Handelskammern für Mittelstand"
    result = clamp_to_one_line(text, FIELD)
    assert FIELD.fits(result)
    assert text.startswith(result)
    assert not result.endswith(("-", ",", "&", " "))


def test_a_single_word_wider_than_the_field_is_cut_hard():
    text = "Donaudampfschifffahrtselektrizitaetenhauptbetriebswerkbauunterbeamten" * 2
    result = clamp_to_one_line(text, FIELD)
    assert result and FIELD.fits(result)
    assert text.startswith(result)


@pytest.mark.parametrize("value", ["", "   "])
def test_clamp_of_nothing_is_nothing(value):
    assert clamp_to_one_line(value, FIELD) == ""


def test_unregistered_font_falls_back_instead_of_raising():
    odd = AddressField(width=100, line_height=14.4, reserved_height=137.54,
                       font="NoSuchFont", font_size=12)
    assert odd.text_width("Muster GmbH") > 0
    assert odd.fits(clamp_to_one_line("Muster GmbH und Partner", odd))


# =============================================================================
# fit_address_lines — the whole block
# =============================================================================


def test_short_lines_pass_through_untouched():
    lines = ["Muster GmbH", "Herr Max Mustermann", "Musterstr. 1", "44137 Dortmund"]
    assert fit_address_lines(lines, FIELD) == lines


def test_blank_lines_are_dropped():
    assert fit_address_lines(["Muster GmbH", "", "   ", "44137 Dortmund"], FIELD) == [
        "Muster GmbH", "44137 Dortmund"
    ]


def test_an_over_wide_line_becomes_several():
    lines = fit_address_lines(
        ["Gütegemeinschaft für Blitzschutzsysteme e.V.", "44137 Dortmund"], FIELD
    )
    assert len(lines) == 3
    assert lines[-1] == "44137 Dortmund"


def test_the_block_is_capped_at_what_the_reserved_height_holds():
    many = [f"Zeile {i}" for i in range(40)]
    assert len(fit_address_lines(many, FIELD)) == FIELD.max_lines


def test_a_long_name_plus_a_full_block_still_fits_the_reserved_height():
    lines = fit_address_lines(
        [_CORPUS[4], "Herr Max Mustermann", "Musterstr. 1", "44137 Dortmund"], FIELD
    )
    assert len(lines) <= FIELD.max_lines
    assert len(lines) * FIELD.line_height <= FIELD.reserved_height


# =============================================================================
# Two independent height limits — the window is usually the tighter one
# =============================================================================
#
# The reserved height protects where the BODY starts. It says nothing about
# whether the address is visible through the envelope window, which ends at
# 90mm: a block can sit comfortably on the page and still be unreadable in the
# envelope. Both limits are checked; the tighter one wins.


def _field(**kw) -> AddressField:
    base = dict(width=80 * MM, line_height=14.4, reserved_height=137.54,
                font="Helvetica", font_size=12, max_name_lines=2)
    base.update(kw)
    return AddressField(**base)


def test_without_a_window_only_the_reserve_limits():
    field = _field(window_height=0)
    assert field.lines_by_window == 0
    assert field.max_lines == field.lines_by_reserve


def test_the_window_wins_when_it_is_tighter():
    field = _field(window_height=6 * 14.4)
    assert field.lines_by_window == 6
    assert field.lines_by_reserve == 8
    assert field.max_lines == 6


def test_the_reserve_wins_when_it_is_tighter():
    field = _field(reserved_height=5 * 14.4, window_height=20 * 14.4)
    assert field.max_lines == field.lines_by_reserve
    assert field.max_lines < field.lines_by_window


def test_the_shipped_geometry_is_limited_by_the_envelope_window(shipped_config):
    field = shipped_config.address_field
    assert field.lines_by_window < field.lines_by_reserve
    assert field.max_lines == field.lines_by_window


def test_a_block_past_the_window_is_reported_not_silently_cut():
    from workers.letter_diagnostics import LetterReport

    field = _field(window_height=6 * 14.4)
    report = LetterReport()
    out = fit_address_lines([f"Zeile {i}" for i in range(9)], field, report)
    assert len(out) == 6
    assert report.has("address_lines_dropped")


# =============================================================================
# A re-flowed line is not a truncated one
# =============================================================================


@pytest.mark.parametrize(
    "name",
    [
        "Zentralverband Gartenbau e.V. (ZVG) - Geschäftsstelle Berlin",
        "WLV - Westfälisch-Lippischer Landwirtschaftsverband e.V.",
        "Esslingen live – Kultur und Kongress GmbH",
    ],
)
def test_breaking_at_a_separator_is_not_reported_as_shortening(name):
    # _slice consumes the dash of a " - " seam on purpose. A length-based test
    # called that a truncation and flagged 19% of the corpus; content is what
    # must be compared.
    from workers.letter_diagnostics import LetterReport

    report = LetterReport()
    placed = fit_address_lines([name], FIELD, report)
    assert not report.has("address_line_shortened"), placed
    for word in name.split():
        if word not in {"-", "–", "—", "/"}:
            assert word in " ".join(placed), word


def test_a_genuinely_cut_name_is_still_reported():
    from workers.letter_diagnostics import LetterReport

    report = LetterReport()
    fit_address_lines([" ".join(["Bundesfachverband"] * 12)], FIELD, report)
    assert report.has("address_line_shortened")


# =============================================================================
# The overflow width — borrowed only when the DIN field would cost text
# =============================================================================
#
# Past ~85mm a line runs beyond the envelope window. That is a deliberate
# trade: a complete company name that may clip in a window envelope beats a
# name that is certainly cut short. It must never be taken when the normal
# width would have done.

_OVER = AddressField(
    width=80 * MM, line_height=14.4, reserved_height=137.54,
    font="Helvetica", font_size=12, max_name_lines=2, overflow_width=95 * MM,
)


def _widest(lines) -> float:
    return max(_OVER.text_width(ln) for ln in lines)


def test_a_short_name_stays_well_inside_the_field():
    lines = fit_company_name("Muster GmbH", _OVER)
    assert lines == ["Muster GmbH"]
    assert _widest(lines) <= _OVER.width


@pytest.mark.parametrize("name", _CORPUS)
def test_a_name_that_fits_the_din_field_never_borrows_the_overflow(name):
    # The corpus names all fit two lines at 80mm, so none may reach past it.
    lines = fit_company_name(name, _OVER)
    assert _widest(lines) <= _OVER.width, lines


def test_a_name_that_would_be_cut_borrows_the_overflow_and_prints_in_full():
    name = "Deutscher Camping-Club e.V. - Landesverband Mecklenburg-Vorpommern"
    narrow = fit_company_name(name, replace(_OVER, overflow_width=0))
    wide = fit_company_name(name, _OVER)

    assert " ".join(narrow) != name, "precondition: 80mm alone cuts this name"
    for word in name.split():
        if word != "-":
            assert word in " ".join(wide), word
    assert _OVER.width < _widest(wide) <= _OVER.overflow_width


def test_the_overflow_still_respects_the_two_line_limit():
    name = "Bundesverband der Dolmetscher und Übersetzer e.V. (BDÜ) - Landesverband Ost"
    assert len(fit_company_name(name, _OVER)) <= 2


def test_an_overflow_narrower_than_the_field_is_ignored():
    field = replace(_OVER, overflow_width=40 * MM)
    name = "Deutscher Camping-Club e.V. - Landesverband Mecklenburg-Vorpommern"
    assert _widest(fit_company_name(name, field)) <= field.width


def test_a_name_too_long_even_for_the_overflow_is_still_cut():
    monster = " ".join(["Bundesfachverband"] * 12)
    lines = fit_company_name(monster, _OVER)
    assert len(lines) == 2
    assert _widest(lines) <= _OVER.overflow_width


def test_borrowing_the_overflow_is_recorded_not_silent():
    from workers.letter_diagnostics import LetterReport

    report = LetterReport()
    fit_address_lines(
        ["Deutscher Camping-Club e.V. - Landesverband Mecklenburg-Vorpommern"],
        _OVER, report,
    )
    assert report.ok, "a complete name is not a fault"
    assert report.has("address_line_overflow")


def test_the_shipped_config_caps_the_overflow_at_the_text_frame(shipped_config):
    # A line wider than the frame would be wrapped by ReportLab itself, which
    # silently adds a row to the block and pushes the body down.
    cfg = replace(shipped_config, address_overflow_width=300 * MM)
    assert cfg.address_field.overflow_width == cfg.address_text_frame_width


def test_the_shipped_config_enables_the_overflow(shipped_config):
    field = shipped_config.address_field
    assert field.overflow_width > field.width

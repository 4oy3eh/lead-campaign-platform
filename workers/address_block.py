#!/usr/bin/env python3
"""Recipient address block of the DIN 5008 letter — geometry and line fitting.

Everything about turning company data into printed recipient lines lives here;
``pdf_generator`` owns the ReportLab document and calls into this module. The
split exists because the address block has its own rules — how wide the field
is, how a long name may be broken, how many lines the block may occupy — and
they are worth reading, testing and changing without a PDF in the loop.

Two constraints hold the letter together:

* **Width.** Every line must fit the DIN 5008 address field
  (:attr:`AddressField.width`, 80mm by default: the 85mm field less its left
  inset). A line that wraps pushes the body down.
* **Height.** The block plus the gap below it occupies a fixed reserved
  height, so the body always starts at the DIN 5008 position however many
  lines the block holds. See :attr:`AddressField.max_lines`.

Within those, a company name too long for one line is broken over up to
:attr:`AddressField.max_name_lines` lines by :func:`fit_company_name`, which
scores every candidate arrangement instead of taking the first that fits.

**Two lines, never three.** A name split over three lines reads as a paragraph
rather than an addressee and looks wrong on a business letter, so the limit is
two even though the block has room for more. The cost is measured and accepted:
on the 9507-row corpus 24% of names fit one line and 76% fit two, while 25%
lose some text to :func:`clamp_to_one_line` (median 72% of the name kept).
"""

from __future__ import annotations

import itertools
import logging
import re
from dataclasses import dataclass, replace
from typing import List, Optional, Sequence

from reportlab.pdfbase import pdfmetrics

from workers.letter_diagnostics import LetterReport

logger = logging.getLogger(__name__)

MM = 72.0 / 25.4

#: Width of the DIN 5008 address field actually available for text. The field
#: is 85mm, but it is inset from the left edge of the envelope window, so the
#: full 85mm is never usable — 80mm is what a line may occupy.
DEFAULT_ADDRESS_FIELD_MM = 80.0

#: Width a line may borrow when it would otherwise lose text. Past ~85mm the
#: line runs beyond the envelope window, so this is a deliberate trade: a
#: complete company name that may clip in a window envelope, against a name
#: that is certainly cut short. Used ONLY when the normal width cannot hold the
#: text — see :func:`fit_company_name`.
#:
#: Set to the full text width: ``PDFConfig`` caps it at the text frame anyway,
#: since a wider line would be wrapped by ReportLab itself. Measured on the
#: 9507-row corpus, names printed in full by cap: 80mm 74.9%, 95mm 88.5%,
#: 110mm 95.5%, frame 99.8%.
DEFAULT_ADDRESS_OVERFLOW_MM = 150.0

#: Lines the DIN 5008 geometry is calibrated for: firma / CEO / street / city.
DESIGN_LINES = 4

#: Bottom of the DIN 5008 Form B Anschriftfeld, measured from the top of the
#: page. The envelope window shows 45mm..90mm; a recipient line printed below
#: this is simply not visible through the window, however well it fits the page.
DIN_ADDRESS_FIELD_BOTTOM_MM = 90.0

#: Trailing characters left dangling by a cut ("… GmbH &" / "… Verband -").
#: Deliberately WITHOUT the full stop: a line ending "e.V." or "Co." keeps its
#: period, which belongs to the abbreviation rather than to the cut.
_DANGLING_TAIL = " \t,;:-–—&/+·|"

# --- break rules -------------------------------------------------------------

#: Separators that mark a real seam between an organisation and a sub-unit.
_STRONG_SEPS = (" - ", " – ", " — ", " / ")

#: Legal forms and fragments that must never open a line on their own — a line
#: starting "e.V." or "GmbH" reads as a fragment, not as part of the name.
_LEGAL_FORM = re.compile(
    r"^(e\.\s?V\.|e\.\s?K\.|gGmbH|GmbH|mbH|AG|KG|OHG|SE|KdöR|Co\.|&|/|\+)"
    r"(\s|$|[-–—,)])",
    re.IGNORECASE,
)

#: Prepositions and conjunctions. Ending a line on one of these is the classic
#: ragged-setting fault; German practice carries them to the next line.
_FUNCTION_WORDS = frozenset({
    "für", "und", "oder", "der", "die", "das", "des", "dem", "den", "im", "in",
    "von", "vom", "zur", "zum", "zu", "am", "an", "auf", "bei", "mit", "als",
    "aus", "über", "unter", "durch", "gegen", "ohne", "&", "-", "–", "/",
})

#: Consumed at a break: whitespace, an optional dash or slash that only joined
#: the two parts, then whitespace. Deliberately narrow so a trailing
#: Ergänzungsbindestrich ("Haltungs- und …") survives — stripping it corrupts
#: the name rather than merely reshaping it.
_SEP_RUN = re.compile(r"\s*[-–—/]?\s*")

# --- shape preferences -------------------------------------------------------
# The customer's rule is that each line runs longer than the one above it, "not
# 50/50" — a downward wedge. That matches ragged-setting practice: a long line
# followed by a short one leaves a widow and reads top-heavy. These are weighted
# penalties rather than filters, so a name with no ideal break still gets the
# least-bad arrangement instead of being truncated.
#
# PRIORITY, when the rules conflict — and on an 80mm field they regularly do,
# because few break positions fit at all:
#
#   1. the wedge          (_W_DECREASING)   — the customer's explicit rule
#   2. no stubby line     (_W_STUB)
#   3. first line in band (_W_OFF_BAND)
#   4. no orphan start    (_W_ORPHAN_START) — line opening "e.V." / "GmbH"
#   5. no dangling end    (_W_DANGLING_END) — line ending "und" / "für"
#
# Measured example of an unavoidable conflict: "Landesinnungsverband Fass- und
# Weinküferhandwerk Baden-Württemberg" has no arrangement that both forms a
# wedge and avoids ending a line on "und"; the wedge wins, by this order.

#: Share of the total width the first line should occupy.
BAND_LO, BAND_HI = 0.22, 0.45
#: A line shorter than this share of the field reads as a slip, not a choice.
_STUB_SHARE = 0.40

_W_DECREASING = 100.0    # a line shorter than the one above it
_W_STUB = 90.0           # a stubby line below the first
_W_OFF_BAND = 60.0       # first line outside the wedge band
_W_DANGLING_END = 40.0   # line ends on a preposition or conjunction
_W_ORPHAN_START = 40.0   # line opens with a legal form or a lone function word
_W_HYPHEN_END = 30.0     # line ends on a suspended compound ("Haltungs-")
_W_EXTRA_LINE = 25.0     # prefer fewer lines
_W_SHAPE = 10.0          # nudge towards the middle of the band
_W_WEAK_SEAM = 8.0       # broke at a plain space, not at a real separator


@dataclass(frozen=True)
class AddressField:
    """Geometry of the recipient address field, in points.

    Attributes:
        width: Usable line width (DIN 5008 field less its left inset).
        line_height: Leading of one recipient line.
        reserved_height: Fixed height of block + gap together. The body starts
            straight after it, so holding this constant is what keeps the body
            at the DIN 5008 position whatever the block contains.
        font: Font the recipient lines are set in.
        font_size: Size of those lines.
        max_name_lines: Lines a single company name may occupy. Two by
            design — three reads as a paragraph, not an addressee.
        overflow_width: Wider limit a line may borrow when the normal width
            would cost it text. 0 disables it.
    """

    width: float
    line_height: float
    reserved_height: float
    font: str
    font_size: float
    max_name_lines: int = 2
    window_height: float = 0.0
    overflow_width: float = 0.0

    @property
    def lines_by_reserve(self) -> int:
        """Lines the reserved height holds, leaving one blank line for the gap.

        Beyond this the gap would vanish and the body would be pushed down —
        the fault that puts the closing on page 2 under the wrong letterhead.
        """
        usable = self.reserved_height - self.line_height
        return max(1, int(usable // self.line_height))

    @property
    def lines_by_window(self) -> int:
        """Lines that still fall inside the envelope window, or 0 if unknown.

        A separate limit from :attr:`lines_by_reserve`, and usually the tighter
        one: the reserve protects the *body position*, the window decides
        whether the address can be **read through the envelope** at all.
        """
        if self.window_height <= 0:
            return 0
        return max(0, int(self.window_height // self.line_height))

    @property
    def max_lines(self) -> int:
        """Recipient lines the block may occupy — the tighter of both limits."""
        by_window = self.lines_by_window
        if by_window <= 0:
            return self.lines_by_reserve
        return max(1, min(self.lines_by_reserve, by_window))

    def text_width(self, text: str) -> float:
        """Rendered width of *text* in this field's font, in points.

        An unregistered font falls back to Helvetica metrics rather than
        aborting the letter.
        """
        try:
            return pdfmetrics.stringWidth(text, self.font, self.font_size)
        except Exception:
            return pdfmetrics.stringWidth(text, "Helvetica", self.font_size)

    def fits(self, text: str) -> bool:
        """Return True when *text* fits on one line of this field."""
        return self.text_width(text) <= self.width

    def widened(self) -> "AddressField":
        """Return the same field at :attr:`overflow_width`.

        Used for the second attempt at a name the normal width cannot hold.
        """
        return replace(self, width=self.overflow_width)


def clamp_to_one_line(text: str, field: AddressField) -> str:
    """Drop whole words from *text* until it renders within the field width.

    A single word too wide to fit is cut character-wise — there is no word
    boundary to fall back on. Used as the last resort, after
    :func:`fit_company_name` has failed to place the text on its allowed lines.

    Args:
        text: One address line.
        field: Field geometry.

    Returns:
        The longest prefix that fits, without a dangling separator.
    """
    text = (text or "").strip()
    if not text or field.fits(text):
        return text

    words = text.split()
    kept: List[str] = []
    for word in words:
        candidate = " ".join(kept + [word])
        if not field.fits(candidate):
            break
        kept.append(word)

    if kept:
        return " ".join(kept).rstrip(_DANGLING_TAIL)

    # A single word wider than the whole field.
    single = words[0]
    while single and not field.fits(single):
        single = single[:-1]
    return single.rstrip(_DANGLING_TAIL)


def _break_points(name: str) -> dict:
    """Return ``{offset: seam_priority}``; 0 = strong separator, 2 = plain space."""
    points: dict = {}
    for match in re.finditer(r"\s+", name):
        points[match.start()] = 2
    for match in re.finditer(r",\s+", name):
        points[match.end() - 1] = 1
    for match in re.finditer(r"\s+\(", name):
        points[match.start()] = 1
    for sep in _STRONG_SEPS:
        start = 0
        while (idx := name.find(sep, start)) != -1:
            points[idx] = 0
            start = idx + 1
    return points


def _slice(name: str, cuts: Sequence[int]) -> List[str]:
    """Split *name* at *cuts*, consuming only the separator run at each cut."""
    parts: List[str] = []
    prev = 0
    for cut in cuts:
        parts.append(name[prev:cut].rstrip())
        # _SEP_RUN can match the empty string, so it always matches.
        run = _SEP_RUN.match(name[cut:])
        prev = cut + (run.end() if run else 0)
    parts.append(name[prev:].strip())
    return parts


def _penalty(
    lines: Sequence[str],
    widths: Sequence[float],
    total: float,
    seams: Sequence[int],
    field: AddressField,
) -> float:
    """Score one arrangement of a name — lower is better.

    Args:
        lines: The candidate lines.
        widths: Their rendered widths.
        total: Rendered width of the whole name on one notional line.
        seams: Seam priority of each cut taken.
        field: Field geometry.

    Returns:
        A penalty; ``inf`` for an arrangement that must never be chosen.
    """
    score = _W_EXTRA_LINE * (len(lines) - 1)

    for i in range(len(widths) - 1):
        if widths[i] >= widths[i + 1]:
            score += _W_DECREASING * (1 + (widths[i] - widths[i + 1]) / total)

    for i, line in enumerate(lines):
        words = line.split()
        if not words:
            return float("inf")
        is_last = i == len(lines) - 1
        if i > 0 and widths[i] < _STUB_SHARE * field.width:
            score += _W_STUB * (_STUB_SHARE - widths[i] / field.width) / _STUB_SHARE
        if not is_last and line.endswith("-"):
            score += _W_HYPHEN_END
        if not is_last and words[-1].rstrip(",").lower() in _FUNCTION_WORDS:
            score += _W_DANGLING_END
        if i > 0:
            if _LEGAL_FORM.match(line):
                score += _W_ORPHAN_START
            elif len(words) == 1 and words[0].lower() in _FUNCTION_WORDS:
                score += _W_ORPHAN_START

    ratio = widths[0] / total
    if ratio < BAND_LO:
        # A stub first line is the worst shape of all — weight it up.
        score += _W_OFF_BAND * (BAND_LO - ratio) * 3
    elif ratio > BAND_HI:
        score += _W_OFF_BAND * (ratio - BAND_HI)
    score += _W_SHAPE * abs(ratio - (BAND_LO + BAND_HI) / 2)
    score += _W_WEAK_SEAM * sum(seams)
    return score


def fit_company_name(name: str, field: AddressField) -> List[str]:
    """Lay a company name out over one to ``field.max_name_lines`` (2) lines.

    Scraped association directories hold names of 150+ characters. Rather than
    cutting them at a fixed length, the name is broken at a sensible seam: the
    second line runs longer than the first, no line ends on a preposition or
    opens with a bare legal form, and strong separators (" - ", " / ") win over
    plain spaces. A third line is deliberately not offered — it reads as a
    paragraph rather than an addressee.

    Every candidate arrangement is scored — see the weights above — so a name
    with no ideal break still gets the least-bad shape rather than being cut.
    Only when even ``max_name_lines`` cannot hold it is the last line clamped.

    Args:
        name: Raw company name; internal whitespace is normalised.
        field: Field geometry.

    Returns:
        One or more lines, each fitting ``field.width``. Empty list for an
        empty name.
    """
    name = " ".join((name or "").split())
    if not name:
        return []
    if field.fits(name):
        return [name]

    points = _break_points(name)
    offsets = sorted(points)
    total = field.text_width(name)
    best: Optional[tuple] = None

    for n_lines in range(2, max(2, field.max_name_lines) + 1):
        for cuts in itertools.combinations(offsets, n_lines - 1):
            lines = _slice(name, cuts)
            if len(lines) != n_lines or any(not ln for ln in lines):
                continue
            widths = [field.text_width(ln) for ln in lines]
            if max(widths) > field.width:
                continue
            score = _penalty(lines, widths, total, [points[c] for c in cuts], field)
            if best is None or score < best[0]:
                best = (score, lines)

    if best is not None:
        return best[1]

    # The normal width cannot hold the name on its allowed lines. Before
    # cutting, try the wider limit: a complete name that may clip in a window
    # envelope beats a name that is certainly cut short. Only reached here, so
    # a name that fits the DIN field never borrows the extra width.
    if field.overflow_width > field.width:
        widened = fit_company_name(name, field.widened())
        if _content_words(" ".join(widened)) == _content_words(name):
            logger.info(
                f"Name used the overflow width "
                f"({field.overflow_width / MM:.0f}mm): {name[:60]!r}"
            )
            return widened

    # Nothing fits even then. Fill the lines greedily at the WIDEST available
    # width and clamp the last one: the name is being cut whatever happens, so
    # the only thing left to maximise is how much of it survives, and a cut at
    # the same width as every other long name keeps the block looking uniform.
    widest = field.widened() if field.overflow_width > field.width else field
    return _greedy_fill(name, widest)


def _greedy_fill(name: str, field: AddressField) -> List[str]:
    """Pack words line by line, clamping the final line. Last resort.

    Reached when no arrangement can hold the whole name. The scoring rules do
    not apply — there is no choice left to score, only how much of the name
    survives — so the words are packed as tightly as the width allows. The
    dangling-function-word rule is deliberately NOT enforced here: carrying a
    trailing "der" to the next line was measured to keep less of the name and
    leave a half-empty line, and the phrase reads on across the break anyway.
    The one rule kept is that no line ends on a separator, so the result reads
    "… e.V." rather than "… e.V. -".

    It is called at the widest width available, not the DIN one: the name is
    lost either way, so the choice is only how much of it survives, and cutting
    at the same width as every other long name keeps the block uniform.

    Args:
        name: The whole company name, whitespace already normalised.
        field: Field geometry.

    Returns:
        Up to ``field.max_name_lines`` lines, the last one clamped to width.
    """
    words = name.split()
    lines: List[str] = []
    current = ""
    for word in words:
        candidate = f"{current} {word}".strip()
        if current and not field.fits(candidate):
            lines.append(current)
            current = word
            if len(lines) == field.max_name_lines - 1:
                break
        else:
            current = candidate
    remainder = " ".join(words[sum(len(ln.split()) for ln in lines):])
    lines.append(clamp_to_one_line(remainder or current, field))

    # A line ending on the dash that joined two parts reads as a mistake.
    lines = [ln.rstrip(_DANGLING_TAIL) for ln in lines]

    # The name stops here, so a trailing conjunction has nothing to join to and
    # runs straight into the addressee line below: "… Technik und / Herr Meyer".
    # Only the last line — an inner one continues on the next.
    if lines:
        tail = lines[-1].split()
        while len(tail) > 1 and tail[-1].rstrip(",").lower() in _FUNCTION_WORDS:
            tail.pop()
        lines[-1] = " ".join(tail).rstrip(_DANGLING_TAIL)

    lines = [ln for ln in lines if ln]

    dropped = len(name) - sum(len(ln) for ln in lines)
    if dropped > 0:
        logger.info(
            f"Company name too long for {field.max_name_lines} address lines; "
            f"{dropped} characters cut from {name[:60]!r}"
        )
    return lines


def _content_words(text: str) -> List[str]:
    """Return the words of *text*, dropping tokens that are only separators.

    Used to tell a re-flowed line from a truncated one: :func:`_slice` consumes
    the dash of a " - " seam on purpose, so the words are what must match.
    """
    return [w for w in text.split() if w not in {"-", "–", "—", "/"}]


def fit_address_lines(
    lines: Sequence[str],
    field: AddressField,
    report: Optional[LetterReport] = None,
) -> List[str]:
    """Fit rendered recipient lines into the address field.

    Applied to the output of the address template, so it covers whichever line
    happens to be too long — usually the company name, sometimes a university
    institute posing as a street. Each over-wide line is laid out by
    :func:`fit_company_name`; the block as a whole is then capped at
    ``field.max_lines`` so it cannot push the body text down the page.

    Args:
        lines: Rendered address lines, in order.
        field: Field geometry.
        report: Collector for findings. Dropping a line or cutting a name is
            recorded there so the caller can decide whether to send at all,
            instead of the fault living only in the log.

    Returns:
        Non-empty lines, each fitting the field, at most ``field.max_lines``.
    """
    out: List[str] = []
    for line in lines:
        text = (line or "").strip()
        if not text:
            continue
        if field.fits(text):
            out.append(text)
            continue
        placed = fit_company_name(text, field)
        if report is not None:
            # Compare CONTENT, not length: breaking at " - " consumes the dash
            # by design, so a length test calls a perfectly good wrap a
            # truncation — it flagged 19% of the corpus that way.
            if _content_words(" ".join(placed)) != _content_words(text):
                report.warn(
                    "address_line_shortened",
                    "A recipient address line was too long for the address "
                    "field and had to be shortened",
                    text[:80],
                )
            elif any(not field.fits(ln) for ln in placed):
                # Printed in full by borrowing the overflow width — correct on
                # paper, but it reaches past the envelope window.
                report.info(
                    "address_line_overflow",
                    "A recipient line needed more than the DIN address field "
                    "width to print in full; it may clip in a window envelope",
                    text[:80],
                )
            elif len(placed) > 1:
                report.info(
                    "address_line_wrapped",
                    f"Recipient line laid out over {len(placed)} lines",
                    text[:80],
                )
        out.extend(placed)

    if len(out) > field.max_lines:
        dropped = out[field.max_lines:]
        out = out[:field.max_lines]
        if report is not None:
            # Losing a recipient line loses part of the postal address; the
            # letter would be undeliverable, so this must stop the send.
            report.error(
                "address_lines_dropped",
                f"The address block needs more lines than fit above the body "
                f"text ({field.max_lines} available); shorten address.txt in "
                f"the Company tab's Address Block editor",
                f"dropped: {' / '.join(dropped)}"[:160],
            )
        else:
            logger.warning(f"Address block truncated, dropped {dropped!r}")
    return out

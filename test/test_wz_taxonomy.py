#!/usr/bin/env python3
"""Unit tests for the WZ 2025 taxonomy and its catalog builder.

Offline only — every assertion runs against ``data/wz2025/catalog.json``.

Run:
    python -m pytest test/test_wz_taxonomy.py -v
"""

import json
import os
import re
import sys
import unicodedata

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import pytest  # noqa: E402

from shared.paths import get_resource_path  # noqa: E402
from shared import wz_catalog_build  # noqa: E402
from shared.wz_taxonomy import (  # noqa: E402
    LEAF_LEVEL,
    LEVEL_NAMES,
    WZ_VERSION,
    all_nodes,
    children,
    effective_leaf,
    get_node,
    is_leaf,
    is_passthrough,
    keywords,
    leaves,
    normalize_code,
    path,
    title_path,
)

# Codes named in the pilot spec: each must resolve to the documented
# Unterklasse. These are the contract between taxonomy and classifier.
KNOWN_CODES = {
    "70.20.0": "Unternehmensberatung",
    "66.22.1": "Tätigkeiten von Versicherungsmaklerinnen und -maklern",
    "82.20.0": "Call Centers",
    "66.19.2": "Vermittlung von Krediten",
}


# --------------------------------------------------------------------------
# Tree shape
# --------------------------------------------------------------------------

def test_catalog_declares_wz_2025():
    """The catalog on disk is WZ 2025 — never a WZ 2008 export."""
    with open(get_resource_path("data/wz2025/catalog.json"), encoding="utf-8") as fh:
        raw = json.load(fh)
    assert raw["version"] == WZ_VERSION == "WZ 2025"
    assert raw["archive"].startswith("wz2025_")


def test_level_counts_match_published_shape():
    """22 / 87 / 287 / 651 / 983 — the published size of WZ 2025."""
    counts = {}
    for node in all_nodes():
        counts[node.level] = counts.get(node.level, 0) + 1
    assert counts == wz_catalog_build.EXPECTED_LEVEL_COUNTS
    assert counts[LEAF_LEVEL] == 983


def test_leaves_are_the_closed_enum():
    """`leaves()` is exactly the level-5 set, with no duplicates."""
    leaf_codes = leaves()
    assert len(leaf_codes) == 983
    assert len(set(leaf_codes)) == 983
    assert all(is_leaf(code) for code in leaf_codes)


def test_every_node_reaches_a_section():
    """Walking parents from any node ends at a one-letter Abschnitt."""
    for node in all_nodes():
        chain = path(node.code)
        assert chain[-1] == node.code
        root = get_node(chain[0])
        assert root.level == 1 and len(root.code) == 1


def test_children_are_consistent_with_parents():
    """`children()` is the exact inverse of the stored parent link."""
    for node in all_nodes():
        for child in children(node.code):
            assert get_node(child).parent == node.code
        if node.is_leaf:
            assert children(node.code) == ()


def test_level_names_cover_every_level():
    """Each node reports a German level name."""
    assert set(LEVEL_NAMES) == {1, 2, 3, 4, 5}
    for node in all_nodes():
        assert node.level_name == LEVEL_NAMES[node.level]


# --------------------------------------------------------------------------
# Known codes from the pilot spec
# --------------------------------------------------------------------------

@pytest.mark.parametrize("code,title", sorted(KNOWN_CODES.items()))
def test_known_codes_resolve_to_expected_title(code, title):
    """The spec's reference codes exist and carry the documented title."""
    node = get_node(code)
    assert node is not None, f"{code} missing from catalog"
    assert node.title == title
    assert node.level == LEAF_LEVEL


def test_unternehmensberatung_path():
    """70.20.0 hangs under Abschnitt N via the 70.2 → 70.20 chain."""
    assert path("70.20.0") == ("N", "70", "70.2", "70.20", "70.20.0")
    assert title_path("70.20.0").endswith("Unternehmensberatung")


def test_sections_are_wz2025_lettering_not_wz2008():
    """Abschnitt letters moved between the editions — pin the WZ 2025 ones.

    In WZ 2008, 70.20.0 sat under M and 66.22.1 under K. In WZ 2025 the same
    activities are N and L, while M now means Grundstücks- und Wohnungswesen.
    A WZ 2008 catalog slipped in under the WZ 2025 filename would still look
    structurally sane, so the letters are asserted explicitly.
    """
    assert path("70.20.0")[0] == "N"
    assert path("66.22.1")[0] == "L"
    assert path("82.20.0")[0] == "O"
    assert get_node("M").title == "GRUNDSTÜCKS- UND WOHNUNGSWESEN"
    assert get_node("N").title.startswith("ERBRINGUNG VON WISSENSCHAFTLICHEN")


def test_known_codes_have_description_text():
    """Reference codes carry Erläuterung text for the embedding index."""
    for code in KNOWN_CODES:
        assert len(get_node(code).description) > 50


def test_description_omits_exclusions():
    """`description` is positive signal only — Ausschlüsse stay out of it."""
    node = get_node("70.20.0")
    assert node.excludes, "70.20.0 should have Ausschlüsse in the source"
    assert node.excludes not in node.description
    assert node.includes in node.description


# --------------------------------------------------------------------------
# Durchlaufende Positionen / effective_leaf
# --------------------------------------------------------------------------

def test_effective_leaf_collapses_passthrough_chain():
    """70.2 → 70.20 → 70.20.0 all mean Unternehmensberatung."""
    assert is_passthrough("70.2")
    assert is_passthrough("70.20")
    for code in ("70.2", "70.20", "70.20.0"):
        assert effective_leaf(code) == "70.20.0"


def test_effective_leaf_stops_at_a_real_branch():
    """A branching node resolves to itself, never to an arbitrary child."""
    assert len(children("66.22")) > 1
    assert not is_passthrough("66.22")
    assert effective_leaf("66.22") == "66.22"


def test_effective_leaf_is_idempotent_and_total():
    """Applying it twice changes nothing, and it terminates for every node."""
    for node in all_nodes():
        resolved = effective_leaf(node.code)
        assert resolved
        assert effective_leaf(resolved) == resolved


def test_effective_leaf_of_a_leaf_is_itself():
    """An Unterklasse has nothing left to collapse into."""
    for code in leaves():
        assert effective_leaf(code) == code


def test_passthrough_requires_a_single_same_titled_child():
    """A single child with a *different* title is not a pass-through."""
    for node in all_nodes():
        if is_passthrough(node.code):
            kids = children(node.code)
            assert len(kids) == 1
            assert get_node(kids[0]).title == node.title


# --------------------------------------------------------------------------
# normalize_code
# --------------------------------------------------------------------------

@pytest.mark.parametrize("raw,expected", [
    ("70.20.0", "70.20.0"),
    ("70200", "70.20.0"),      # digits-only, as models like to emit
    (" 70.20.0 ", "70.20.0"),
    ("70.20", "70.20"),
    ("7020", "70.20"),
    ("702", "70.2"),
    ("70", "70"),
    ("m", "M"),                # Abschnitt letter, any case
    ("M", "M"),
])
def test_normalize_code_accepts_known_forms(raw, expected):
    """Dotted and digits-only spellings map onto the canonical code."""
    assert normalize_code(raw) == expected


@pytest.mark.parametrize("raw", [
    None, "", "   ", "99.99.9", "abc", "70.20.7", "1", "Unternehmensberatung",
])
def test_normalize_code_rejects_non_codes(raw):
    """Anything not in the catalog normalises to "" — never a plausible fake."""
    assert normalize_code(raw) == ""


def test_normalize_code_validates_by_lookup_not_pattern():
    """A well-formed code absent from WZ 2025 is rejected.

    WZ 2008 and WZ 2025 share the code *shape*, so a pattern check would let a
    retired code through while it now means something else.
    """
    assert normalize_code("01.11.0")          # exists in WZ 2025
    assert normalize_code("96.09.9") == ""    # WZ 2008 shape, not in WZ 2025
    assert get_node("96.09.9") is None


def test_lookup_helpers_tolerate_unknown_codes():
    """Unknown input yields empty results rather than raising."""
    assert get_node("99.99.9") is None
    assert path("99.99.9") == ()
    assert children("99.99.9") == ()
    assert title_path("99.99.9") == ""
    assert effective_leaf("99.99.9") == ""
    assert keywords("99.99.9") == ()
    assert not is_leaf("99.99.9")


# --------------------------------------------------------------------------
# Stichwörter
# --------------------------------------------------------------------------

def test_every_leaf_has_search_words():
    """All 983 Unterklassen carry Destatis Stichwörter for the index build."""
    missing = [code for code in leaves() if not keywords(code)]
    assert missing == []


def test_keywords_are_sorted_and_unique():
    """Search words arrive deduplicated and in a stable order."""
    words = keywords("70.20.0")
    assert words
    assert list(words) == sorted(set(words))


# --------------------------------------------------------------------------
# Builder guards
# --------------------------------------------------------------------------

def test_builder_rejects_a_foreign_level_histogram():
    """A source that is not WZ 2025-shaped fails the build loudly."""
    rows = [["A", "1", "LAND- UND FORSTWIRTSCHAFT"] + [""] * 9]
    with pytest.raises(ValueError, match="unexpected level counts"):
        wz_catalog_build.build_nodes(rows)


def test_builder_rejects_duplicate_codes():
    """A repeated key means a corrupt export, not a mergeable node."""
    row = ["A", "1", "LAND- UND FORSTWIRTSCHAFT"] + [""] * 9
    with pytest.raises(ValueError, match="duplicate code"):
        wz_catalog_build.build_nodes([row, list(row)])


def test_builder_parent_derivation():
    """Parents come from the code prefix, Abteilungen from the open section."""
    assert wz_catalog_build._parent_code("A", 1, None) is None
    assert wz_catalog_build._parent_code("70", 2, "M") == "M"
    assert wz_catalog_build._parent_code("70.2", 3, "M") == "70"
    assert wz_catalog_build._parent_code("70.20", 4, "M") == "70.2"
    assert wz_catalog_build._parent_code("70.20.0", 5, "M") == "70.20"


def test_builder_rejects_division_before_section():
    """An Abteilung with no Abschnitt in scope cannot be attached."""
    with pytest.raises(ValueError, match="before any Abschnitt"):
        wz_catalog_build._parent_code("70", 2, None)


def test_builder_refuses_non_wz2025_members():
    """The WZ_2025- prefix guard keeps foreign editions out of the catalog."""
    class _FakeArchive:
        filename = "fake.zip"

        def namelist(self):
            return ["WZ_2008-DE-2024-01-01-Gliederung.csv"]

    with pytest.raises(ValueError, match="refusing non-WZ-2025 member"):
        wz_catalog_build._read_csv_member(_FakeArchive(), "Gliederung")


def test_builder_clean_collapses_whitespace():
    """Ragged export spacing normalises without losing list structure."""
    assert wz_catalog_build._clean("  Diese   Unterklasse  umfasst: -  Reis ") == (
        "Diese Unterklasse umfasst: - Reis"
    )
    assert wz_catalog_build._clean("") == ""


# --------------------------------------------------------------------------
# Cross-source validation
#
# catalog.json is built from the Klassifikationsserver CSV export. These checks
# hold it against two INDEPENDENT publications of the same classification:
#
#   * Destatis "Gliederung ... (WZ 2025)" xlsx — a separate publication of the
#     same office, produced by a different pipeline.
#   * Bundesagentur für Arbeit "Systematik WZ 2025" xlsx — a different
#     organisation entirely.
#
# A parsing bug, a truncated download, or a WZ 2008 file wearing a WZ 2025
# filename would have to fool all three the same way to slip through.
# --------------------------------------------------------------------------

openpyxl = pytest.importorskip("openpyxl")

_RAW = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
                    "data", "wz2025", "raw")

# A row is a classification entry only if its key has one of the five code
# shapes — drops sheet titles, column headers and "Erstellungsdatum:" footers.
_CODE_RE = re.compile(r"^([A-V]|\d{2}|\d{2}\.\d|\d{2}\.\d{2}|\d{2}\.\d{2}\.\d)$")


def _norm(text: object) -> str:
    """Normalise a spreadsheet cell for comparison.

    Args:
        text: Raw cell value.

    Returns:
        NFKC-normalised text with non-breaking spaces and runs of whitespace
        collapsed to single spaces.
    """
    flat = unicodedata.normalize("NFKC", str(text)).replace("\xa0", " ")
    return re.sub(r"\s+", " ", flat).strip()


def _catalog_titles() -> dict[str, str]:
    """Code → title as this repo's catalog has it.

    Returns:
        All 2030 positions.
    """
    return {node.code: _norm(node.title) for node in all_nodes()}


def _destatis_xlsx_titles() -> dict[str, str]:
    """Code → title from the Destatis Gliederung spreadsheet.

    Returns:
        Every code row of the "WZ 2025 Struktur" sheet.
    """
    path = os.path.join(_RAW, "wz2025_gliederung_nace_abweichungen.xlsx")
    sheet = openpyxl.load_workbook(path, data_only=True)["WZ 2025 Struktur"]
    return {_norm(code): _norm(title)
            for _level, code, title in sheet.iter_rows(min_row=2, values_only=True)
            if code and _CODE_RE.match(_norm(code))}


def _bundesagentur_xlsx_titles() -> dict[str, str]:
    """Code → title from the Bundesagentur für Arbeit spreadsheet.

    Returns:
        Every code row, merged across the five per-level sheets.
    """
    path = os.path.join(_RAW, "wz2025_bundesagentur_systematik.xlsx")
    book = openpyxl.load_workbook(path, data_only=True)
    merged: dict[str, str] = {}
    for name in ("Abschnitte", "Abteilungen", "Gruppen", "Klassen", "Unterklassen"):
        for code, title in book[name].iter_rows(min_row=2, values_only=True):
            if code and title and _CODE_RE.match(_norm(code)):
                merged[_norm(code)] = _norm(title)
    return merged


def test_code_set_matches_destatis_spreadsheet():
    """Same 2030 codes as the separate Destatis xlsx publication."""
    assert set(_catalog_titles()) == set(_destatis_xlsx_titles())


def test_titles_match_destatis_spreadsheet_exactly():
    """Every title agrees with the Destatis xlsx, character for character."""
    ours, theirs = _catalog_titles(), _destatis_xlsx_titles()
    assert [c for c in ours if ours[c] != theirs[c]] == []


def test_code_set_matches_bundesagentur_spreadsheet():
    """Same 2030 codes as the Bundesagentur für Arbeit publication."""
    assert set(_catalog_titles()) == set(_bundesagentur_xlsx_titles())


def test_titles_match_bundesagentur_below_section_level():
    """All 2008 sub-section titles agree with the Bundesagentur file.

    The 22 Abschnitt headings are excluded: that publication renders them in
    title case and shortens two of them (E drops "Wasserversorgung;", U writes
    "Haushaltspersonal"). Those are its own labelling choices, not a
    disagreement about the classification.
    """
    ours, theirs = _catalog_titles(), _bundesagentur_xlsx_titles()
    mismatched = [c for c in ours
                  if len(c) > 1 and ours[c] != theirs[c]]
    assert mismatched == []


def test_wz2008_structural_signatures_are_absent():
    """The tree has WZ 2025's shape, not WZ 2008's.

    WZ 2008 ended at Abschnitt U (21 sections) and had 839 Unterklassen; it
    also used K for finance and M for professional services. Any of these
    holding would mean the wrong edition is loaded.
    """
    sections = sorted(node.code for node in all_nodes() if node.level == 1)
    assert len(sections) == 22
    assert sections[0] == "A" and sections[-1] == "V"
    assert len(leaves()) == 983

    assert get_node("K").title.startswith("TELEKOMMUNIKATION")
    assert get_node("V").title.startswith("EXTERRITORIALE")

    # Codes that exist in WZ 2008 but were dissolved in WZ 2025.
    for retired in ("96.09.9", "63.99.0", "82.99.0"):
        assert get_node(retired) is None, f"{retired} is a WZ 2008 code"

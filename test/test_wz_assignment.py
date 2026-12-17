"""Per-profile WZ 2025 assignment: pure logic, profile.json and the controller.

Covers :mod:`shared.wz_assignment` (normalising, covering, chains, toggling,
multi-profile coverage), the ``wz`` section of ``profile.json`` through
``ProfileManager`` (round trip, corrupt file, copy and rename keep it) and
``ProfileWZController``.
"""
from __future__ import annotations

import json

import pytest

from controllers.profile_wz_controller import ProfileWZController
from shared import wz_taxonomy
from shared.profile_manager import ProfileConfigCorrupt, ProfileManager, ProfileStore
from shared.wz_assignment import (
    ERROR_CORRUPT_FILE,
    ERROR_MALFORMED,
    ERROR_UNKNOWN_CODES,
    ERROR_UNREADABLE,
    MATCH_ANY,
    MATCH_PRIMARY,
    WZAssignment,
    chain,
    coverage_by_node,
    covers,
    display_children,
    normalize_codes,
    parse_section,
    partial_nodes,
    toggle_code,
)

# =========================================================================
# Pure logic
# =========================================================================


def test_sections_are_the_22_roots():
    assert len(wz_taxonomy.sections()) == 22
    assert wz_taxonomy.sections()[0] == "A"


def test_normalize_drops_unknown_and_covered_codes_in_catalog_order():
    codes = normalize_codes(["70.20.0", "N", "6201.0", "99.99.9", "47.8", "47.81.0"])
    # 70.20.0 lies under N; 47.81.0 under 47.8; 99.99.9 is not WZ 2025.
    assert codes == ("47.8", "N")


def test_normalize_accepts_digit_forms():
    assert normalize_codes(["70200"]) == ("70.20.0",)


def test_covers_checks_the_node_and_its_ancestors():
    assert covers(["N"], "70.20.0")
    assert covers(["70.20.0"], "70.20.0")
    assert not covers(["70.20.0"], "70.2")
    assert not covers([], "N")


def test_chain_collapses_pass_through_levels():
    assert chain("70.2") == ("70.2", "70.20", "70.20.0")
    assert chain("29.1") == ("29.1", "29.10")  # 29.10 branches
    assert chain("N") == ("N",)
    assert chain("bogus") == ()


def test_display_children_are_chain_heads():
    assert display_children(None) == wz_taxonomy.sections()
    assert "70.2" in display_children("70")
    assert display_children("70.2") == ()  # the chain ends in a leaf
    assert display_children("29.1") == ("29.10.1", "29.10.2")


def test_only_an_absent_or_empty_code_list_means_no_restriction():
    assert parse_section(None) == WZAssignment()
    assert parse_section({}) == WZAssignment()
    assert parse_section({"codes": [], "match": MATCH_ANY}) == WZAssignment((), MATCH_ANY)
    assert not parse_section({"codes": []}).is_active


def test_a_damaged_section_fails_closed():
    for raw, error in (
        ("junk", ERROR_MALFORMED),
        ({"codes": "N", "match": "weird"}, ERROR_MALFORMED),
        ({"codes": {"N": 1}}, ERROR_MALFORMED),
        ({"codes": ["45.20", "x"], "match": MATCH_ANY}, ERROR_UNKNOWN_CODES),
    ):
        assignment = parse_section(raw)
        assert assignment.error == error and assignment.codes == ()
        assert not assignment.is_valid and assignment.is_active
    # Some known codes: the unknown ones are dropped, the rest stays valid.
    assert parse_section({"codes": ["N", "x"], "match": MATCH_ANY}) == WZAssignment(
        ("N",), MATCH_ANY)


def test_toggle_on_absorbs_descendants():
    assert toggle_code(["70.20.0", "62"], "N", True) == normalize_codes(["N", "62"])


def test_toggle_off_removes_the_whole_chain():
    assert toggle_code(["70.20", "62"], "70.2", False) == ("62",)


def test_toggle_off_under_an_ancestor_carves_the_row_out():
    codes = toggle_code(["N"], "70.2", False)
    assert not covers(codes, "70.20.0")
    assert covers(codes, "70.1")
    assert covers(codes, "71")
    assert "N" not in codes


def test_coverage_and_partial_nodes_across_profiles():
    assignments = {"p1": WZAssignment(("N",)), "p2": WZAssignment(("70.20.0",))}
    coverage = coverage_by_node(assignments)
    assert coverage["70.20.0"] == {"p1", "p2"}
    assert coverage["70"] == {"p1"}
    assert "M" not in coverage
    partial = partial_nodes(assignments)
    assert partial["70"] == {"p2"}
    assert partial["N"] == {"p2"}
    assert "70.20.0" not in partial


# =========================================================================
# profile.json and the controller
# =========================================================================


@pytest.fixture()
def manager(tmp_path):
    mgr = ProfileManager(config=None, template_loader=None, store=ProfileStore(tmp_path))
    mgr._store.write_json("Firma", {"id": "uuid-firma", "app_title": "X"})
    return mgr


def test_a_profile_without_the_section_has_no_restriction(manager):
    assert manager.get_wz_assignment("Firma") == WZAssignment((), MATCH_PRIMARY)


def test_save_round_trips_and_keeps_other_sections(manager, tmp_path):
    saved = manager.save_wz_assignment("Firma", ["70.20.0", "N"], MATCH_ANY)
    assert saved == WZAssignment(("N",), MATCH_ANY)
    on_disk = json.loads((tmp_path / "Firma" / "profile.json").read_text(encoding="utf-8"))
    assert on_disk["wz"] == {"codes": ["N"], "match": "any"}
    assert on_disk["app_title"] == "X" and on_disk["id"] == "uuid-firma"
    assert manager.get_wz_assignment("Firma") == saved


def test_save_refuses_an_unknown_match_mode(manager):
    with pytest.raises(ValueError):
        manager.save_wz_assignment("Firma", ["N"], "sometimes")


def test_save_refuses_a_corrupt_profile(manager, tmp_path):
    (tmp_path / "Firma" / "profile.json").write_text("{broken", encoding="utf-8")
    with pytest.raises(ProfileConfigCorrupt):
        manager.save_wz_assignment("Firma", ["N"], MATCH_PRIMARY)


def test_rename_keeps_the_section(manager, tmp_path):
    manager.save_wz_assignment("Firma", ["62"], MATCH_PRIMARY)
    manager._store.rename("Firma", "Neu")
    assert manager.get_wz_assignment("Neu").codes == ("62",)


def test_controller_toggles_by_profile_id(manager):
    ctrl = ProfileWZController(manager)
    assert ctrl.toggle("uuid-firma", "70.2", True).codes == ("70.2",)
    assert ctrl.set_match("uuid-firma", MATCH_ANY) == WZAssignment(("70.2",), MATCH_ANY)
    assert ctrl.toggle("uuid-firma", "70.2", False).codes == ()
    assert ctrl.all_assignments() == {"uuid-firma": WZAssignment((), MATCH_ANY)}
    assert ctrl.get("no-such-id") == WZAssignment()
    with pytest.raises(ValueError):
        ctrl.set("no-such-id", ["N"], MATCH_PRIMARY)


def test_a_corrupt_profile_file_selects_nothing(manager, tmp_path):
    manager.save_wz_assignment("Firma", ["62"], MATCH_PRIMARY)
    (tmp_path / "Firma" / "profile.json").write_text("{broken", encoding="utf-8")
    assignment = manager.get_wz_assignment("Firma")
    assert assignment.error == ERROR_CORRUPT_FILE and assignment.is_active
    # Recovered from the .bak, which predates the WZ save: still untrusted.
    assert (tmp_path / "Firma" / "profile.json.bak").is_file()
    (tmp_path / "Firma" / "profile.json.bak").unlink()
    assert manager.get_wz_assignment("Firma").error == ERROR_CORRUPT_FILE
    # The user's fix: assigning a code writes a healthy file again.
    (tmp_path / "Firma" / "profile.json").write_text('{"id": "uuid-firma"}', encoding="utf-8")
    assert manager.get_wz_assignment("Firma").is_valid


def test_a_hand_edited_unknown_code_list_selects_nothing(manager, tmp_path):
    path = tmp_path / "Firma" / "profile.json"
    data = json.loads(path.read_text(encoding="utf-8"))
    data["wz"] = {"codes": ["45.20"], "match": "primary"}  # WZ 2008, gone in 2025
    path.write_text(json.dumps(data), encoding="utf-8")
    assert manager.get_wz_assignment("Firma").error == ERROR_UNKNOWN_CODES


def test_save_refuses_codes_that_are_all_unknown(manager):
    with pytest.raises(ValueError):
        manager.save_wz_assignment("Firma", ["45.20"], MATCH_PRIMARY)


def test_the_controller_never_turns_a_broken_assignment_into_all_industries(manager, tmp_path):
    path = tmp_path / "Firma" / "profile.json"
    data = json.loads(path.read_text(encoding="utf-8"))
    data["wz"] = "junk"
    path.write_text(json.dumps(data), encoding="utf-8")
    ctrl = ProfileWZController(manager)
    with pytest.raises(ValueError):
        ctrl.set_match("uuid-firma", MATCH_ANY)
    with pytest.raises(ValueError):
        ctrl.toggle("uuid-firma", "N", False)
    assert ctrl.get("uuid-firma").error == ERROR_MALFORMED
    # Assigning a code is the user's explicit fix.
    assert ctrl.toggle("uuid-firma", "N", True) == WZAssignment(("N",), MATCH_PRIMARY)


def test_the_controller_fails_closed_when_reading_raises(manager, monkeypatch):
    def broken(_name):
        raise OSError("disk gone")
    monkeypatch.setattr(manager, "get_wz_assignment", broken)
    ctrl = ProfileWZController(manager)
    assert ctrl.get("uuid-firma").error == ERROR_UNREADABLE
    assert ctrl.all_assignments()["uuid-firma"].error == ERROR_UNREADABLE

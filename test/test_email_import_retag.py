#!/usr/bin/env python3
"""Moving already-known companies to an e-mail import's source.

The customer imported 3,353 call-centre addresses with the source "Alte
Callcenter": 305 became new companies, 1,314 were already in the database and
kept their old source (mostly ``osm``) — so the campaign filter for "Alte
Callcenter" found 305 of the customer's call centres instead of 1,619.

``companies.source`` holds one value, so the fix replaces it, and only where
the user agrees: bulk map extracts (``osm*``, ``overture``) are pre-ticked,
every other source is the user's call. Covered here:

* the grouping and the bulk rule (pure);
* the dialog pre-ticks exactly the bulk groups;
* the tab writes the chosen companies with their stored old source as the
  guard, records them for undo, and the undo gives the old source back;
* a test run changes nothing;
* PostgreSQL: the guarded UPDATE leaves a row alone whose source changed in
  between, and round-trips an empty source.

Run:
    python -m pytest test/test_email_import_retag.py -v
"""
from __future__ import annotations

import json
import os
import sys

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import pytest  # noqa: E402

from shared.email_leads import (  # noqa: E402
    SourceGroup,
    group_existing_by_source,
    is_bulk_source,
)

QtWidgets = pytest.importorskip("PyQt6.QtWidgets")
_APP = QtWidgets.QApplication.instance() or QtWidgets.QApplication([])


# ---------------------------------------------------------------------------
# Pure: bulk rule and grouping
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("source", [
    "osm", "OSM", "osm_medical", "osm_tourism", "overture", " overture ",
])
def test_map_extracts_are_bulk(source):
    assert is_bulk_source(source)


@pytest.mark.parametrize("source", [
    None, "", "verbaende Leads", "inqa-coaches", "osmo-beispiel-liste",
    "discovery:versicherer-deutschland", "Alte Callcenter",
])
def test_chosen_lists_are_not_bulk(source):
    assert not is_bulk_source(source)


def test_grouping_largest_first_and_without_the_target_source():
    existing = {
        1: "osm", 2: "osm", 3: "osm",
        4: "verbaende Leads",
        5: "overture", 6: "overture",
        7: "alte callcenter",       # already there, case aside
        8: None, 9: "  ",           # both count as "no source"
    }

    groups = group_existing_by_source(existing, "Alte Callcenter")

    assert [(g.source, g.ids, g.bulk) for g in groups] == [
        ("osm", [1, 2, 3], True),
        (None, [8, 9], False),
        ("overture", [5, 6], True),
        ("verbaende Leads", [4], False),
    ]


def test_rerunning_the_same_list_offers_nothing():
    assert group_existing_by_source({1: "Alte Callcenter"}, "Alte Callcenter") == []
    assert group_existing_by_source({}, "Alte Callcenter") == []


# ---------------------------------------------------------------------------
# Dialog
# ---------------------------------------------------------------------------

def test_the_dialog_preticks_only_the_bulk_groups():
    from ui.dialogs.retag_sources_dialog import RetagSourcesDialog

    groups = [
        SourceGroup("osm", [1, 2], True),
        SourceGroup("verbaende Leads", [3], False),
        SourceGroup("overture", [4], True),
    ]
    dialog = RetagSourcesDialog(groups, "Alte Callcenter")

    assert [g.source for g in dialog.chosen_groups()] == ["osm", "overture"]
    dialog._boxes[1].setChecked(True)
    dialog._boxes[0].setChecked(False)
    assert [g.source for g in dialog.chosen_groups()] == [
        "verbaende Leads", "overture",
    ]


# ---------------------------------------------------------------------------
# Tab: offer, write, undo
# ---------------------------------------------------------------------------

class FakeDB:
    """The tab's DB surface, recording every write."""

    def __init__(self, sources: dict):
        self.sources = dict(sources)
        self.replaced: list[list] = []
        self.deleted: list[list] = []

    @property
    def companies(self):
        """This fake also plays the ``db.companies`` repository."""
        return self

    def get_distinct_values(self, column, pattern, limit):
        return []

    def replace_company_sources(self, changes):
        self.replaced.append(list(changes))
        changed = []
        for company_id, old, new in changes:
            if company_id in self.sources and self.sources[company_id] == old:
                self.sources[company_id] = new
                changed.append(company_id)
        return sorted(changed)

    def delete_imported_companies(self, ids):
        self.deleted.append(list(ids))
        return len(ids), 0


@pytest.fixture
def tab_env(tmp_path, monkeypatch):
    """An EmailImportTab with silent message boxes and a scripted dialog."""
    import ui.tabs.email_import_tab as mod

    monkeypatch.setattr(mod, "get_app_data_dir", lambda: tmp_path)
    box = QtWidgets.QMessageBox
    monkeypatch.setattr(box, "information", staticmethod(lambda *a, **k: None))
    monkeypatch.setattr(box, "critical", staticmethod(lambda *a, **k: None))
    monkeypatch.setattr(
        box, "question",
        staticmethod(lambda *a, **k: box.StandardButton.Yes),
    )
    shown: list[list] = []

    class ScriptedDialog:
        """Accepts with the pre-ticked groups, as a user pressing Enter would."""

        def __init__(self, groups, new_source, parent=None):
            shown.append(list(groups))
            self._groups = groups

        def exec(self):
            return QtWidgets.QDialog.DialogCode.Accepted

        def chosen_groups(self):
            return [g for g in self._groups if g.bulk]

    monkeypatch.setattr(mod, "RetagSourcesDialog", ScriptedDialog)

    def make(db):
        return mod.EmailImportTab(db, config=None)

    return make, shown, tmp_path / mod._UNDO_FILE


def _stats(existing, ids=(), dry_run=False):
    return {
        "imported": len(ids), "ids": list(ids), "source": "Alte Callcenter",
        "read": 10, "report": [], "dry_run": dry_run, "existing": existing,
    }


def test_the_tab_moves_the_chosen_companies_and_undo_moves_them_back(tab_env):
    make, shown, undo_file = tab_env
    # " osm" with a stray space: the guard must use the stored value as read.
    existing = {7: " osm", 8: "overture", 9: "verbaende Leads"}
    db = FakeDB(existing)
    tab = make(db)

    tab._on_finished(_stats(existing, ids=[100, 101]))

    assert len(shown) == 1
    assert db.replaced == [[
        (7, " osm", "Alte Callcenter"),
        (8, "overture", "Alte Callcenter"),
    ]]
    assert db.sources == {
        7: "Alte Callcenter", 8: "Alte Callcenter", 9: "verbaende Leads",
    }
    record = json.loads(undo_file.read_text(encoding="utf-8"))
    assert record["ids"] == [100, 101]
    assert record["retagged"] == [[7, " osm"], [8, "overture"]]
    assert tab._undo_btn.isEnabled()

    tab._on_undo()

    assert db.deleted == [[100, 101]]
    assert db.sources == existing
    assert not undo_file.exists()


def test_undo_does_not_overwrite_a_source_changed_since(tab_env):
    make, _shown, _undo = tab_env
    db = FakeDB({7: "osm"})
    tab = make(db)
    tab._on_finished(_stats({7: "osm"}))
    db.sources[7] = "Messe 2027"          # someone re-labelled it meanwhile

    tab._on_undo()

    assert db.sources[7] == "Messe 2027"


def test_a_run_with_only_known_companies_is_still_undoable(tab_env):
    make, _shown, undo_file = tab_env
    db = FakeDB({7: "osm"})
    tab = make(db)

    tab._on_finished(_stats({7: "osm"}))

    record = json.loads(undo_file.read_text(encoding="utf-8"))
    assert record["ids"] == []
    assert record["retagged"] == [[7, "osm"]]
    assert tab._read_undo_record() is not None


def test_a_test_run_changes_no_source(tab_env):
    make, shown, undo_file = tab_env
    db = FakeDB({7: "osm"})
    tab = make(db)

    tab._on_finished(_stats({7: "osm"}, dry_run=True))

    assert shown == []
    assert db.replaced == []
    assert not undo_file.exists()


def test_nothing_to_offer_shows_no_dialog(tab_env):
    make, shown, _undo = tab_env
    db = FakeDB({7: "Alte Callcenter"})
    tab = make(db)

    tab._on_finished(_stats({7: "Alte Callcenter"}))

    assert shown == []
    assert db.replaced == []


def test_an_old_undo_record_without_retagged_still_works(tab_env):
    make, _shown, undo_file = tab_env
    undo_file.parent.mkdir(parents=True, exist_ok=True)
    undo_file.write_text(json.dumps({
        "imported_at": "2026-10-20T10:00:00", "source": "x", "ids": [5],
    }), encoding="utf-8")
    db = FakeDB({})
    tab = make(db)

    tab._on_undo()

    assert db.deleted == [[5]]
    assert db.replaced == [[]]


# ---------------------------------------------------------------------------
# PostgreSQL: the guarded UPDATE
# ---------------------------------------------------------------------------

@pytest.fixture()
def pg_db(pg_database):
    """A connected manager on a throwaway database with a few companies."""
    from database.connection import Database

    manager = Database(pg_database())
    assert manager.connect(quiet=True)
    cur = manager.conn.cursor()
    cur.execute("CREATE TABLE companies (id SERIAL PRIMARY KEY, source TEXT)")
    cur.execute(
        "INSERT INTO companies (source) VALUES "
        "('osm'), ('overture'), (NULL), ('verbaende Leads')"
    )
    manager.conn.commit()
    cur.close()
    yield manager
    manager.conn.close()


def test_pg_reads_sources_and_skips_missing_ids(pg_db):
    assert pg_db.companies.get_company_sources([1, 3, 99]) == {1: "osm", 3: None}
    assert pg_db.companies.get_company_sources([]) == {}


def test_pg_replace_is_guarded_by_the_old_value(pg_db):
    changed = pg_db.companies.replace_company_sources([
        (1, "osm", "Alte Callcenter"),
        (2, "osm", "Alte Callcenter"),        # stale guard: it is overture
        (3, None, "Alte Callcenter"),
        (99, "osm", "Alte Callcenter"),       # gone
    ])

    assert changed == [1, 3]
    assert pg_db.companies.get_company_sources([1, 2, 3, 4]) == {
        1: "Alte Callcenter", 2: "overture", 3: "Alte Callcenter",
        4: "verbaende Leads",
    }

    restored = pg_db.companies.replace_company_sources([
        (1, "Alte Callcenter", "osm"),
        (3, "Alte Callcenter", None),
    ])
    assert restored == [1, 3]
    assert pg_db.companies.get_company_sources([1, 3]) == {1: "osm", 3: None}
    assert pg_db.companies.replace_company_sources([]) == []

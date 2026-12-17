"""Frontend (UI) tests for the OSM import tab in EnrichmentDialog.

Uses QApplication + QTest to interact with the dialog without starting real workers.
All Overpass / DB calls are mocked so the dialog tests run offline and
instantly; the osm_id queries run on PostgreSQL (the ``pg_app_db`` fixture) and
are skipped without a server.
"""

import sys
import os
from unittest.mock import MagicMock, patch


sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

# PyQt6 requires a QApplication before any widget is created
from PyQt6.QtWidgets import QApplication

_app = QApplication.instance() or QApplication(sys.argv)


from database.connection import Database  # noqa: E402
from ui.enrichment_dialog import EnrichmentDialog  # noqa: E402
from workers.enrichment_worker import EnrichmentMode, EnrichmentConfig  # noqa: E402
from workers.osm_import_worker import OsmImportConfig  # noqa: E402


# ============================================================================
# Fixtures
# ============================================================================

def _make_db() -> MagicMock:
    """Return a stand-in for the database: the dialog tests never query it."""
    return MagicMock(spec=Database)


def _execute(db: Database, sql: str, params: tuple = ()) -> list[tuple]:
    """Run one statement on the manager's connection, commit, return its rows."""
    with db.conn.cursor() as cur:
        cur.execute(sql, params)
        rows = cur.fetchall() if cur.description else []
    db.conn.commit()
    return rows


def _make_dialog(db=None) -> EnrichmentDialog:
    """Return an EnrichmentDialog with a mock DB (no parent, no Gemini key)."""
    db = db or _make_db()
    dlg = EnrichmentDialog(db_manager=db)
    return dlg


# ============================================================================
# TestEnrichmentDialogOsmTab
# ============================================================================

# The OSM-ID backfill button no longer lives in this dialog: the feature moved
# to EnrichmentMode.OSM_ID_BACKFILL, driven from the AI Enricher tab, and is
# covered by TestEnrichmentConfigOsmIdBackfill below.
class TestEnrichmentDialogOsmTab:
    """Tests for the OSM Import tab structure and UI behaviour."""

    def test_osm_tab_exists(self):
        """The dialog must have a tab named 'OSM Import' (or similar)."""
        dlg = _make_dialog()
        tab_widget = dlg.findChild(__import__("PyQt6.QtWidgets", fromlist=["QTabWidget"]).QTabWidget)
        assert tab_widget is not None, "No QTabWidget found in EnrichmentDialog"

        tab_texts = [tab_widget.tabText(i) for i in range(tab_widget.count())]
        assert any("OSM" in t or "osm" in t.lower() or "Import" in t for t in tab_texts), (
            f"No OSM tab found. Tabs: {tab_texts}"
        )

    def test_run_button_exists_and_enabled(self):
        """Run import button is present and enabled when no worker is active."""
        dlg = _make_dialog()
        assert hasattr(dlg, "_osm_run_btn")
        assert dlg._osm_run_btn.isEnabled()

    def test_stop_button_disabled_initially(self):
        """Stop button must be disabled when no import is running."""
        dlg = _make_dialog()
        assert hasattr(dlg, "_osm_stop_btn")
        assert not dlg._osm_stop_btn.isEnabled()

    def test_osm_config_built_from_ui(self):
        """OsmImportConfig is constructed correctly from the UI field values."""
        dlg = _make_dialog()

        # Set PLZ list
        dlg._osm_plz.setPlainText("10115\n20095")
        # Set country
        dlg._osm_country.setText("DE")
        # Set delay
        dlg._osm_delay.setValue(5)
        # Ensure skip_existing is checked
        dlg._osm_skip_existing.setChecked(True)

        # Check at least one category is checked
        assert any(chk.isChecked() for chk in dlg._osm_cat_checks.values()), (
            "At least one category should be checked by default"
        )

        # Parse PLZ the same way _on_run_osm() does
        plz_raw = dlg._osm_plz.toPlainText()
        plz_list = [
            p.strip()
            for p in plz_raw.replace("\n", ",").split(",")
            if p.strip() and p.strip().isdigit() and len(p.strip()) <= 5
        ]
        assert plz_list == ["10115", "20095"]

        config = OsmImportConfig(
            plz_list=plz_list,
            country=dlg._osm_country.text().strip().upper(),
            delay=float(dlg._osm_delay.value()),
            skip_existing=dlg._osm_skip_existing.isChecked(),
        )
        assert config.plz_list == ["10115", "20095"]
        assert config.country == "DE"
        assert config.delay == 5.0
        assert config.skip_existing is True

    def test_run_btn_disabled_during_import(self):
        """Run and Backfill buttons are disabled while an OSM import is in progress."""
        dlg = _make_dialog()

        # Simulate a running worker by patching OsmImportWorker.start
        mock_worker = MagicMock()
        mock_worker.isRunning.return_value = True

        with patch("ui.enrichment_dialog.OsmImportWorker") as MockClass:
            # Make constructor return our mock; start() is a no-op
            MockClass.return_value = mock_worker
            mock_worker.progress = MagicMock()
            mock_worker.progress.connect = MagicMock()
            mock_worker.log_line = MagicMock()
            mock_worker.log_line.connect = MagicMock()
            mock_worker.stats_updated = MagicMock()
            mock_worker.stats_updated.connect = MagicMock()
            mock_worker.finished = MagicMock()
            mock_worker.finished.connect = MagicMock()

            dlg._osm_plz.setPlainText("10115")
            dlg._osm_country.setText("")

            # Make sure at least one category is selected
            for chk in dlg._osm_cat_checks.values():
                chk.setChecked(True)
                break

            dlg._on_run_osm()

        # After _on_run_osm(), run button must be disabled
        assert not dlg._osm_run_btn.isEnabled(), "Run button should be disabled during import"
        assert dlg._osm_stop_btn.isEnabled(), "Stop button should be enabled during import"

    def test_country_field_max_length_2(self):
        """Country input must reject more than 2 characters."""
        dlg = _make_dialog()
        assert dlg._osm_country.maxLength() == 2


# ============================================================================
# TestEnrichmentConfigOsmIdBackfill
# ============================================================================

class TestEnrichmentConfigOsmIdBackfill:
    """Unit tests for the OSM_ID_BACKFILL mode in EnrichmentConfig."""

    def test_mode_value(self):
        assert EnrichmentMode.OSM_ID_BACKFILL.value == "osm_id_backfill"

    def test_config_accepts_backfill_mode(self):
        config = EnrichmentConfig(mode=EnrichmentMode.OSM_ID_BACKFILL)
        assert config.mode == EnrichmentMode.OSM_ID_BACKFILL

    def test_worker_run_dispatches_backfill(self):
        """EnrichmentWorker.run() calls _run_osm_id_backfill for the backfill mode."""
        from workers.enrichment_worker import EnrichmentWorker

        from workers.worker_base import WorkerBase

        db = _make_db()
        config = EnrichmentConfig(mode=EnrichmentMode.OSM_ID_BACKFILL)
        worker = EnrichmentWorker(config, db)

        with patch.object(WorkerBase, "open_own_db", staticmethod(lambda shared: shared)), \
                patch.object(worker, "_run_osm_id_backfill") as mock_backfill:
            worker.run()
            mock_backfill.assert_called_once()


# ============================================================================
# TestGetCompaniesWithoutOsmId
# ============================================================================

class TestGetCompaniesWithoutOsmId:
    """Tests for CompaniesRepository.get_companies_without_osm_id()."""

    def test_returns_only_osm_source_without_id(self, pg_app_db):
        db = pg_app_db
        # OSM company WITHOUT osm_id — should appear
        _execute(
            db,
            "INSERT INTO companies (name, plz, source) VALUES (%s, %s, %s)",
            ("Firma A", "10115", "osm"),
        )
        # OSM company WITH osm_id — should NOT appear
        _execute(
            db,
            "INSERT INTO companies (name, plz, source, osm_id) VALUES (%s, %s, %s, %s)",
            ("Firma B", "20095", "osm", 12345),
        )
        # Non-OSM company — should NOT appear
        _execute(
            db,
            "INSERT INTO companies (name, plz, source) VALUES (%s, %s, %s)",
            ("Firma C", "30159", "manual"),
        )

        result = db.companies.get_companies_without_osm_id()
        assert len(result) == 1
        assert result[0]["name"] == "Firma A"

    def test_returns_empty_when_all_have_osm_id(self, pg_app_db):
        db = pg_app_db
        _execute(
            db,
            "INSERT INTO companies (name, plz, source, osm_id) VALUES (%s, %s, %s, %s)",
            ("Firma X", "10117", "osm", 999),
        )
        assert db.companies.get_companies_without_osm_id() == []

    def test_excludes_companies_without_plz(self, pg_app_db):
        """Companies with NULL plz are excluded — can't query Overpass without PLZ."""
        db = pg_app_db
        _execute(
            db,
            "INSERT INTO companies (name, source) VALUES (%s, %s)",
            ("Firma NoPLZ", "osm"),
        )
        assert db.companies.get_companies_without_osm_id() == []


# ============================================================================
# TestSetCompanyOsmId
# ============================================================================

class TestSetCompanyOsmId:
    """Tests for CompaniesRepository.set_company_osm_id()."""

    def test_sets_osm_id(self, pg_app_db):
        db = pg_app_db
        [(row_id,)] = _execute(
            db, "INSERT INTO companies (name, source) VALUES (%s, %s) RETURNING id", ("Firma", "osm")
        )

        db.companies.set_company_osm_id(row_id, 77777)

        assert _execute(db, "SELECT osm_id FROM companies WHERE id = %s", (row_id,)) == [(77777,)]

    def test_no_error_when_disconnected(self):
        """set_company_osm_id without a connection neither raises nor opens one."""
        db = Database({})  # conn = None
        with patch("database.connection.psycopg2.connect",
                   side_effect=AssertionError("must not connect")) as connect:
            db.companies.set_company_osm_id(1, 42)  # should be a silent no-op
        connect.assert_not_called()
        assert db.conn is None

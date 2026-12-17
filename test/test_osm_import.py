"""Backend tests for OSM import: _parse_element() and upsert_company_from_osm().

The upsert tests run on PostgreSQL (the ``pg_app_db`` fixture, the app's full
schema) and are skipped without a server.
"""

import sys
import os
from dataclasses import dataclass, field
from typing import Optional

# Add project root to path so imports work without installing the package
sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from database.connection import Database


# ============================================================================
# MOCK OSM ELEMENT (replaces overpy Node/Way in tests)
# ============================================================================

@dataclass
class MockElement:
    """Minimal overpy Node/Way substitute for unit tests."""

    id: int
    tags: dict = field(default_factory=dict)


# ============================================================================
# HELPERS
# ============================================================================

def _rows(db: Database, sql: str, params: tuple = ()) -> list[tuple]:
    """Run a query on the manager's connection and return all rows."""
    with db.conn.cursor() as cur:
        cur.execute(sql, params)
        rows = cur.fetchall()
    db.conn.commit()
    return rows


def _parse(element: MockElement, country: str = "DE") -> Optional[dict]:
    """Call ``_parse_element`` on a properly constructed worker.

    Built through ``__init__`` rather than ``__new__``: ``_parse_element`` reads
    instance state (``_gov_wanted``), and touching an attribute on a QObject
    whose ``__init__`` never ran raises "super-class __init__() … was never
    called". The constructor needs no QApplication and starts no thread.
    """
    from workers.osm_import_worker import OsmImportConfig, OsmImportWorker

    worker = OsmImportWorker(OsmImportConfig(country=country), db=None)
    return worker._parse_element(element, country)


# ============================================================================
# TestParseElement
# ============================================================================

class TestParseElement:
    """Tests for OsmImportWorker._parse_element()."""

    def test_osm_id_included(self):
        el = MockElement(id=123456, tags={"name": "Bäckerei Müller", "addr:postcode": "80331"})
        result = _parse(el)
        assert result is not None
        assert result["osm_id"] == 123456

    def test_missing_name_returns_none(self):
        el = MockElement(id=1, tags={"addr:postcode": "10115"})
        result = _parse(el)
        assert result is None

    def test_country_fallback_to_search_param(self):
        """When addr:country is absent, fallback to the search_country arg."""
        el = MockElement(id=2, tags={"name": "Firma GmbH"})
        result = _parse(el, country="AT")
        assert result["country"] == "AT"

    def test_country_from_osm_tag_overrides_fallback(self):
        el = MockElement(id=3, tags={"name": "Firma GmbH", "addr:country": "CH"})
        result = _parse(el, country="DE")
        assert result["country"] == "CH"

    def test_industry_shop(self):
        el = MockElement(id=4, tags={"name": "Laden", "shop": "bakery"})
        result = _parse(el)
        assert result["industry"] == "Einzelhandel: bakery"

    def test_industry_office(self):
        el = MockElement(id=5, tags={"name": "Versicherungsbüro Meyer", "office": "insurance"})
        result = _parse(el)
        assert result["industry"] == "Büro: insurance"

    def test_legal_office_is_filtered_out_by_default(self):
        """Lawyers and public bodies are dropped unless explicitly requested.

        DEFAULT_CATEGORIES excludes office_legal/gov_*, and `_is_legal_or_gov`
        is the backup filter for rows whose OSM tags do not say so. The element
        below is caught by both the `office=lawyer` tag and the name.
        """
        el = MockElement(id=5, tags={"name": "Kanzlei", "office": "lawyer"})
        assert _parse(el) is None

    def test_industry_none_when_no_tag(self):
        el = MockElement(id=6, tags={"name": "Firma"})
        result = _parse(el)
        assert result["industry"] is None

    def test_source_always_osm(self):
        el = MockElement(id=7, tags={"name": "Test"})
        result = _parse(el)
        assert result["source"] == "osm"

    def test_address_combined_from_street_and_number(self):
        el = MockElement(id=8, tags={
            "name": "Firma",
            "addr:street": "Hauptstraße",
            "addr:housenumber": "12",
        })
        result = _parse(el)
        assert result["address"] == "Hauptstraße 12"


# ============================================================================
# TestUpsertCompanyFromOsm
# ============================================================================

class TestUpsertCompanyFromOsm:
    """Integration tests for CompaniesRepository.upsert_company_from_osm()."""

    def test_insert_new_company(self, pg_app_db):
        db = pg_app_db
        company = {
            "osm_id": 100,
            "name": "Neue Firma GmbH",
            "plz": "10115",
            "city": "Berlin",
            "source": "osm",
        }
        result = db.companies.upsert_company_from_osm(company)
        assert result == "saved"

        assert _rows(db, "SELECT name, osm_id FROM companies WHERE osm_id = %s", (100,)) == [
            ("Neue Firma GmbH", 100)
        ]

    def test_skip_by_osm_id(self, pg_app_db):
        """Second import of same osm_id is skipped without creating a duplicate."""
        db = pg_app_db
        company = {"osm_id": 200, "name": "Firma A", "plz": "20095", "source": "osm"}
        db.companies.upsert_company_from_osm(company)

        result = db.companies.upsert_company_from_osm(company)
        assert result == "skipped"

        assert _rows(db, "SELECT COUNT(*) FROM companies WHERE osm_id = %s", (200,)) == [(1,)]

    def test_skip_by_name_plz_fallback(self, pg_app_db):
        """Company without osm_id is skipped on name+PLZ match."""
        db = pg_app_db
        _rows(
            db,
            "INSERT INTO companies (name, plz, source) VALUES (%s, %s, %s) RETURNING id",
            ("Altfirma", "30159", "osm"),
        )

        company = {"name": "Altfirma", "plz": "30159", "source": "osm"}
        result = db.companies.upsert_company_from_osm(company)
        assert result == "skipped"

    def test_backfill_osm_id_on_name_plz_match(self, pg_app_db):
        """When matched by name+PLZ, osm_id is written to the existing row."""
        db = pg_app_db
        _rows(
            db,
            "INSERT INTO companies (name, plz, source) VALUES (%s, %s, %s) RETURNING id",
            ("Bäckerei Maier", "80331", "osm"),
        )

        company = {"osm_id": 999, "name": "Bäckerei Maier", "plz": "80331", "source": "osm"}
        result = db.companies.upsert_company_from_osm(company)
        assert result == "skipped"  # not inserted, but backfilled

        assert _rows(
            db,
            "SELECT osm_id FROM companies WHERE name = %s AND plz = %s",
            ("Bäckerei Maier", "80331"),
        ) == [(999,)]

    def test_no_duplicate_on_reimport(self, pg_app_db):
        """Full re-import cycle produces exactly one row per unique osm_id."""
        db = pg_app_db
        company = {"osm_id": 300, "name": "Doppel GmbH", "plz": "50667", "source": "osm"}
        for _ in range(3):
            db.companies.upsert_company_from_osm(company)

        assert _rows(db, "SELECT COUNT(*) FROM companies") == [(1,)]

    def test_returns_error_when_not_connected(self):
        db = Database({})
        # conn is None — should return "error" without crashing
        result = db.companies.upsert_company_from_osm({"osm_id": 1, "name": "X", "source": "osm"})
        assert result == "error"

    def test_skip_existing_false_inserts_duplicate(self, pg_app_db):
        """skip_existing=False bypasses all dedup checks."""
        db = pg_app_db
        company = {"osm_id": 400, "name": "Firma B", "plz": "04109", "source": "osm"}
        db.companies.upsert_company_from_osm(company, skip_existing=False)
        # Second insert with skip_existing=False — osm_id unique index will block it
        result = db.companies.upsert_company_from_osm(company, skip_existing=False)
        # Unique index violation → "error"
        assert result == "error"

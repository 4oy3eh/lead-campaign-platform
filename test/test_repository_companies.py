"""``CompaniesRepository`` (``db.companies``) on real PostgreSQL, no facade.

At least one test per public method. All firms and domains are synthetic.
"""

from __future__ import annotations

import pytest

pytest.importorskip("psycopg2")

from database.profile_tables import table_name  # noqa: E402 - after the importorskip
from test.repo_helpers import PROFILE_A, add_company, query  # noqa: E402

MUSTER = "https://www.muster.example.de"


@pytest.fixture()
def db(pg_core_db):
    """A plain Database with an empty ``companies`` table."""
    return pg_core_db


class TestFilterHelpers:
    def test_distinct_values_match_case_insensitively(self, db) -> None:
        add_company(db, city="München")
        add_company(db, "Zweite GmbH", city="München")
        add_company(db, "Dritte GmbH", city="Berlin")
        assert db.companies.get_distinct_values("city", "%mün%") == ["München"]

    def test_distinct_values_reject_other_columns(self, db) -> None:
        with pytest.raises(ValueError):
            db.companies.get_distinct_values("email", "%")

    def test_count_with_filters(self, db) -> None:
        add_company(db, country="DE", industry="Bau")
        add_company(db, "Zweite GmbH", country="AT", industry="Bau")
        assert db.companies.count_companies_with_filters(filter_countries=["DE"]) == 1
        assert db.companies.count_companies_with_filters(filter_industry_tags=["%bau%"]) == 2
        assert db.companies.count_companies_with_filters() == 2


class TestOsmImport:
    def test_upsert_saves_then_skips_by_osm_id(self, db) -> None:
        company = {"osm_id": 11, "name": "Muster GmbH", "plz": "10115", "source": "osm"}
        assert db.companies.upsert_company_from_osm(company) == "saved"
        assert db.companies.upsert_company_from_osm(company) == "skipped"
        assert query(db, "SELECT COUNT(*) FROM companies") == [(1,)]

    def test_upsert_backfills_osm_id_on_name_and_plz_match(self, db) -> None:
        add_company(db, plz="10115")
        company = {"osm_id": 12, "name": "Muster GmbH", "plz": "10115"}
        assert db.companies.upsert_company_from_osm(company) == "skipped"
        assert query(db, "SELECT osm_id FROM companies") == [(12,)]

    def test_upsert_without_name_is_skipped(self, db) -> None:
        assert db.companies.upsert_company_from_osm({"osm_id": 1}) == "skipped"

    def test_without_osm_id_lists_osm_rows_with_plz(self, db) -> None:
        osm = add_company(db, source="osm", plz="10115", address="Weg 1")
        add_company(db, "Ohne PLZ", source="osm")
        add_company(db, "Mit ID", source="osm", plz="10115", osm_id=5)
        assert db.companies.get_companies_without_osm_id() == [
            {"id": osm, "name": "Muster GmbH", "plz": "10115", "address": "Weg 1"}
        ]

    def test_set_osm_id(self, db) -> None:
        company_id = add_company(db)
        db.companies.set_company_osm_id(company_id, 77)
        assert query(db, "SELECT osm_id FROM companies") == [(77,)]

    def test_update_from_osm_match_fills_gaps_and_replaces_junk_site(self, db) -> None:
        company_id = add_company(db, city="Alt", website="https://junk.example.de",
                                 junk_website=True)
        db.companies.update_company_from_osm_match(company_id, {
            "country": "DE", "city": "Neu", "phone": "030 1", "website": MUSTER,
        })
        rows = query(db, "SELECT country, city, phone, website, junk_website FROM companies")
        assert rows == [("DE", "Alt", "030 1", MUSTER, False)]


class TestWebsiteFinder:
    def test_without_website_and_update(self, db) -> None:
        first = add_company(db, city="Berlin", country="DE")
        add_company(db, "Mit Seite", website=MUSTER)
        second = add_company(db, "Leer", website="")
        rows = db.companies.get_companies_without_website()
        assert [row["id"] for row in rows] == [first, second]
        assert [row["id"] for row in db.companies.get_companies_without_website(limit=1)] == [first]
        with pytest.raises(ValueError):
            db.companies.get_companies_without_website(limit=-1)

        db.companies.update_company_website(first, MUSTER)
        assert query(db, "SELECT website FROM companies WHERE id = %s", (first,)) == [(MUSTER,)]


class TestEmailLeadImport:
    def test_find_existing_by_bare_host_and_email(self, db) -> None:
        by_site = add_company(db, website=MUSTER)
        by_mail = add_company(db, "Mail GmbH", email="Info@Beispiel.example.de")
        assert db.companies.find_existing_companies(
            ["muster.example.de"], ["info@beispiel.example.de"]
        ) == ({"muster.example.de": by_site}, {"info@beispiel.example.de": by_mail})
        assert db.companies.find_existing_companies([], []) == ({}, {})

    def test_insert_email_lead_stamps_unified_check(self, db) -> None:
        company_id = db.companies.insert_email_lead({
            "name": "Lead GmbH", "source": "messe", "email": "a@lead.example.de",
            "no_such_column": "x",  # outside IMPORT_COLUMNS: dropped, never written
        })
        rows = query(db, "SELECT name, source, email, unified_checked_at IS NOT NULL "
                         "FROM companies WHERE id = %s", (company_id,))
        assert rows == [("Lead GmbH", "messe", "a@lead.example.de", True)]

    def test_insert_email_lead_needs_name_and_source(self, db) -> None:
        with pytest.raises(ValueError):
            db.companies.insert_email_lead({"name": "Lead GmbH"})

    def test_sources_read_and_replace_only_where_unchanged(self, db) -> None:
        first = add_company(db, source="osm")
        second = add_company(db, "Zweite GmbH", source="manual")
        assert db.companies.get_company_sources([first, second, 999]) == {
            first: "osm", second: "manual",
        }
        changed = db.companies.replace_company_sources([
            (first, "osm", "messe"), (second, "osm", "messe"),
        ])
        assert changed == [first]
        assert db.companies.get_company_sources([first, second]) == {
            first: "messe", second: "manual",
        }
        assert db.companies.replace_company_sources([]) == []

    def test_delete_imported_keeps_contacted_companies(self, db) -> None:
        db.profile_tables.ensure_profile_tables(PROFILE_A)
        free = add_company(db)
        contacted = add_company(db, "Kontaktiert GmbH")
        query(db, f"INSERT INTO {table_name('emails_sent', PROFILE_A)} "
                  "(company_id, recipient_email, status) VALUES (%s, 'x@example.de', 'sent_1')",
              (contacted,))
        assert db.companies.delete_imported_companies([free, contacted]) == (1, 1)
        assert query(db, "SELECT id FROM companies") == [(contacted,)]


class TestImpressumName:
    def test_renames_a_single_osm_company(self, db) -> None:
        company_id = add_company(db, "Muster", source="osm", website=MUSTER)
        result = db.companies.update_company_name_from_impressum(
            company_id, "Muster Bau GmbH", [MUSTER]
        )
        assert result == ("updated", "Muster")
        assert query(db, "SELECT name FROM companies") == [("Muster Bau GmbH",)]

    def test_shared_website_or_other_source_is_skipped(self, db) -> None:
        shared = add_company(db, "Filiale 1", source="osm", website=MUSTER)
        add_company(db, "Filiale 2", source="osm", website=MUSTER)
        manual = add_company(db, "Manuell", source="manual",
                             website="https://manuell.example.de")
        assert db.companies.update_company_name_from_impressum(
            shared, "Konzern AG", [MUSTER]
        ) == ("skipped", "Filiale 1")
        assert db.companies.update_company_name_from_impressum(
            manual, "Neu GmbH", []
        ) == ("skipped", "Manuell")


class TestCampaignRows:
    def test_by_ids_splits_the_ceo_name(self, db) -> None:
        company_id = add_company(db, ceo_name="Erika Muster", email="info@muster.example.de")
        rows = db.companies.get_companies_by_ids([company_id, 999])
        assert len(rows) == 1
        row = rows[0]
        assert (row["id"], row["firma"], row["company_email"]) == (
            str(company_id), "Muster GmbH", "info@muster.example.de",
        )
        assert (row["ceo_first_name"], row["ceo_last_name"]) == ("Erika", "Muster")
        assert db.companies.get_companies_by_ids([]) == []

    def test_find_by_domains_matches_url_spellings(self, db) -> None:
        first = add_company(db, website=MUSTER)
        add_company(db, "Zweite GmbH", website="http://muster.example.de/")
        via_redirect = add_company(db, "Dritte GmbH", website="https://alt.example.de",
                                   final_url="https://beispiel.example.de")
        assert db.companies.find_companies_by_domains(
            ["muster.example.de", "beispiel.example.de", "fehlt.example.de"]
        ) == {"muster.example.de": first, "beispiel.example.de": via_redirect}
        assert db.companies.find_companies_by_domains([]) == {}

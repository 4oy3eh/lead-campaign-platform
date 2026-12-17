"""``EnrichmentRepository`` (``db.enrichment``) on real PostgreSQL, no facade.

At least one test per public method. All firms and domains are synthetic.
"""

from __future__ import annotations

import pytest

pytest.importorskip("psycopg2")

from test.repo_helpers import add_company, query  # noqa: E402 - after the importorskip

SITE = "https://muster.example.de"
OTHER = "https://beispiel.example.de"


@pytest.fixture()
def db(pg_core_db):
    """A plain Database with an empty ``companies`` table."""
    return pg_core_db


def _ids(rows: list[dict]) -> list[int]:
    return [row["id"] for row in rows]


class TestValidators:
    def test_companies_for_validation_lack_a_country(self, db) -> None:
        first = add_company(db)
        add_company(db, "Mit Land", country="DE")
        second = add_company(db, "Leer", country="")
        assert _ids(db.enrichment.get_companies_for_validation(0)) == [first, second]
        assert _ids(db.enrichment.get_companies_for_validation(1)) == [first]

    def test_set_junk_and_country(self, db) -> None:
        company_id = add_company(db)
        db.enrichment.set_company_junk_website(company_id)
        db.enrichment.set_company_country(company_id, "AT")
        assert query(db, "SELECT junk_website, country FROM companies") == [(True, "AT")]

    def test_enrichment_validation_one_row_per_website(self, db) -> None:
        first = add_company(db, website=SITE, country="DE")
        add_company(db, "Filiale", website=SITE, country="DE")
        add_company(db, "Junk", website=OTHER, country="DE", junk_website=True)
        add_company(db, "Österreich", website="https://at.example.de", country="AT")
        rows = db.enrichment.get_companies_for_enrichment_validation(["de"])
        assert [(row["id"], row["website"], row["junk_website"]) for row in rows] == [
            (first, SITE, False)
        ]
        with_junk = db.enrichment.get_companies_for_enrichment_validation(["DE"], overwrite=True)
        assert [row["website"] for row in with_junk] == [SITE, OTHER]


class TestCeo:
    def test_ceo_validation_needs_a_name(self, db) -> None:
        named = add_company(db, ceo_name="Erika Muster", ceo_gender="Frau", plz="10115")
        add_company(db, "Ohne", ceo_name="unavailable", plz="10115")
        add_company(db, "Andere PLZ", ceo_name="Max Muster", plz="80331")
        rows = db.enrichment.get_companies_for_ceo_validation(plz_prefix="10")
        assert rows == [{"id": named, "ceo_name": "Erika Muster", "ceo_gender": "Frau"}]
        assert len(db.enrichment.get_companies_for_ceo_validation(
            filter_plz_list=["80331"])) == 1

    def test_ceo_extraction_needs_an_impressum_and_no_name(self, db) -> None:
        wanted = add_company(db, impressum_url=f"{SITE}/impressum", city="Berlin")
        add_company(db, "Hat CEO", ceo_name="Erika Muster", impressum_url=f"{SITE}/i")
        add_company(db, "Ohne Impressum")
        rows = db.enrichment.get_companies_for_ceo_extraction(city="berl")
        assert rows == [{"id": wanted, "impressum_url": f"{SITE}/impressum"}]

    def test_update_company_ceo(self, db) -> None:
        company_id = add_company(db)
        db.enrichment.update_company_ceo(company_id, "Erika Muster", "Frau")
        assert query(db, "SELECT ceo_name, ceo_gender FROM companies") == [
            ("Erika Muster", "Frau")
        ]


class TestWebsiteFinders:
    def test_industry_enrichment_one_row_per_website(self, db) -> None:
        first = add_company(db, website=SITE, industry="Bau", source="osm")
        add_company(db, "Filiale", website=SITE, industry="Bau", source="osm")
        add_company(db, "Fertig", website=OTHER, industry_ai_category="Handwerk")
        rows = db.enrichment.get_companies_for_industry_enrichment(
            filter_industry_tags=["%bau%"], filter_source_tags=["osm"]
        )
        assert [(row["id"], row["website"]) for row in rows] == [(first, SITE)]
        everything = db.enrichment.get_companies_for_industry_enrichment(overwrite=True)
        assert [row["website"] for row in everything] == [SITE, OTHER]

    def test_ceo_finding_skips_junk_and_named(self, db) -> None:
        first = add_company(db, website=SITE, ceo_name="unavailable")
        add_company(db, "Junk", website=OTHER, junk_website=True)
        add_company(db, "Hat CEO", website="https://ceo.example.de", ceo_name="Max Muster")
        assert _ids(db.enrichment.get_companies_for_ceo_finding()) == [first]
        assert len(db.enrichment.get_companies_for_ceo_finding(overwrite=True)) == 2

    def test_email_finding_skips_those_with_an_address(self, db) -> None:
        first = add_company(db, website=SITE, country="DE")
        add_company(db, "Hat Mail", website=OTHER, email="info@beispiel.example.de")
        assert _ids(db.enrichment.get_companies_for_email_finding(country="DE")) == [first]
        assert _ids(db.enrichment.get_companies_for_email_finding(limit=1, overwrite=True)) == [
            first
        ]


class TestWritesByWebsite:
    @pytest.fixture()
    def siblings(self, db) -> list[int]:
        """Two companies on SITE and one elsewhere."""
        return [add_company(db, website=SITE), add_company(db, "Filiale", website=SITE),
                add_company(db, "Andere", website=OTHER)]

    def test_ceo_email_industry(self, db, siblings) -> None:
        assert db.enrichment.update_ceo_by_website(SITE, "Erika Muster", "Frau") == 2
        assert db.enrichment.update_email_by_website(SITE, "info@muster.example.de") == 2
        assert db.enrichment.update_industry_by_website(SITE, "Bau", "Hochbau") == 2
        rows = query(db, "SELECT ceo_name, email, industry_ai_subcategory FROM companies "
                         "WHERE website = %s", (SITE,))
        assert set(rows) == {("Erika Muster", "info@muster.example.de", "Hochbau")}
        assert query(db, "SELECT ceo_name FROM companies WHERE website = %s", (OTHER,)) == [
            (None,)
        ]

    def test_junk_set_and_reset(self, db, siblings) -> None:
        assert db.enrichment.set_junk_website_by_website(SITE) == 2
        assert query(db, "SELECT COUNT(*) FROM companies WHERE junk_website") == [(2,)]
        assert db.enrichment.reset_junk_website_by_website(SITE) == 2
        assert query(db, "SELECT COUNT(*) FROM companies WHERE junk_website") == [(0,)]

    def test_mark_checked_and_final_url(self, db, siblings) -> None:
        assert db.enrichment.mark_unified_checked(SITE) == 2
        assert db.enrichment.save_company_final_url(SITE, "https://neu.example.de/") == 2
        rows = query(db, "SELECT unified_checked_at IS NOT NULL, final_url FROM companies "
                         "ORDER BY id")
        assert rows == [(True, "https://neu.example.de/"), (True, "https://neu.example.de/"),
                        (False, None)]


class TestUnifiedEnrichment:
    def test_candidates_need_a_gap_and_skip_redirect_targets(self, db) -> None:
        add_company(db, website=SITE)  # skipped: another company redirects to it
        add_company(db, "Komplett", website=OTHER, email="a@beispiel.example.de",
                    ceo_name="Max Muster", industry_ai_category="Bau")
        redirect = add_company(db, "Weiterleitung", website="https://alt.example.de",
                               final_url=SITE)
        rows = db.enrichment.get_companies_for_unified_enrichment()
        assert [(row["id"], row["website"]) for row in rows] == [
            (redirect, "https://alt.example.de")
        ]
        assert db.enrichment.get_companies_for_unified_enrichment(filter_ids=[]) == []

    def test_candidates_by_ids_and_cooldown(self, db) -> None:
        first = add_company(db, website=SITE)
        second = add_company(db, "Zweite", website=OTHER)
        db.enrichment.mark_unified_checked(OTHER)
        assert _ids(db.enrichment.get_companies_for_unified_enrichment(recheck_days=30)) == [
            first
        ]
        assert _ids(db.enrichment.get_companies_for_unified_enrichment(
            filter_ids=[second])) == [second]

    def test_update_fills_gaps_and_overrides_osm_email(self, db) -> None:
        osm = add_company(db, website=SITE, source="osm", email="alt@muster.example.de",
                          city="Berlin")
        other = add_company(db, "Manuell", website=SITE, source="manual",
                            email="kontakt@muster.example.de")
        count = db.enrichment.update_company_unified_enrichment(SITE, {
            "email": "info@muster.example.de", "city": "Hamburg",
            "industry_ai_category": "Bau", "ceo_name": "Erika Muster",
        })
        assert count == 2
        rows = dict((row[0], row[1:]) for row in query(
            db, "SELECT id, email, city, industry_ai_category, ceo_name FROM companies"))
        assert rows[osm] == ("info@muster.example.de", "Berlin", "Bau", "Erika Muster")
        assert rows[other] == ("kontakt@muster.example.de", "Hamburg", "Bau", "Erika Muster")
        assert db.enrichment.update_company_unified_enrichment(SITE, {}) == 0

    def test_update_overwrite_contacts(self, db) -> None:
        add_company(db, website=SITE, ceo_name="Alt Name")
        db.enrichment.update_company_unified_enrichment(
            SITE, {"ceo_name": "Neu Name"}, overwrite_contacts=True
        )
        assert query(db, "SELECT ceo_name FROM companies") == [("Neu Name",)]

    def test_batch_update_in_one_transaction(self, db) -> None:
        add_company(db, website=SITE)
        add_company(db, "Andere", website=OTHER)
        count = db.enrichment.update_companies_unified_enrichment([
            (SITE, {"industry_ai_category": "Bau"}),
            (OTHER, {"industry_ai_category": "Handel"}),
            ("https://leer.example.de", {}),
        ])
        assert count == 2
        assert db.enrichment.update_companies_unified_enrichment([]) == 0
        assert query(db, "SELECT industry_ai_category FROM companies ORDER BY id") == [
            ("Bau",), ("Handel",)
        ]

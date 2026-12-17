#!/usr/bin/env python3
"""Tests for EmailLeadImportWorker — the two ends it adds to the enrichment.

The scrape itself belongs to ``UnifiedEnrichmentWorker`` and is tested there;
what is new here is what happens *around* it, so the network and Gemini phase is
replaced by prepared outcomes:

* an accepted company name is INSERTed as a complete lead, with the user's own
  address and source, and never a placeholder;
* every failure mode drops the candidate instead of storing half of it — dead
  site, redirect duplicate, no name on the page, insert error;
* the name gate is relaxed exactly as far as intended: no legal form needed,
  a redirect inside the same domain is fine, a foreign domain is not;
* a dry run reports the same verdicts and writes nothing;
* the companies the database already had are reported with their current
  source, so the tab can offer to move them to the import's source.

Run:
    python -m pytest test/test_email_lead_import.py -v
"""
from __future__ import annotations

import os
import sys
from types import SimpleNamespace

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from shared.email_leads import (  # noqa: E402
    REJECT_DEAD,
    REJECT_DUPLICATE,
    REJECT_ERROR,
    REJECT_EXISTING,
    REJECT_FREEMAIL,
    REJECT_NO_NAME,
    REJECT_OFFSITE,
    STATUS_IMPORTED,
    EmailLead,
)
from workers.email_lead_import_worker import (  # noqa: E402
    EmailLeadImportConfig,
    EmailLeadImportWorker,
)
from workers.unified_enrichment_worker import _CompanyOutcome  # noqa: E402


# ---------------------------------------------------------------------------
# Doubles
# ---------------------------------------------------------------------------

class FakeDB:
    """Minimal stand-in for the PostgreSQL manager's import surface."""

    def __init__(self, existing_domains=None, existing_emails=None, fail_insert=False,
                 sources=None):
        self.existing_domains = existing_domains or {}
        self.existing_emails = existing_emails or {}
        self.sources = sources or {}
        self.fail_insert = fail_insert
        self.inserted: list[dict] = []
        self.form_writes: list[tuple] = []
        self.final_urls: list[tuple] = []
        self._next_id = 100

    @property
    def forms(self):
        """This fake also plays the ``db.forms`` repository."""
        return self

    @property
    def companies(self):
        """This fake also plays the ``db.companies`` repository."""
        return self

    @property
    def enrichment(self):
        """This fake also plays the ``db.enrichment`` repository."""
        return self

    def find_companies_by_domains(self, domains):
        return {d: i for d, i in self.existing_domains.items() if d in set(domains)}

    def find_existing_companies(self, hosts, emails):
        return {}, {
            e: i for e, i in self.existing_emails.items() if e in set(emails)
        }

    def get_company_sources(self, ids):
        return {i: self.sources.get(i) for i in ids}

    def insert_email_lead(self, fields):
        if self.fail_insert:
            return 0
        self.inserted.append(dict(fields))
        self._next_id += 1
        return self._next_id

    def upsert_contact_form_for_website(self, website, data):
        self.form_writes.append((website, data))
        return 1

    def save_company_final_url(self, website, final_url):
        self.final_urls.append((website, final_url))
        return 1


class _Ok:
    def __init__(self, final_url: str) -> None:
        self.final_url = final_url


class _Fail:
    final_url = ""
    kind = "connection"
    http_status = 0


def _worker(emails=(), source="messe_2026", dry_run=False, **kwargs):
    """Return a worker with a harmless config (sequential, no delay)."""
    config = EmailLeadImportConfig(
        emails=list(emails),
        source=source,
        dry_run=dry_run,
        parallel_workers=1,
        forms_delay=0,
        # An LLM client with one entry; the scrape itself is stubbed.
        llm=SimpleNamespace(entries=SimpleNamespace(entries=["entry"], reprobe=lambda: 0)),
        **kwargs,
    )
    return EmailLeadImportWorker(config, FakeDB())


def _outcome(website="https://muster-gmbh.de", **kwargs):
    """Return an analysis outcome as the scrape phase would produce it."""
    defaults = {
        "website": website,
        "name": "",
        "company_id": 0,
        "status": "ok",
        "final_url": website,
        "result_data": {},
    }
    defaults.update(kwargs)
    return _CompanyOutcome(**defaults)


def _accepted_name(worker, out, raw="Muster Bau GmbH", plz="", is_branch=False):
    """Run the worker's own name gate and attach the verdict to *out*."""
    out.name_decision = worker._decide_name(raw, out, plz, is_branch)
    return out


def _apply(worker, db, lead, out, stats=None):
    """Apply one outcome for *lead* through the worker's write path."""
    worker._by_website = {lead.website: lead}
    stats = stats if stats is not None else _stats()
    worker._apply_outcome(db, out, stats, 1, 1)
    return stats


def _stats():
    """Return the stats dict shape the pipeline fills in."""
    return {
        "processed": 0, "errors": 0, "total": 1, "imported": 0, "ids": [],
        "industry_found": 0, "ceo_found": 0, "email_found": 0, "form_found": 0,
        "hp_fetch_failed": 0, "propagated": 0, "redirect_deduped": 0,
    }


# ---------------------------------------------------------------------------
# The write path
# ---------------------------------------------------------------------------

def test_a_named_company_is_inserted_complete():
    worker = _worker()
    db = FakeDB()
    lead = EmailLead(email="info@muster-gmbh.de", domain="muster-gmbh.de")
    out = _accepted_name(worker, _outcome(result_data={
        "ceo_name": "Klaus Bauer",
        "ceo_gender": "Herr",
        "address": "Hauptstrasse 15",
        "plz": "10115",
        "city": "Berlin",
        "country": "DE",
        "industry_ai_category": "Handwerk",
        "impressum_url": "https://muster-gmbh.de/impressum",
    }))

    stats = _apply(worker, db, lead, out)

    assert len(db.inserted) == 1
    row = db.inserted[0]
    assert row["name"] == "Muster Bau GmbH"
    assert row["website"] == "https://muster-gmbh.de"
    assert row["email"] == "info@muster-gmbh.de"
    assert row["source"] == "messe_2026"
    assert row["ceo_name"] == "Klaus Bauer"
    assert row["plz"] == "10115"
    assert row["industry_ai_category"] == "Handwerk"
    assert lead.status == STATUS_IMPORTED
    assert lead.company_id == 101
    assert stats["imported"] == 1
    assert stats["ids"] == [101]


def test_the_users_address_wins_over_the_impressum_one():
    worker = _worker()
    db = FakeDB()
    lead = EmailLead(email="vertrieb@muster-gmbh.de", domain="muster-gmbh.de")
    out = _accepted_name(worker, _outcome(result_data={"email": "info@muster-gmbh.de"}))

    _apply(worker, db, lead, out)

    assert db.inserted[0]["email"] == "vertrieb@muster-gmbh.de"


def test_a_page_without_a_company_name_is_dropped():
    worker = _worker()
    db = FakeDB()
    lead = EmailLead(email="info@muster-gmbh.de", domain="muster-gmbh.de")

    stats = _apply(worker, db, lead, _outcome())  # no name_decision at all

    assert db.inserted == []
    assert lead.status == REJECT_NO_NAME
    assert stats["imported"] == 0


def test_a_bot_wall_name_is_dropped_as_no_name():
    worker = _worker()
    db = FakeDB()
    lead = EmailLead(email="info@muster-gmbh.de", domain="muster-gmbh.de")
    out = _accepted_name(worker, _outcome(), raw="Client Challenge")

    _apply(worker, db, lead, out)

    assert db.inserted == []
    assert lead.status == REJECT_NO_NAME
    assert lead.reject_reason == "junk"


def test_a_foreign_impressum_is_reported_as_offsite():
    worker = _worker()
    db = FakeDB()
    lead = EmailLead(email="info@muster-gmbh.de", domain="muster-gmbh.de")
    out = _outcome(impressum_url_used="https://konzern.de/impressum")
    _accepted_name(worker, out, raw="Konzern Zentrale GmbH")

    _apply(worker, db, lead, out)

    assert db.inserted == []
    assert lead.status == REJECT_OFFSITE


def test_a_dead_site_is_dropped_even_after_a_successful_probe():
    worker = _worker()
    db = FakeDB()
    lead = EmailLead(email="info@muster-gmbh.de", domain="muster-gmbh.de")

    stats = _apply(worker, db, lead, _outcome(status="fetch_failed"))

    assert db.inserted == []
    assert lead.status == REJECT_DEAD
    assert stats["hp_fetch_failed"] == 1


def test_two_addresses_on_one_site_import_once():
    worker = _worker()
    db = FakeDB()
    lead = EmailLead(email="info@alt-name.de", domain="alt-name.de")

    stats = _apply(
        worker, db, lead,
        _outcome(website="https://alt-name.de", status="dedup",
                 final_url="https://neu-name.de"),
    )

    assert db.inserted == []
    assert lead.status == REJECT_DUPLICATE
    assert "neu-name.de" in lead.reject_reason
    assert stats["redirect_deduped"] == 1


def test_an_analysis_error_drops_the_candidate():
    worker = _worker()
    db = FakeDB()
    lead = EmailLead(email="info@muster-gmbh.de", domain="muster-gmbh.de")

    stats = _apply(
        worker, db, lead, _outcome(status="error", error_message="boom")
    )

    assert db.inserted == []
    assert lead.status == REJECT_ERROR
    assert stats["errors"] == 1


def test_a_failed_insert_is_not_counted_as_imported():
    worker = _worker()
    db = FakeDB(fail_insert=True)
    lead = EmailLead(email="info@muster-gmbh.de", domain="muster-gmbh.de")
    out = _accepted_name(worker, _outcome())

    stats = _apply(worker, db, lead, out)

    assert lead.status == REJECT_ERROR
    assert stats["imported"] == 0
    assert stats["ids"] == []


def test_a_dry_run_reports_but_writes_nothing():
    worker = _worker(dry_run=True)
    db = FakeDB()
    lead = EmailLead(email="info@muster-gmbh.de", domain="muster-gmbh.de")
    out = _accepted_name(worker, _outcome())

    stats = _apply(worker, db, lead, out)

    assert db.inserted == []
    assert lead.status == STATUS_IMPORTED
    # Counted as "would have been imported", but nothing is undoable.
    assert stats["imported"] == 1
    assert stats["ids"] == []


def test_a_contact_form_and_a_redirect_are_recorded_after_the_insert():
    worker = _worker()
    db = FakeDB()
    lead = EmailLead(email="info@alt-name.de", domain="alt-name.de")
    out = _outcome(
        website="https://alt-name.de",
        final_url="https://neu-name.de",
        cross_domain=True,
        impressum_url_used="https://alt-name.de/impressum",
        form_data={"status": "ready"},
    )
    # The homepage redirects off-domain, so the name gate must veto and the
    # candidate never reaches the insert — assert that first.
    _accepted_name(worker, out)
    _apply(worker, db, lead, out)
    assert db.inserted == []

    # Same site, redirect inside the domain: insert plus both side writes.
    lead = EmailLead(email="info@muster-gmbh.de", domain="muster-gmbh.de")
    out = _outcome(
        website="https://muster-gmbh.de",
        final_url="https://shop.muster-gmbh.de",
        cross_domain=True,
        impressum_url_used="https://muster-gmbh.de/impressum",
        form_data={"status": "ready"},
    )
    _accepted_name(worker, out)
    _apply(worker, db, lead, out)

    assert len(db.inserted) == 1
    assert db.inserted[0]["final_url"] == "https://shop.muster-gmbh.de"
    assert db.form_writes == [("https://muster-gmbh.de", {"status": "ready"})]
    assert db.final_urls == [
        ("https://muster-gmbh.de", "https://shop.muster-gmbh.de")
    ]


def test_a_failed_side_write_does_not_lose_the_lead():
    worker = _worker()

    class BrokenForms(FakeDB):
        def upsert_contact_form_for_website(self, website, data):
            raise RuntimeError("contact_forms is locked")

    db = BrokenForms()
    lead = EmailLead(email="info@muster-gmbh.de", domain="muster-gmbh.de")
    out = _accepted_name(worker, _outcome(form_data={"status": "ready"}))

    stats = _apply(worker, db, lead, out)

    assert lead.status == STATUS_IMPORTED
    assert stats["imported"] == 1


# ---------------------------------------------------------------------------
# The name gate as this worker relaxes it
# ---------------------------------------------------------------------------

def test_a_name_without_a_legal_form_is_accepted_here():
    worker = _worker()
    out = _outcome(
        website="https://maler-bauer.de",
        final_url="https://maler-bauer.de",
        impressum_url_used="https://maler-bauer.de/impressum",
    )
    decision = worker._decide_name("Malerbetrieb Klaus Bauer", out, "", False)
    assert decision.accept is True
    assert decision.name == "Malerbetrieb Klaus Bauer"


def test_a_redirect_to_a_foreign_domain_is_vetoed():
    worker = _worker()
    out = _outcome(
        website="https://muster-gmbh.de",
        final_url="https://ganz-andere-firma.de",
        cross_domain=True,
        impressum_url_used="https://muster-gmbh.de/impressum",
    )
    decision = worker._decide_name("Andere Firma GmbH", out, "", False)
    assert decision.accept is False
    assert decision.reason == "redirect_offsite"


def test_a_redirect_inside_the_same_domain_is_not_offsite():
    worker = _worker()
    out = _outcome(
        website="https://muster-gmbh.de",
        final_url="https://www.shop.muster-gmbh.de",
        cross_domain=True,
        impressum_url_used="https://muster-gmbh.de/impressum",
    )
    decision = worker._decide_name("Muster Bau GmbH", out, "", False)
    assert decision.accept is True


def test_the_postcode_gate_cannot_fire_for_a_new_lead():
    # There is no stored postcode to disagree with, so an impressum in another
    # town is not a reason to drop an address the customer bought.
    worker = _worker()
    out = _outcome(
        website="https://muster-gmbh.de",
        final_url="https://muster-gmbh.de",
        impressum_url_used="https://muster-gmbh.de/impressum",
    )
    decision = worker._decide_name("Muster Bau GmbH", out, "99999", False)
    assert decision.accept is True


# ---------------------------------------------------------------------------
# The pipeline end to end (no network, no Gemini)
# ---------------------------------------------------------------------------

@pytest.fixture
def piped(monkeypatch):
    """Patch the fetcher and the scrape so a full run needs neither."""
    import shared.http_fetcher as fetcher

    monkeypatch.setattr(
        fetcher,
        "fetch_with_diagnostics",
        lambda url, timeout=15: (
            _Ok(url) if "tot.de" not in url else _Fail()
        ),
    )
    return monkeypatch


def _run(worker, db, monkeypatch, name="Muster Bau GmbH"):
    """Drive the worker's pipeline with a stubbed analysis phase."""
    monkeypatch.setattr(worker, "_safe_analyze", _stub_analyze(worker, name))
    stats = {"processed": 0, "errors": 0, "total": 0}
    worker._run_pipeline_inner(db, stats)
    return stats


def test_a_full_run_imports_only_what_survives(piped):
    worker = _worker(emails=[
        "info@muster-gmbh.de",      # imported
        "buero@muster-gmbh.de",     # duplicate domain
        "max.beispiel@gmail.com",           # freemail
        "info@tot.de",              # domain does not answer
        "info@bekannt.de",          # already in the database
        "kaputt",                   # not an address
    ])
    db = FakeDB(existing_domains={"bekannt.de": 7})

    stats = _run(worker, db, piped)

    assert stats["imported"] == 1
    assert len(db.inserted) == 1
    assert db.inserted[0]["email"] == "info@muster-gmbh.de"
    assert stats["read"] == 6
    assert stats["counts"][STATUS_IMPORTED] == 1
    assert stats["counts"][REJECT_FREEMAIL] == 1
    assert stats["counts"][REJECT_DEAD] == 1
    assert stats["counts"][REJECT_EXISTING] == 1
    assert stats["counts"][REJECT_DUPLICATE] == 1
    assert stats["report"]


def test_a_run_without_a_source_writes_nothing(piped):
    worker = _worker(emails=["info@muster-gmbh.de"], source="  ")
    db = FakeDB()

    stats = _run(worker, db, piped)

    assert stats["error"] == "no source"
    assert db.inserted == []


def test_a_run_without_usable_addresses_ends_cleanly(piped):
    worker = _worker(emails=["max.beispiel@gmail.com", "nonsense"])
    db = FakeDB()

    stats = _run(worker, db, piped)

    assert stats["imported"] == 0
    assert db.inserted == []
    assert stats["counts"][REJECT_FREEMAIL] == 1


def test_a_failed_duplicate_lookup_does_not_abort_the_run(piped):
    class BrokenLookup(FakeDB):
        def find_companies_by_domains(self, domains):
            raise RuntimeError("connection reset")

    worker = _worker(emails=["info@muster-gmbh.de"])
    db = BrokenLookup()

    stats = _run(worker, db, piped)

    assert stats["imported"] == 1


def test_the_inherited_run_reaches_this_pipeline(piped):
    """``run()`` is the base class's: key check, prompts, DB, then our phases.

    Called directly rather than through ``start()`` so the assertions run in
    this thread. Guards the inheritance contract — a rename in the base class
    would otherwise only show up in production.
    """
    worker = _worker(emails=["info@muster-gmbh.de", "max.beispiel@gmx.de"])
    db = FakeDB()
    piped.setattr(worker, "_safe_analyze", _stub_analyze(worker))

    finished: list[dict] = []
    worker.finished_stats.connect(finished.append)
    worker._db = db
    worker.run()

    assert len(finished) == 1
    stats = finished[0]
    assert stats["imported"] == 1
    assert stats["counts"][REJECT_FREEMAIL] == 1
    assert db.inserted[0]["name"] == "Muster Bau GmbH"
    assert db.inserted[0]["source"] == "messe_2026"


def _stub_analyze(worker, name="Muster Bau GmbH"):
    """Return a replacement for ``_safe_analyze`` that never leaves the process."""
    def fake_analyze(company, redirect_cache):
        out = _outcome(
            website=company["website"],
            final_url=company["website"],
            impressum_url_used=company["website"] + "/impressum",
        )
        out.name_decision = worker._decide_name(name, out, "", False)
        return out
    return fake_analyze


def test_a_run_reports_the_source_of_every_known_company(piped):
    worker = _worker(emails=[
        "info@bekannt.de",             # known by domain
        "kontakt@auch-bekannt.de",     # known by address
        "buero@auch-bekannt.de",       # same company again, by domain
        "info@muster-gmbh.de",         # new
    ])
    db = FakeDB(
        existing_domains={"bekannt.de": 7, "auch-bekannt.de": 9},
        existing_emails={"kontakt@auch-bekannt.de": 9},
        sources={7: "osm", 9: "verbaende Leads"},
    )

    stats = _run(worker, db, piped)

    assert stats["existing"] == {7: "osm", 9: "verbaende Leads"}
    assert stats["imported"] == 1
    assert all(row["source"] == "messe_2026" for row in db.inserted)


def test_a_failed_source_lookup_costs_only_the_offer(piped):
    class BrokenSources(FakeDB):
        def get_company_sources(self, ids):
            raise RuntimeError("connection reset")

    worker = _worker(emails=["info@bekannt.de", "info@muster-gmbh.de"])
    db = BrokenSources(existing_domains={"bekannt.de": 7})

    stats = _run(worker, db, piped)

    assert stats["existing"] == {}
    assert stats["imported"] == 1

#!/usr/bin/env python3
"""Unit tests for the e-mail lead import's pure half (``shared/email_leads.py``).

Covers everything that decides which of the customer's addresses can become a
company, without a network, a database or Qt: address extraction from pasted
text and from files, the cheap filters (malformed, ``noreply@``, freemail,
portal, duplicate), the database-duplicate pass, the liveness probe with an
injected fetcher, and the reporting. Plus the two gates outside this module that
the import relaxes or relies on: ``org_key.is_freemail`` and
``company_name.decide_company_name(require_legal_form=False)``.

Run:
    python -m pytest test/test_email_leads.py -v
"""
from __future__ import annotations

import os
import sys

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from shared.org_key import email_domain, is_freemail  # noqa: E402
from enrichment.company_name import (  # noqa: E402
    decide_company_name,
    is_name_upgrade,
)
from shared.email_leads import (  # noqa: E402
    REJECT_DEAD,
    REJECT_DENYLISTED,
    REJECT_DUPLICATE,
    REJECT_EXISTING,
    REJECT_FREEMAIL,
    REJECT_MALFORMED,
    REJECT_NO_DOMAIN,
    REJECT_UNUSABLE,
    STATUS_ALIVE,
    STATUS_IMPORTED,
    STATUS_PENDING,
    EmailLead,
    count_by_status,
    extract_emails,
    is_valid_email,
    mark_existing,
    normalize_email,
    prefilter,
    probe_domains,
    read_emails_from_file,
    report_lines_de,
)


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

class _Ok:
    """Stand-in for ``FetchResult``."""

    def __init__(self, final_url: str) -> None:
        self.final_url = final_url


class _Fail:
    """Stand-in for ``FetchFailure``."""

    final_url = ""

    def __init__(self, kind: str = "connection", http_status: int = 0) -> None:
        self.kind = kind
        self.http_status = http_status


def _status_of(leads, email: str) -> str:
    """Return the status of the lead carrying *email*."""
    return next(lead.status for lead in leads if lead.email == email)


# ---------------------------------------------------------------------------
# normalize_email / is_valid_email
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("raw,expected", [
    ("info@muster.de", "info@muster.de"),
    ("  INFO@Muster.DE  ", "info@muster.de"),
    ('"Muster GmbH" <info@muster.de>', "info@muster.de"),
    ("mailto:info@muster.de", "info@muster.de"),
    ("info@muster.de,", "info@muster.de"),
    ("<info@muster.de>;", "info@muster.de"),
    ("Kontakt: info@muster.de (Zentrale)", "info@muster.de"),
    ("", ""),
    (None, ""),
    ("kein-email", ""),
    ("@muster.de", ""),
])
def test_normalize_email(raw, expected):
    assert normalize_email(raw) == expected


@pytest.mark.parametrize("email,valid", [
    ("info@muster.de", True),
    ("vor.nachname@muster-gmbh.co.uk", True),
    ("info@muster", False),          # no dot in the domain
    ("bild@2x.png", False),          # a file name, not an address
    ("logo@3x.jpg", False),
    (".info@muster.de", False),      # leading dot in the local part
    ("info..x@muster.de", False),
    ("info@-muster.de", False),      # label may not start with a hyphen
    ("a" * 250 + "@muster.de", False),
    ("", False),
])
def test_is_valid_email(email, valid):
    assert is_valid_email(email) is valid


# ---------------------------------------------------------------------------
# extract_emails
# ---------------------------------------------------------------------------

def test_extract_emails_from_mixed_paste():
    text = (
        '"Muster GmbH" <info@muster.de>\n'
        "kontakt@beispiel.de; mail@beispiel.de\n"
        "eins@drei.example\tzwei@drei.example\n"
        "Bitte an INFO@MUSTER.DE schreiben\n"
    )
    assert extract_emails(text) == [
        "info@muster.de",
        "kontakt@beispiel.de",
        "mail@beispiel.de",
        "eins@drei.example",
        "zwei@drei.example",
    ]


def test_extract_emails_empty():
    assert extract_emails("") == []
    assert extract_emails("keine adresse hier") == []


# ---------------------------------------------------------------------------
# read_emails_from_file
# ---------------------------------------------------------------------------

def test_read_emails_from_csv(tmp_path):
    path = tmp_path / "liste.csv"
    path.write_text(
        "Firma;Ansprechpartner;Mail\n"
        "Muster GmbH;Herr Wolf;info@muster.de\n"
        "Beispiel AG;;kontakt@beispiel.de\n",
        encoding="utf-8",
    )
    assert read_emails_from_file(str(path)) == [
        "info@muster.de", "kontakt@beispiel.de"
    ]


def test_read_emails_from_csv_cp1252(tmp_path):
    path = tmp_path / "liste.csv"
    path.write_bytes("Grüße;info@muster.de\n".encode("cp1252"))
    assert read_emails_from_file(str(path)) == ["info@muster.de"]


def test_read_emails_from_xlsx_any_column(tmp_path):
    openpyxl = pytest.importorskip("openpyxl")
    path = tmp_path / "liste.xlsx"
    workbook = openpyxl.Workbook()
    sheet = workbook.active
    sheet.append(["Firma", "Notiz", "Kontakt"])
    sheet.append(["Muster GmbH", "alt", "info@muster.de"])
    # A second sheet is read too — exports split their rows across them.
    second = workbook.create_sheet("Rest")
    second.append(["kontakt@beispiel.de"])
    workbook.save(path)

    assert read_emails_from_file(str(path)) == [
        "info@muster.de", "kontakt@beispiel.de"
    ]


# ---------------------------------------------------------------------------
# prefilter
# ---------------------------------------------------------------------------

def test_prefilter_accepts_a_company_address():
    leads = prefilter(["info@muster-gmbh.de"])
    assert [lead.status for lead in leads] == [STATUS_PENDING]
    assert leads[0].domain == "muster-gmbh.de"
    assert leads[0].website == "https://muster-gmbh.de"


def test_prefilter_uses_the_registrable_domain_for_the_website():
    # The mailbox lives on a mail host; the website does not.
    leads = prefilter(["info@mail.muster-gmbh.de"])
    assert leads[0].domain == "muster-gmbh.de"


def test_prefilter_drops_freemail_noreply_and_junk():
    leads = prefilter([
        "max.beispiel@gmail.com",
        "privat.beispiel@t-online.de",
        "noreply@muster.de",
        "postmaster@muster.de",
        "bild@2x.png",
        "info@localhost",
    ])
    assert _status_of(leads, "max.beispiel@gmail.com") == REJECT_FREEMAIL
    assert _status_of(leads, "privat.beispiel@t-online.de") == REJECT_FREEMAIL
    assert _status_of(leads, "noreply@muster.de") == REJECT_UNUSABLE
    assert _status_of(leads, "postmaster@muster.de") == REJECT_UNUSABLE
    assert _status_of(leads, "bild@2x.png") == REJECT_MALFORMED
    assert _status_of(leads, "info@localhost") == REJECT_MALFORMED


def test_prefilter_drops_a_shared_host_as_unusable_domain():
    # org_key.registered_domain refuses hosts many unrelated sites share.
    leads = prefilter(["info@wordpress.com"])
    assert leads[0].status == REJECT_NO_DOMAIN


def test_prefilter_drops_denylisted_portals():
    leads = prefilter(
        ["info@muster.de", "kontakt@portal.de"],
        denylist=frozenset({"portal.de"}),
    )
    assert _status_of(leads, "info@muster.de") == STATUS_PENDING
    assert _status_of(leads, "kontakt@portal.de") == REJECT_DENYLISTED


def test_prefilter_keeps_one_lead_per_domain():
    leads = prefilter(["info@muster.de", "buero@muster.de", "x@andere.de"])
    assert [lead.status for lead in leads] == [
        STATUS_PENDING, REJECT_DUPLICATE, STATUS_PENDING
    ]
    assert leads[1].reject_reason == "muster.de"


def test_prefilter_freemail_beats_duplicate():
    # Two private mailboxes at the same provider are both reported as freemail;
    # "your list is half gmail" is the finding the customer can act on.
    leads = prefilter(["anna.beispiel@gmail.com", "ben.beispiel@gmail.com"])
    assert [lead.status for lead in leads] == [REJECT_FREEMAIL, REJECT_FREEMAIL]


def test_prefilter_continues_a_batch_through_seen_domains():
    seen: set[str] = set()
    first = prefilter(["info@muster.de"], seen_domains=seen)
    second = prefilter(["buero@muster.de"], seen_domains=seen)
    assert first[0].status == STATUS_PENDING
    assert second[0].status == REJECT_DUPLICATE


def test_prefilter_reports_every_address_it_was_given():
    emails = ["info@muster.de", "max.beispiel@gmail.com", "kaputt"]
    assert len(prefilter(emails)) == len(emails)


# ---------------------------------------------------------------------------
# mark_existing
# ---------------------------------------------------------------------------

def test_mark_existing_by_domain_and_by_email():
    leads = prefilter(["info@muster.de", "kontakt@beispiel.de", "x@neu.de"])
    mark_existing(leads, {"muster.de": 7}, {"kontakt@beispiel.de": 9})
    assert _status_of(leads, "info@muster.de") == REJECT_EXISTING
    assert leads[0].company_id == 7
    assert _status_of(leads, "kontakt@beispiel.de") == REJECT_EXISTING
    assert leads[1].company_id == 9
    assert _status_of(leads, "x@neu.de") == STATUS_PENDING


def test_mark_existing_leaves_already_rejected_leads_alone():
    leads = prefilter(["max.beispiel@gmail.com"])
    mark_existing(leads, {"gmail.com": 7}, {})
    assert leads[0].status == REJECT_FREEMAIL
    assert leads[0].company_id == 0


# ---------------------------------------------------------------------------
# probe_domains
# ---------------------------------------------------------------------------

def test_probe_domains_splits_alive_from_dead():
    leads = prefilter(["info@lebt.de", "info@tot.de"])

    def fetch(url, timeout):
        return _Ok(url + "/") if "lebt" in url else _Fail("connection")

    alive = probe_domains(leads, fetch, parallel=2)
    assert [lead.domain for lead in alive] == ["lebt.de"]
    assert alive[0].status == STATUS_ALIVE
    assert alive[0].final_url == "https://lebt.de/"
    assert _status_of(leads, "info@tot.de") == REJECT_DEAD


def test_probe_domains_records_the_http_failure():
    leads = prefilter(["info@weg.de"])
    probe_domains(leads, lambda url, timeout: _Fail("http", 404), parallel=1)
    assert leads[0].http_status == 404
    assert "404" in leads[0].reject_reason


def test_probe_domains_survives_a_crashing_probe():
    leads = prefilter(["info@boom.de", "info@lebt.de"])

    def fetch(url, timeout):
        if "boom" in url:
            raise RuntimeError("socket exploded")
        return _Ok(url)

    alive = probe_domains(leads, fetch, parallel=1)
    assert [lead.domain for lead in alive] == ["lebt.de"]
    # The crashed one keeps its pending status rather than being called dead:
    # nothing was learned about that domain.
    assert _status_of(leads, "info@boom.de") == STATUS_PENDING


def test_probe_domains_skips_rejected_leads():
    calls: list[str] = []
    leads = prefilter(["max.beispiel@gmail.com"])

    def fetch(url, timeout):
        calls.append(url)
        return _Ok(url)

    assert probe_domains(leads, fetch) == []
    assert calls == []


def test_probe_domains_honours_stop():
    leads = prefilter([f"info@nr{i}.de" for i in range(6)])
    probe_domains(leads, lambda url, t: _Ok(url), parallel=1, is_stopped=lambda: True)
    # The first result is applied, then the pass stops.
    assert sum(1 for lead in leads if lead.status == STATUS_ALIVE) == 1


# ---------------------------------------------------------------------------
# Reporting
# ---------------------------------------------------------------------------

def test_count_by_status_and_report_lines():
    leads = [
        EmailLead(email="a@x.de", status=STATUS_IMPORTED),
        EmailLead(email="b@x.de", status=STATUS_IMPORTED),
        EmailLead(email="c@x.de", status=REJECT_FREEMAIL),
        EmailLead(email="d@x.de", status=REJECT_DEAD),
        EmailLead(email="e@x.de", status=REJECT_DEAD),
        EmailLead(email="f@x.de", status=REJECT_DEAD),
    ]
    assert count_by_status(leads) == {
        STATUS_IMPORTED: 2, REJECT_FREEMAIL: 1, REJECT_DEAD: 3
    }
    lines = report_lines_de(leads)
    assert lines[0].startswith("2 ")
    # Rejections follow, biggest group first.
    assert lines[1].startswith("3 x")
    assert lines[2].startswith("1 x")


def test_reason_de_includes_the_detail():
    lead = EmailLead(email="a@x.de")
    lead.reject(REJECT_DEAD, "timeout")
    assert "timeout" in lead.reason_de()
    assert lead.rejected is True


# ---------------------------------------------------------------------------
# org_key.is_freemail — one curated list, two callers
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("value,expected", [
    ("gmx.de", True),
    ("max.beispiel@gmx.de", True),
    ("MAX.BEISPIEL@GMX.DE", True),
    ("mail.gmx.de", True),          # the provider owns the whole zone
    ("t-online.de", True),
    ("muster-gmbh.de", False),
    ("gmxxl.de", False),            # not a suffix match
    ("", False),
])
def test_is_freemail(value, expected):
    assert is_freemail(value) is expected


def test_email_domain_still_hides_freemail_from_org_grouping():
    # The dedup key this list was originally written for must keep working.
    assert email_domain("anna.beispiel@gmx.de") == ""
    assert email_domain("a@muster-gmbh.de") == "muster-gmbh.de"


# ---------------------------------------------------------------------------
# The relaxed name gate
# ---------------------------------------------------------------------------

def test_name_upgrade_requires_a_legal_form_by_default():
    assert is_name_upgrade("", "Malerbetrieb Klaus Bauer") is False
    assert is_name_upgrade("", "Muster GmbH") is True


def test_name_upgrade_without_legal_form_when_there_is_nothing_to_protect():
    assert is_name_upgrade(
        "", "Malerbetrieb Klaus Bauer", require_legal_form=False
    ) is True


def test_relaxed_gate_accepts_a_name_without_a_legal_form():
    decision = decide_company_name(
        "Malerbetrieb Klaus Bauer",
        current_name="",
        website="https://maler-bauer.de",
        impressum_url="https://maler-bauer.de/impressum",
        final_url="https://maler-bauer.de",
        require_legal_form=False,
    )
    assert decision.accept is True
    assert decision.name == "Malerbetrieb Klaus Bauer"


@pytest.mark.parametrize("candidate,reason", [
    ("Client Challenge", "junk"),          # bot wall, not an impressum
    ("Impressum", "junk"),                 # a menu label
    ("", "empty"),
])
def test_relaxed_gate_keeps_every_other_veto(candidate, reason):
    decision = decide_company_name(
        candidate,
        current_name="",
        website="https://muster.de",
        impressum_url="https://muster.de/impressum",
        final_url="https://muster.de",
        require_legal_form=False,
    )
    assert decision.accept is False
    assert decision.reason == reason


def test_relaxed_gate_still_refuses_a_foreign_impressum():
    decision = decide_company_name(
        "Franchise Zentrale GmbH",
        current_name="",
        website="https://muster.de",
        impressum_url="https://konzern.de/impressum",
        final_url="https://muster.de",
        require_legal_form=False,
    )
    assert decision.accept is False
    assert decision.reason == "impressum_offsite"


def test_relaxed_gate_still_refuses_a_branch_entity():
    decision = decide_company_name(
        "EDEKA ZENTRALE Stiftung & Co. KG",
        current_name="",
        website="https://muster.de",
        impressum_url="https://muster.de/impressum",
        final_url="https://muster.de",
        is_branch=True,
        require_legal_form=False,
    )
    assert decision.accept is False
    assert decision.reason == "branch_entity"


def test_report_lines_say_would_have_for_a_dry_run():
    leads = [EmailLead(email="a@x.de", status=STATUS_IMPORTED)]
    assert "waeren" in report_lines_de(leads, dry_run=True)[0]
    assert "waeren" not in report_lines_de(leads)[0]

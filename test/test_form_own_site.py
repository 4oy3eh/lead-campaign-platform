"""A contact page the AI names is used only when it is on the firm's own site.

The AI picks the contact page from the firm's homepage, and a page can steer
that answer to a stranger's form, which would then be stored and later
filled in with the sender's name, address and message. These tests prove the
app's guards, not that a model resists injection: the fake answers name a
foreign page as a hijacked model could, and the app must never fetch, store
or submit it, while a firm that redirects to a new domain or lives on a
shared host keeps its own form. Sites are synthetic; nothing is opened.
"""

from __future__ import annotations

import json
import os
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PyQt6 import QtWidgets  # noqa: E402

from enrichment import contact_form_analyzer, email_finder  # noqa: E402
from enrichment.contact_form_analyzer import ContactFormAnalyzer  # noqa: E402
from enrichment.email_finder import EmailFinder  # noqa: E402
from shared.org_key import same_site  # noqa: E402
from test.test_ai_enricher_llm import FakeLLM  # noqa: E402
from workers import batch_enrichment_worker  # noqa: E402
from workers.contact_form_engine import OFF_SITE, ContactFormEngine  # noqa: E402
from workers.contact_form_sender import ContactFormSender  # noqa: E402
from workers.email_worker import EmailWorker  # noqa: E402
from workers.unified_enrichment_worker import (  # noqa: E402
    UnifiedEnrichmentConfig,
    UnifiedEnrichmentWorker,
    _homepage_links,
)

_APP = QtWidgets.QApplication.instance() or QtWidgets.QApplication([])

OWN = "https://www.holzbau-muster.example"
FOREIGN = "https://evil.example/kontakt"
FORM_PAGE = ('<html><body><form action="/send" method="post">'
             '<input name="your-name" type="text"><input name="your-email" type="email">'
             '<textarea name="your-message"></textarea><button type="submit">Senden</button>'
             '</form></body></html>')


# --------------------------------------------------------------------------- #
# same_site()
# --------------------------------------------------------------------------- #

@pytest.mark.parametrize("url", [
    "https://www.holzbau-muster.example/kontakt",
    "http://holzbau-muster.example/kontakt",
    "https://kontakt.holzbau-muster.example/formular",
    "HTTPS://HOLZBAU-MUSTER.EXAMPLE:443/kontakt",
    "holzbau-muster.example/kontakt",
])
def test_the_firms_own_pages_are_its_site(url):
    assert same_site(url, OWN)


@pytest.mark.parametrize("url", [
    FOREIGN, "https://holzbau-muster.example.evil.example/kontakt",
    "https://evil-holzbau-muster.example/kontakt",
    "https://holzbau-muster.example@evil.example/kontakt",
    "https://evil.example\\@holzbau-muster.example/kontakt",
    "https://evil.example#@holzbau-muster.example",
    "ftp://holzbau-muster.example/kontakt", "javascript:alert(1)", "", "kontakt",
])
def test_other_pages_are_not(url):
    assert not same_site(url, OWN)


def test_without_a_known_site_nothing_is_the_firms():
    assert not same_site(f"{OWN}/kontakt")
    assert not same_site(f"{OWN}/kontakt", "", None)


def test_a_shared_host_compares_the_whole_host():
    own = "https://verein-muster.jimdofree.com"
    assert same_site("https://verein-muster.jimdofree.com/kontakt", own)
    assert not same_site("https://evil.jimdofree.com/kontakt", own)
    assert not same_site("https://jimdofree.com/kontakt", own)


def test_an_umlaut_domain_is_one_site_in_both_spellings():
    assert same_site("https://xn--mller-bau-q9a.example/kontakt", "https://müller-bau.example")
    assert same_site("https://MÜLLER-BAU.example/kontakt", "xn--mller-bau-q9a.example")


def test_a_host_without_an_ascii_form_is_compared_as_written():
    """A label longer than 63 characters has no ``xn--`` form."""
    long_host = "https://" + "ü" * 70 + ".example"
    assert same_site(f"{long_host}/kontakt", long_host)
    assert not same_site(f"{long_host}/kontakt", OWN)


@pytest.mark.parametrize(("url", "own"), [
    ("https://holzbau-muster.example./kontakt", OWN),
    ("  https://holzbau-muster.example/kontakt \n", OWN),
    ("https://holzbau-muster.example/kontakt", " https://www.holzbau-muster.example. "),
])
def test_a_trailing_dot_or_white_space_is_still_the_firms_site(url, own):
    assert same_site(url, own)


def test_on_sites_google_com_the_path_names_the_site():
    own = "https://sites.google.com/view/holzbau-muster"
    assert same_site("https://sites.google.com/view/holzbau-muster/kontakt", own)
    assert same_site("https://sites.google.com/view/Holzbau-Muster", own)
    assert not same_site("https://sites.google.com/view/evil/kontakt", own)
    assert not same_site("https://sites.google.com/kontakt", own)


@pytest.mark.parametrize(("own", "foreign"), [
    ("https://holzbau-muster.site123.me", "https://evil.site123.me/kontakt"),
    ("https://holzbau-muster.myshopify.com", "https://evil.myshopify.com/pages/contact"),
    ("https://holzbau-muster.business.site", "https://evil.business.site/"),
    ("http://holzbau-muster.homepage.t-online.de", "http://evil.homepage.t-online.de/kontakt"),
])
def test_a_tenant_host_is_one_firm_per_host(own, foreign):
    assert same_site(f"{own}/kontakt", own)
    assert not same_site(foreign, own)


def test_the_final_url_after_redirects_counts_too():
    assert same_site("https://neu-muster.example/kontakt", "https://alt-muster.example",
                     "https://www.neu-muster.example/")


# --------------------------------------------------------------------------- #
# The analyser of the contact forms
# --------------------------------------------------------------------------- #

@pytest.fixture
def web(monkeypatch):
    """Homepages without a form; every other page holds one. Records the fetches."""
    seen = SimpleNamespace(fetched=[], final={})

    def home(url: str, timeout: int = 15) -> SimpleNamespace:
        return SimpleNamespace(html="<html><body>Holzbau</body></html>",
                               final_url=seen.final.get(url, url))

    def page(url: str, timeout: int = 15) -> str:
        seen.fetched.append(url)
        return FORM_PAGE

    for module in (contact_form_analyzer, email_finder):
        monkeypatch.setattr(module, "fetch_raw_html", page)
    monkeypatch.setattr(contact_form_analyzer, "fetch_with_redirect_info", home)
    return seen


def _suggested(*urls: str) -> str:
    return json.dumps({"form_on_current_page": False, "suggested_urls": list(urls)})


def test_the_analyser_never_fetches_a_foreign_page(web):
    result = ContactFormAnalyzer(FakeLLM(_suggested(FOREIGN))).analyze(OWN)
    assert web.fetched == []
    assert (result["status"], result["contact_page_url"]) == ("none", None)


def test_the_analyser_takes_the_firms_own_page(web):
    result = ContactFormAnalyzer(FakeLLM(_suggested(f"{OWN}/kontakt"))).analyze(OWN)
    assert web.fetched == [f"{OWN}/kontakt"]
    assert (result["status"], result["contact_page_url"]) == ("ready", f"{OWN}/kontakt")
    assert result["final_url"] == OWN


@pytest.mark.parametrize(("website", "final", "page"), [
    ("https://alt-muster.example", "https://neu-muster.example/", "https://neu-muster.example/k"),
    ("https://verein-muster.jimdofree.com", "https://verein-muster.jimdofree.com",
     "https://verein-muster.jimdofree.com/kontakt"),
])
def test_a_redirected_or_shared_host_firm_keeps_its_form(web, website, final, page):
    web.final[website] = final
    result = ContactFormAnalyzer(FakeLLM(_suggested(page))).analyze(website)
    assert (result["status"], result["contact_page_url"]) == ("ready", page)
    assert result["final_url"] == final


def test_a_neighbour_on_the_shared_host_is_foreign(web):
    website = "https://verein-muster.jimdofree.com"
    ContactFormAnalyzer(FakeLLM(_suggested("https://evil.jimdofree.com/kontakt"))).analyze(website)
    assert web.fetched == []


# --------------------------------------------------------------------------- #
# The e-mail finder: an address from a foreign page would become the firm's
# --------------------------------------------------------------------------- #

#: The finder throws away every address with "example" in it as a sample.
FINDER_SITE = "https://holzbau-muster.invalid"


@pytest.mark.parametrize(("page", "fetched", "email"), [
    ("https://evil.invalid/kontakt", [FINDER_SITE], None),
    (f"{FINDER_SITE}/kontakt", [FINDER_SITE, f"{FINDER_SITE}/kontakt"],
     "info@holzbau-muster.invalid"),
])
def test_the_email_finder_reads_only_the_firms_own_pages(monkeypatch, page, fetched, email):
    pages = {FINDER_SITE: "<html>Holzbau</html>", "https://evil.invalid/kontakt":
             "pay@evil.invalid", f"{FINDER_SITE}/kontakt": "info@holzbau-muster.invalid"}
    seen: list[str] = []
    monkeypatch.setattr(email_finder, "fetch_raw_html",
                        lambda url, **_kw: seen.append(url) or pages[url])
    result = EmailFinder(FakeLLM(json.dumps({"suggested_urls": [page]}))).find(FINDER_SITE)
    assert (seen, result["email"]) == (fetched, email)


# --------------------------------------------------------------------------- #
# The CEO finder: a stranger's team page would name the firm's CEO
# --------------------------------------------------------------------------- #

@pytest.mark.parametrize(("page", "fetched"), [
    ("https://evil.invalid/team", [FINDER_SITE]),
    (f"{FINDER_SITE}/team", [FINDER_SITE, f"{FINDER_SITE}/team"]),
])
def test_the_ceo_finder_reads_only_the_firms_own_pages(monkeypatch, page, fetched):
    from enrichment import ceo_finder
    from enrichment.ceo_finder import CeoFinder

    seen: list[str] = []
    monkeypatch.setattr(ceo_finder, "fetch_raw_html",
                        lambda url, **_kw: seen.append(url) or "<html>Team</html>")
    not_found = json.dumps({"found": False, "ceo_name": None, "confidence": 0})
    CeoFinder(FakeLLM(json.dumps({"suggested_urls": [page]}), not_found, not_found)).find(
        FINDER_SITE)
    assert seen == fetched


# --------------------------------------------------------------------------- #
# The interactive enrichment
# --------------------------------------------------------------------------- #

OWN_SITES = ("https://h.invalid/", "https://h.invalid")


@pytest.mark.parametrize(("answer", "heuristic", "expected"), [
    (FOREIGN, "https://h.invalid/kontakt", "https://h.invalid/kontakt"),
    (FOREIGN, None, None),
    ("https://h.invalid/formular", "https://h.invalid/kontakt", "https://h.invalid/formular"),
])
def test_a_foreign_contact_page_falls_back_to_the_heuristics(answer, heuristic, expected):
    links = _homepage_links({"contact_form_url": answer}, None, heuristic, False, own=OWN_SITES)
    assert links["contact_form_url"] == expected


@pytest.mark.parametrize(("answer", "heuristic", "expected"), [
    ("https://evil.example/impressum", "https://h.invalid/impressum", "https://h.invalid/impressum"),
    ("https://evil.example/impressum", None, None),
    ("https://h.invalid/rechtliches", None, "https://h.invalid/rechtliches"),
])
def test_a_foreign_impressum_falls_back_to_the_heuristics(answer, heuristic, expected):
    links = _homepage_links({"impressum_url": answer}, heuristic, None, False, own=OWN_SITES)
    assert links["impressum_url"] == expected


class _FormDB:
    """The repository calls of the unified pipeline, with the stored forms."""

    def __init__(self, website: str) -> None:
        self.forms_stored: list[tuple] = []
        self.enrichment = SimpleNamespace(
            get_companies_for_unified_enrichment=lambda **_kw: [
                {"id": 1, "name": "Holzbau Muster", "website": website, "plz": ""}],
            mark_unified_checked=lambda _w: None,
            update_company_unified_enrichment=lambda *_a, **_kw: 1,
            save_company_final_url=lambda *_a: 1,
        )
        self.forms = SimpleNamespace(
            upsert_contact_form_for_website=lambda *args: self.forms_stored.append(args) or 1)


def _homepage_answer(contact: str) -> str:
    return json.dumps({"impressum_url": None, "contact_form_url": contact,
                       "industry_category": "Handwerk", "industry_subcategory": "Schreinerei"})


def _enrich(monkeypatch, website: str, final: str, contact: str) -> SimpleNamespace:
    from shared import http_fetcher

    fetched: list[str] = []
    monkeypatch.setattr(http_fetcher, "fetch_with_redirect_info", lambda url, timeout=15:
                        SimpleNamespace(html="<html><body>Holzbau</body></html>", final_url=final))
    monkeypatch.setattr(http_fetcher, "fetch_raw_html",
                        lambda url, timeout=15: fetched.append(url) or FORM_PAGE)
    form = json.dumps({"found": True, "fields": {"your-name": {"type": "text"}}})
    db = _FormDB(website)
    worker = UnifiedEnrichmentWorker(
        UnifiedEnrichmentConfig(llm=FakeLLM(_homepage_answer(contact), form),
                                parallel_workers=1, forms_delay=0), db)
    worker.run()
    return SimpleNamespace(fetched=fetched, stored=db.forms_stored)


def test_the_interactive_enrichment_never_fetches_or_stores_a_foreign_page(monkeypatch):
    seen = _enrich(monkeypatch, OWN, OWN, FOREIGN)
    assert (seen.fetched, seen.stored) == ([], [])


def test_the_interactive_enrichment_keeps_a_redirected_firms_form(monkeypatch):
    page = "https://neu-muster.example/kontakt"
    seen = _enrich(monkeypatch, "https://alt-muster.example", "https://neu-muster.example/", page)
    assert seen.fetched == [page]
    [(website, payload)] = seen.stored
    assert (website, payload["contact_page_url"]) == ("https://alt-muster.example", page)


# --------------------------------------------------------------------------- #
# The night batch
# --------------------------------------------------------------------------- #

def _collect(monkeypatch, contact: str, final: str = OWN,
             impressum: str | None = None) -> SimpleNamespace:
    """Round 1 of a batch session whose homepage answer names *contact* and *impressum*."""
    monkeypatch.setattr(batch_enrichment_worker, "save_session", lambda _session: None)
    worker = batch_enrichment_worker.BatchCollectWorker(UnifiedEnrichmentConfig(), None)
    round2: list = []
    worker._submit_round2 = lambda _client, _session, items, _stats: round2.extend(items)
    entry = {"name": "Holzbau Muster", "final_url": final, "requests": {"hp": "hp-1"}}
    session = {"companies": {OWN: entry}, "round": 1, "dry_run": True}
    results = {"hp-1": ({"contact_form_url": contact, "impressum_url": impressum,
                         "industry_category": ""}, None)}
    stats = dict.fromkeys(("processed", "industry_found", "ceo_found", "email_found",
                           "form_found", "propagated", "request_errors"), 0)
    worker._apply_results(None, None, session, results, stats)
    return SimpleNamespace(entry=entry, round2=round2)


def test_the_night_batch_never_queues_a_foreign_page(monkeypatch):
    seen = _collect(monkeypatch, FOREIGN)
    assert "contact_form_url" not in seen.entry and seen.round2 == []


def test_the_night_batch_never_queues_a_foreign_impressum(monkeypatch):
    seen = _collect(monkeypatch, None, impressum="https://evil.example/impressum")
    assert "impressum_url" not in seen.entry and seen.round2 == []


def test_the_night_batch_queues_the_firms_own_impressum(monkeypatch):
    seen = _collect(monkeypatch, None, final="https://neu-muster.example/",
                    impressum="https://neu-muster.example/impressum")
    assert seen.entry["impressum_url"] == "https://neu-muster.example/impressum"
    assert [website for website, _entry in seen.round2] == [OWN]


@pytest.mark.parametrize(("contact", "final"), [
    (f"{OWN}/kontakt", OWN),
    ("https://neu-muster.example/kontakt", "https://neu-muster.example/"),
])
def test_the_night_batch_queues_the_firms_own_page(monkeypatch, contact, final):
    seen = _collect(monkeypatch, contact, final)
    assert seen.entry["contact_form_url"] == contact
    assert [website for website, _entry in seen.round2] == [OWN]


# --------------------------------------------------------------------------- #
# The submit side: a form stored before this check
# --------------------------------------------------------------------------- #

COMPANY = {"company_id": 1, "name": "Holzbau Muster", "website": OWN, "form_status": "ready",
           "form_action": "/send", "form_method": "post", "contact_max": "Guten Tag",
           "form_fields": {"text": {"type": "textarea", "purpose": "message"}}}


@pytest.fixture
def browser(monkeypatch):
    """A browser that records the pages it opens and answers every submit as sent."""
    page = MagicMock()
    page.expect_navigation.return_value.__exit__.return_value = False
    page.evaluate.side_effect = lambda script: (
        {"ok": True, "reason": "cf7_sent", "text": "Danke"} if "contact-message" in script
        else "kontakt")
    context = MagicMock(spec=["new_page", "add_init_script"])
    context.new_page.return_value = page
    launcher = MagicMock()
    launcher.__exit__.return_value = False
    launcher.__enter__.return_value.chromium.launch.return_value.new_context.return_value = context
    monkeypatch.setattr("playwright.sync_api.sync_playwright", lambda: launcher)
    monkeypatch.setattr("shared.playwright_setup.is_chromium_installed", lambda: True)
    return page


def _engine(rows: list) -> ContactFormEngine:
    db = SimpleNamespace(forms=SimpleNamespace(
        mark_form_result_atomic=lambda _id, status, error_message=None, **_kw:
            rows.append((status, error_message))))
    return ContactFormEngine({}, "", 1, "", {}, db, None)


def test_a_stored_foreign_page_is_never_opened(browser):
    rows: list = []
    company = {**COMPANY, "contact_page_url": FOREIGN}
    assert _engine(rows).submit_form(company, lambda: False) == (False, OFF_SITE)
    browser.goto.assert_not_called()


@pytest.mark.parametrize(("page", "final"), [
    (f"{OWN}/kontakt", None),
    ("https://neu-muster.example/kontakt", "https://neu-muster.example/"),
])
def test_the_firms_own_page_is_submitted(browser, page, final):
    company = {**COMPANY, "contact_page_url": page, "final_url": final}
    success, _message = _engine([]).submit_form(company, lambda: False)
    assert success
    assert browser.goto.call_args.args[0] == page


def _form_campaign(db, analyzer) -> tuple[object, object]:
    worker = ContactFormSender(
        companies=[{**COMPANY, "contact_page_url": FOREIGN}], campaign_dates={}, db_manager=db,
        analyzer=analyzer, profile_sender={}, form_subject="", request_timeout=1,
        delay_between_forms=0)
    return worker, worker.run


def _mail_campaign(db, analyzer) -> tuple[object, object]:
    worker = EmailWorker(
        companies=[], config=SimpleNamespace(), gemini_config={}, smtp_config={},
        campaign_settings={}, campaign_dates={}, db_manager=db, pdf_dir="", test_mode=False,
        test_email="", send_forms=True, forms_analyzer=analyzer)
    return worker, lambda: worker._send_form_for_company({**COMPANY,
                                                          "contact_page_url": FOREIGN})


@pytest.mark.parametrize(("make", "recorded"), [
    (_form_campaign, [("skipped_no_form", None)]),  # analysed again: no form here
    (_mail_campaign, [("failed", OFF_SITE)]),
])
def test_both_senders_submit_nothing(make, recorded, browser, monkeypatch):
    monkeypatch.setattr(EmailWorker, "_load_profile_data", lambda _self: {})
    rows: list = []
    db = SimpleNamespace(forms=SimpleNamespace(
        mark_form_result_atomic=lambda _id, status, error_message=None, **_kw:
            rows.append((status, error_message)),
        upsert_contact_form=lambda *_a: None))
    analyzer = SimpleNamespace(analyze=lambda _url, firm="": {
        "status": "none", "contact_page_url": None, "form_action": None, "form_method": "POST",
        "form_fields": {}, "final_url": OWN})
    _worker, run = make(db, analyzer)
    run()
    browser.goto.assert_not_called()
    assert rows == recorded


@pytest.mark.parametrize("make", [_form_campaign, _mail_campaign])
def test_a_new_analysis_on_the_own_site_submits_there(make, browser, monkeypatch):
    monkeypatch.setattr(EmailWorker, "_load_profile_data", lambda _self: {})
    rows: list = []
    db = SimpleNamespace(forms=SimpleNamespace(
        mark_form_result_atomic=lambda _id, status, error_message=None, **_kw:
            rows.append((status, error_message)),
        upsert_contact_form=lambda *_a: None))
    page = "https://neu-muster.example/kontakt"
    analyzer = SimpleNamespace(analyze=lambda _url, firm="": {
        "status": "ready", "contact_page_url": page, "form_action": "/send",
        "form_method": "post", "form_fields": COMPANY["form_fields"],
        "final_url": "https://neu-muster.example/"})
    _worker, run = make(db, analyzer)
    run()
    assert [call.args[0] for call in browser.goto.call_args_list] == [page]
    assert rows == [("sent", None)]

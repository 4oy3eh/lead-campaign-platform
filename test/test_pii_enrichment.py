"""The privacy filter at the enrichment's AI call sites.

Each call site of the table below sends what its policy lets through:

- ``FULL_HTML`` (page finders, homepage and form analysers): no name, email
  address, phone number or IBAN of the page, while links and form fields
  stay;
- ``MINIMISE`` (CEO extraction, imprint analysers): names and email
  addresses stay, phone numbers and IBANs go;
- ``NONE`` (CEO validation, website finder, discovery): unchanged.

The page text is a value of the call, never spliced into the prompt. With
the switch off nothing changes; with it on and the model missing nothing is
sent and the enrichment stops with its stop text. The pages are the
synthetic fixture of ``test/fixtures/pii_de/html_pages.py``.
"""

from __future__ import annotations

import ast
import contextlib
import json
import re
import time
from collections.abc import Callable
from pathlib import Path

import pytest

from shared.i18n import tr
from shared.i18n_keys import K
from shared.llm import pii
from shared.llm.errors import ErrorKind, LLMError
from shared.llm.pii import Policy
from test.fixtures.pii_de.docs import DOCS
from test.fixtures.pii_de.html_pages import (
    CONTACT,
    FIRM,
    HTML_DOCS,
    IMPRESSUM,
    MARKUP_NAMES,
    STRUCTURE,
    TEAM,
    big_page,
)
from test.test_llm_client import FakeAdapter, _client

ROOT = Path(__file__).parent.parent
URL = "https://zimmerei-lindenhof.example"
#: An imprint as plain text, the input of the imprint analysers.
IMPRESSUM_TEXT = DOCS[0]


def _values(doc, kinds: str) -> list[str]:
    """The marked values of *doc* of the given kinds (``PETIK``)."""
    return [span.value for span in doc.parse()[1] if span.kind in kinds]


# --------------------------------------------------------------------------- #
# The filter on HTML
# --------------------------------------------------------------------------- #

@pytest.mark.parametrize("doc", HTML_DOCS, ids=["team", "impressum", "contact"])
def test_full_html_removes_the_pages_personal_data_and_keeps_its_markup(doc):
    page = doc.parse()[0]
    out = pii.redact({"html": page}, Policy.FULL_HTML, keep=[FIRM]).values["html"]
    assert [value for value in _values(doc, "PETI") if value in out] == []
    assert [value for value in _values(doc, "K") if value not in out] == []
    assert [markup for markup in STRUCTURE if markup in page and markup not in out] == []


def test_a_name_written_with_references_is_found_and_decoded_in_the_mapping():
    result = pii.redact({"html": IMPRESSUM.parse()[0]}, Policy.FULL_HTML, keep=[FIRM])
    assert "Wei&szlig;" not in result.values["html"]
    assert "Jürgen Weiß" in result.mapping.values()


def test_a_name_split_by_tags_keeps_the_tags():
    out = pii.redact({"html": TEAM.parse()[0]}, Policy.FULL_HTML, keep=[FIRM]).values["html"]
    assert "Ansprechpartner: <strong>[PERSON_" in out
    start = out.index("<strong>") + len("<strong>")
    placeholder = out[start:out.index("</strong>")]
    assert f"<strong>{placeholder}</strong> <em>{placeholder}</em>" in out


def _markup_names() -> tuple[str, str]:
    """The page of :data:`MARKUP_NAMES` and what ``FULL_HTML`` makes of it."""
    page = MARKUP_NAMES.parse()[0]
    return page, pii.redact({"html": page}, Policy.FULL_HTML, keep=[FIRM]).values["html"]


@pytest.mark.parametrize("place, before, after", [
    ("JSON-LD", '"founder":{"@type":"Person","name":"', '"}}'),
    ("data attribute", 'data-person="', '" title='),
    ("encoded title", 'title="', '"></div>'),
    ("hidden value", 'name="ansprechpartner" value="', '">'),
    ("slug", '<a href="/team/', '">Team'),
    ("transliterated slug", '<a href="/team/', '">B&uuml;ro'),
    ("folded slug", '<a href="/team/', '/kontakt">Mail'),
])
def test_a_visible_name_is_removed_from_the_markup_too(place, before, after):
    _page, out = _markup_names()
    pattern = re.escape(before) + r"(\[PERSON_\d+\])" + re.escape(after)
    assert re.search(pattern, out), place


def test_names_in_markup_leave_the_rest_of_it():
    page, out = _markup_names()
    assert [value for value in _values(MARKUP_NAMES, "P") if value in out] == []
    for markup in ('href="/kontakt"', 'action="/rueckruf"', 'name="nachricht"',
                   '"name":"Zimmerei Lindenhof GmbH"', 'class="card"'):
        assert markup in page and markup in out


def test_a_name_and_its_spellings_in_markup_get_one_placeholder():
    result = pii.redact({"html": MARKUP_NAMES.parse()[0]}, Policy.FULL_HTML, keep=[FIRM])
    originals = sorted(result.mapping.values())
    assert originals.count("Thomas Berger") == 1 and originals.count("Jürgen Weiß") == 1
    assert "thomas-berger" in originals  # a slug restores as the slug


@pytest.mark.parametrize("slug", ["hans-mueller-bau", "hans-muller-bau", "hans_müller_bau"])
def test_a_slug_of_the_firms_own_name_stays_in_any_spelling(slug):
    page = (f'<p>Inhaber: Hans Müller</p><a href="/{slug}/kontakt">Kontakt</a>'
            '<p>Ansprechpartner: Jürgen Weiß</p><a href="/team/juergen-weiss">Team</a>')
    out = pii.redact({"html": page}, Policy.FULL_HTML, keep=["Hans Müller Bau"]).values["html"]
    assert "Inhaber: Hans Müller" in out
    assert f'href="/{slug}/kontakt"' in out
    assert "Jürgen Weiß" not in out and "juergen-weiss" not in out


def test_mailto_and_tel_links_lose_the_address_but_stay_links():
    out = pii.redact({"html": TEAM.parse()[0]}, Policy.FULL_HTML, keep=[FIRM]).values["html"]
    assert 'href="mailto:[E-MAIL_' in out and 'href="tel:[TELEFON_' in out


@pytest.mark.parametrize("doc", HTML_DOCS, ids=["team", "impressum", "contact"])
def test_minimise_keeps_names_and_emails_but_no_phones_or_ibans(doc):
    page = doc.parse()[0]
    out = pii.redact({"text": page}, Policy.MINIMISE).values["text"]
    assert [value for value in _values(doc, "TI") if value in out] == []
    assert [value for value in _values(doc, "PEK") if value not in out] == []


def test_the_language_model_never_reads_markup_or_a_long_run(monkeypatch):
    engine = pii._engine()
    read: list[str] = []
    analyze = engine._analyzer.analyze

    def spy(text: str, **kwargs: object) -> list:
        read.append(text)
        return analyze(text=text, **kwargs)

    monkeypatch.setattr(engine._analyzer, "analyze", spy)
    pii.redact({"html": CONTACT.parse()[0]}, Policy.FULL_HTML)
    [text] = read
    assert "<" not in text and "href" not in text and "Kontakt" in text
    assert max(len(word) for word in text.split()) <= 64
    assert "Qm9yZWFs" not in text


@pytest.mark.timing
@pytest.mark.parametrize("policy", [Policy.FULL, Policy.FULL_HTML])
@pytest.mark.parametrize("token", ["a," * 50_000, "Ab/" * 30_000])
def test_a_long_token_takes_no_seconds(policy, token):
    pii._engine()
    started = time.perf_counter()
    pii.redact({"text": f"Kontakt: {token} Ende"}, policy)
    assert time.perf_counter() - started < 0.5


@pytest.mark.timing
def test_a_page_of_100k_characters_is_filtered_in_time():
    page = big_page()
    assert len(page) == 100_000
    pii._engine()
    started = time.perf_counter()
    out = pii.redact({"html": page}, Policy.FULL_HTML, keep=[FIRM]).values["html"]
    assert time.perf_counter() - started < 1.5
    assert [value for value in _values(TEAM, "PETI") if value in out] == []


def test_a_cut_page_ends_before_the_limit_and_never_inside_an_address():
    page = TEAM.parse()[0]
    address = "m.graessle@zimmerei-lindenhof.example"
    limit = page.index(address) + 10
    out = pii.redact({"html": page}, Policy.FULL_HTML, limit=limit).values["html"]
    assert len(out) < limit + 20 and "m.graessle" not in out


# --------------------------------------------------------------------------- #
# The call sites
# --------------------------------------------------------------------------- #

def _unified(llm):
    from workers.unified_enrichment_worker import (
        UnifiedEnrichmentConfig,
        UnifiedEnrichmentWorker,
    )

    worker = UnifiedEnrichmentWorker(UnifiedEnrichmentConfig(llm=llm), None)
    assert worker._load_prompts()
    return worker


def _ceo_prompt() -> str:
    return (ROOT / "prompts" / "ceo_extraction.txt").read_text(encoding="utf-8")


def _ceo_extraction(llm) -> None:
    from enrichment.ceo_gemini_client import CeoClient

    with contextlib.suppress(ValueError):  # the fake answer is no JSON of the schema
        CeoClient(llm).extract_ceo_from_impressum(1, IMPRESSUM_TEXT.parse()[0], _ceo_prompt())


def _sites() -> dict[str, tuple[Policy, object, Callable]]:
    """Per call site: its policy, the document it reads, and the call."""
    from enrichment.ceo_finder import CeoFinder
    from enrichment.contact_form_analyzer import ContactFormAnalyzer
    from enrichment.email_finder import EmailFinder

    team, contact, imprint = TEAM.parse()[0], CONTACT.parse()[0], IMPRESSUM_TEXT.parse()[0]
    return {
        "homepage analyser": (Policy.FULL_HTML, TEAM,
                              lambda llm: _unified(llm)._call_homepage_analyzer(team, URL)),
        "unified form analyser": (Policy.FULL_HTML, CONTACT,
                                  lambda llm: _unified(llm)._call_contact_form_analyze(
                                      contact, URL)),
        "CEO page finder": (Policy.FULL_HTML, TEAM,
                            lambda llm: CeoFinder(llm)._find_team_page(team, URL)),
        "email finder contact pages": (Policy.FULL_HTML, TEAM,
                                       lambda llm: EmailFinder(llm)._find_contact_urls(team, URL)),
        "form analyser contact pages": (Policy.FULL_HTML, TEAM,
                                        lambda llm: ContactFormAnalyzer(llm=llm)
                                        ._find_contact_urls(team, URL)),
        "form analyser": (Policy.FULL_HTML, CONTACT,
                          lambda llm: ContactFormAnalyzer(llm=llm)._gemini_analyze(contact, URL)),
        "unified Impressum analyser": (Policy.MINIMISE, IMPRESSUM_TEXT,
                                       lambda llm: _unified(llm)._call_impressum_analyzer(imprint)),
        "unified Impressum and form analyser": (
            Policy.MINIMISE, IMPRESSUM_TEXT,
            lambda llm: _unified(llm)._call_impressum_and_form(imprint, contact, URL)),
        "CEO from page": (Policy.MINIMISE, IMPRESSUM_TEXT,
                          lambda llm: CeoFinder(llm)._extract_ceo(imprint, URL)),
        "CEO extraction": (Policy.MINIMISE, IMPRESSUM_TEXT, _ceo_extraction),
    }


SITES = list(_sites())


def _sent(call: Callable, switch: bool = True) -> str:
    """The prompt *call* sends through a real LLM client."""
    adapter = FakeAdapter()
    llm = _client(adapter)
    llm.privacy_filter = lambda: switch
    call(llm)
    # The combined imprint and form call falls back to two single calls
    # when the (fake) answer is no JSON: its own prompt is the first one.
    return adapter.prompts[0][1]


@pytest.mark.parametrize("site", SITES)
def test_each_call_site_sends_what_its_policy_lets_through(site):
    policy, doc, call = _sites()[site]
    prompt = _sent(call)
    gone = "PETI" if policy is Policy.FULL_HTML else "TI"
    assert [value for value in _values(doc, gone) if value in prompt] == []
    assert URL in prompt or "base_url" not in prompt
    if policy is Policy.MINIMISE:
        assert [value for value in _values(doc, "P")[:1] if value not in prompt] == []


@pytest.mark.parametrize("site", SITES)
def test_with_the_switch_off_each_call_site_sends_the_page_as_today(site):
    _policy, doc, call = _sites()[site]
    prompt = _sent(call, switch=False)
    assert any(value in prompt for value in _values(doc, "PETI"))
    assert "[PERSON_" not in prompt and "[TELEFON_" not in prompt


def test_the_form_analysers_keep_the_fields_the_analysers_need():
    page = CONTACT.parse()[0]
    sent = _sent(_sites()["form analyser"][2])
    assert [markup for markup in STRUCTURE if markup in page and markup not in sent] == []


def test_a_hidden_fields_value_comes_back_restored():
    from enrichment.contact_form_analyzer import ContactFormAnalyzer

    class Echo(FakeAdapter):
        """Answers with the hidden field's value as the prompt holds it."""

        def generate(self, entry, prompt: str, **_options: object) -> tuple[str, dict]:
            self.prompts.append((entry.number, prompt))
            value = prompt.split('name="recipient" value="')[1].split('"')[0]
            answer = {"found": True, "fields": {"recipient": {"type": "hidden", "value": value}}}
            return json.dumps(answer), {"input": 1, "output": 1, "thinking": 0}

    adapter = Echo()
    result = ContactFormAnalyzer(llm=_client(adapter))._gemini_analyze(CONTACT.parse()[0], URL)
    assert 'value="[E-MAIL_' in adapter.prompts[0][1]
    assert result["fields"]["recipient"]["value"] == "anfrage@zimmerei-lindenhof.example"


#: Form field names that look like a loose placeholder variant.
FIELD_NAMES = ["email_1", "telefon_1", "vfb-email-1", "email-1", "person_1", "E-Mail_1"]


class _FormEcho(FakeAdapter):
    """Answers a form prompt with the field names above and the hidden recipient's value."""

    def generate(self, entry, prompt: str, **_options: object) -> tuple[str, dict]:
        self.prompts.append((entry.number, prompt))
        value = re.search(r'name="recipient"[^>]*value="([^"]*)"', prompt).group(1)
        fields = {name: {"type": "text", "name": name} for name in FIELD_NAMES}
        fields["recipient"] = {"type": "hidden", "value": value}
        answer = {"found": True, "form_action": "/kontakt/senden", "form_method": "post",
                  "fields": fields, "has_captcha": False, "is_js_only": False}
        return json.dumps(answer), {"input": 1, "output": 1, "thinking": 0}


def _form_page() -> str:
    """The contact page with the fields of :data:`FIELD_NAMES` added to its form."""
    inputs = "".join(f'<input type="text" name="{name}">' for name in FIELD_NAMES)
    hint = "<p>Rückruf unter 0931 4471234</p>"
    return CONTACT.parse()[0].replace("</form>", inputs + hint + "</form>")


@pytest.mark.parametrize("site", ["form analyser", "unified form analyser"])
def test_form_field_names_like_a_placeholder_stay_and_the_recipient_is_restored(site):
    from enrichment.contact_form_analyzer import ContactFormAnalyzer

    adapter = _FormEcho()
    llm = _client(adapter)
    if site == "form analyser":
        result = ContactFormAnalyzer(llm=llm)._gemini_analyze(_form_page(), URL)
    else:
        result = _unified(llm)._call_contact_form_analyze(_form_page(), URL)
    prompt = adapter.prompts[0][1]
    assert "[TELEFON_" in prompt and "[E-MAIL_" in prompt
    fields = result["fields"]
    assert [name for name in FIELD_NAMES if fields.get(name, {}).get("name") != name] == []
    assert fields["recipient"]["value"] == "anfrage@zimmerei-lindenhof.example"


def test_restore_exact_takes_only_the_filters_own_spelling():
    mapping = {"[E-MAIL_1]": "info@firma.example", "[TELEFON_1]": "0931 1234567",
               "[PERSON_1]": "Jürgen Weiß", "[IBAN_1]": "DE89 3704 0044 0532 0130 00"}
    text = ('{"to": "[E-MAIL_1]", "tel": "[TELEFON_1]", "who": "[PERSON_1]", "iban": "[IBAN_1]", '
            '"fields": ["email_1", "telefon_1", "vfb-email-1", "email-1", "person_1", '
            '"[e-mail_1]", "[ E-MAIL_1 ]", "EMAIL_1", "[E-MAIL_2]"]}')
    assert pii.restore_exact(text, mapping) == (
        '{"to": "info@firma.example", "tel": "0931 1234567", "who": "Jürgen Weiß", '
        '"iban": "DE89 3704 0044 0532 0130 00", "fields": ["email_1", "telefon_1", '
        '"vfb-email-1", "email-1", "person_1", "[e-mail_1]", "[ E-MAIL_1 ]", "EMAIL_1", '
        '"[E-MAIL_2]"]}')


OWNER_FIRM = "Hans Müller Bau GmbH"
#: A page of a firm named after its owner, with one other person on it.
OWNER_PAGE = ('<html><body><h1>Hans Müller Bau GmbH</h1><p>Inhaber: Hans Müller. '
              'Ansprechpartnerin: Frau Svenja Krause, Telefon 0931 4471234</p>'
              '<a href="/kontakt">Kontakt</a><form action="/k" method="post">'
              '<p>Ihre Anfrage an Hans Müller Bau GmbH, Inhaber Hans Müller</p>'
              '<input type="text" name="email"></form></body></html>')


def _keep_sites() -> dict[str, Callable]:
    """Per FULL_HTML call site: the call with the page and the firm's name."""
    from enrichment.ceo_finder import CeoFinder
    from enrichment.contact_form_analyzer import ContactFormAnalyzer
    from enrichment.email_finder import EmailFinder

    page, firm = OWNER_PAGE, OWNER_FIRM
    return {
        "homepage analyser": lambda llm: _unified(llm)._call_homepage_analyzer(page, URL, firm),
        "unified form analyser": lambda llm: _unified(llm)._call_contact_form_analyze(
            page, URL, firm),
        "CEO page finder": lambda llm: CeoFinder(llm)._find_team_page(page, URL, firm),
        "email finder contact pages": lambda llm: EmailFinder(llm)._find_contact_urls(
            page, URL, firm),
        "form analyser contact pages": lambda llm: ContactFormAnalyzer(llm=llm)
        ._find_contact_urls(page, URL, firm),
        "form analyser": lambda llm: ContactFormAnalyzer(llm=llm)._gemini_analyze(
            page, URL, firm),
    }


@pytest.mark.parametrize("site", list(_keep_sites()))
def test_the_firms_own_name_stays_at_each_html_call_site(site):
    prompt = _sent(_keep_sites()[site])
    assert "Hans Müller Bau GmbH" in prompt and "Svenja Krause" not in prompt


def test_the_ceo_and_email_finders_pass_the_firm_on(monkeypatch):
    from enrichment import ceo_finder, email_finder
    from test.test_ai_enricher_llm import FakeLLM

    monkeypatch.setattr(ceo_finder, "fetch_raw_html", lambda _url: OWNER_PAGE)
    monkeypatch.setattr(email_finder, "fetch_raw_html", lambda _url: OWNER_PAGE)
    llm = FakeLLM('{"suggested_urls": []}', '{"found": false}', '{"suggested_urls": []}')
    ceo_finder.CeoFinder(llm).find(URL, firm=OWNER_FIRM)
    email_finder.EmailFinder(llm).find(URL, firm=OWNER_FIRM)
    assert [call["keep"] for call in llm.calls] == [[OWNER_FIRM]] * 3


def test_the_form_analyser_passes_the_firm_on(monkeypatch):
    from enrichment import contact_form_analyzer
    from test.test_ai_enricher_llm import FakeLLM

    monkeypatch.setattr(contact_form_analyzer, "fetch_with_redirect_info",
                        lambda url: type("R", (), {"html": "<html>Start</html>", "final_url": url}))
    llm = FakeLLM('{"form_on_current_page": false, "suggested_urls": []}')
    contact_form_analyzer.ContactFormAnalyzer(llm=llm).analyze(URL, firm=OWNER_FIRM)
    assert llm.calls[0]["keep"] == [OWNER_FIRM]


def test_the_unified_run_passes_each_firms_name(monkeypatch):
    from shared import http_fetcher
    from test.test_unified_enrichment_llm import FakeLLM, _run

    monkeypatch.setattr(http_fetcher, "fetch_with_redirect_info",
                        lambda url, timeout=15: type("R", (), {"html": OWNER_PAGE,
                                                               "final_url": url}))
    monkeypatch.setattr(http_fetcher, "fetch_raw_html", lambda *_a, **_kw: None)
    llm = FakeLLM()
    _run(llm, firms=2)
    assert sorted(call["keep"] for call in llm.calls) == [["Firma 1"], ["Firma 2"]]


def test_ceo_validation_sends_the_names_unchanged():
    from enrichment.ceo_gemini_client import CeoClient

    adapter = FakeAdapter()
    names = [{"id": 1, "ceo_name": "Jürgen Kleinschmidt", "ceo_gender": "Herr"}]
    CeoClient(_client(adapter)).validate_ceo_names_batch(names, "Prüfe die Namen.")
    assert "Jürgen Kleinschmidt" in adapter.prompts[0][1]


# --------------------------------------------------------------------------- #
# Fail-closed
# --------------------------------------------------------------------------- #

@pytest.fixture
def model_missing(monkeypatch):
    """The privacy filter's model is not installed."""
    monkeypatch.setattr(pii, "MODEL", "de_core_news_not_installed")
    monkeypatch.setattr(pii, "_process_engine", None)


@pytest.mark.parametrize("site", SITES)
def test_model_missing_stops_each_call_site_and_sends_nothing(model_missing, site):
    _policy, _doc, call = _sites()[site]
    adapter = FakeAdapter()
    with pytest.raises(LLMError) as raised:
        call(_client(adapter))
    assert raised.value.kind is ErrorKind.PRIVACY_GATE
    assert adapter.prompts == []


def test_model_missing_with_the_switch_off_sends_as_today(model_missing):
    _policy, _doc, call = _sites()["CEO page finder"]
    assert "Matthias Gräßle" in _sent(call, switch=False)


def test_model_missing_stops_the_unified_enrichment_with_its_stop_text(
        model_missing, monkeypatch):
    from shared import http_fetcher
    from test.test_unified_enrichment_llm import _run

    page = TEAM.parse()[0]
    monkeypatch.setattr(http_fetcher, "fetch_with_redirect_info",
                        lambda url, timeout=15: type("R", (), {"html": page, "final_url": url}))
    monkeypatch.setattr(http_fetcher, "fetch_raw_html", lambda *_a, **_kw: None)
    adapter = FakeAdapter()
    seen = _run(_client(adapter), firms=2)
    text = tr(K.enrichment.ai_stopped_privacy_filter)
    assert text in seen.log and seen.stats[-1]["error"] == text
    assert seen.db.checked == [] and seen.db.written == []
    assert adapter.prompts == []


def test_the_stop_text_word_for_word():
    from shared.i18n import get_i18n

    i18n = get_i18n()
    previous = i18n.current_language
    i18n.set_language("de")
    try:
        assert tr(K.enrichment.ai_stopped_privacy_filter) == (
            "Anreicherung gestoppt: Der Datenschutzfilter ist nicht verfügbar, "
            "deshalb wird nichts an die KI gesendet.")
    finally:
        i18n.set_language(previous)


# --------------------------------------------------------------------------- #
# The table of call sites
# --------------------------------------------------------------------------- #

#: Every place in the app that names a policy, by file and function.
TABLE = {
    ("workers/gemini_service.py", "_write_paragraph"): "FULL",
    ("workers/enrichment_worker.py", "_industry_answer"): "FULL",
    ("workers/enrichment_worker.py", "_find_website"): "NONE",
    ("workers/unified_enrichment_worker.py", "_call_homepage_analyzer"): "FULL_HTML",
    ("workers/unified_enrichment_worker.py", "_call_contact_form_analyze"): "FULL_HTML",
    ("workers/unified_enrichment_worker.py", "_call_impressum_analyzer"): "MINIMISE",
    ("workers/unified_enrichment_worker.py", "_ask_combined"): "MINIMISE",
    ("enrichment/ceo_finder.py", "_find_team_page"): "FULL_HTML",
    ("enrichment/ceo_finder.py", "_extract_ceo"): "MINIMISE",
    ("enrichment/email_finder.py", "_find_contact_urls"): "FULL_HTML",
    ("enrichment/contact_form_analyzer.py", "_ask"): "FULL_HTML",
    ("enrichment/ceo_gemini_client.py", "extract_ceo_from_impressum"): "MINIMISE",
    ("enrichment/ceo_gemini_client.py", "validate_ceo_names_batch"): "NONE",
    ("discovery/llm_client.py", "_generate"): "NONE",
    ("workers/batch_enrichment_worker.py", "_build_hp_prompt"): "FULL_HTML",
    ("workers/batch_enrichment_worker.py", "_build_ic_prompt"): "MINIMISE",
}


class _PolicyNames(ast.NodeVisitor):
    """Collects ``Policy.X`` with the function it is named in."""

    def __init__(self, path: str) -> None:
        self.path = path
        self.functions: list[str] = []
        self.found: dict[tuple[str, str], str] = {}

    def visit_FunctionDef(self, node: ast.FunctionDef) -> None:
        self.functions.append(node.name)
        self.generic_visit(node)
        self.functions.pop()

    def visit_Attribute(self, node: ast.Attribute) -> None:
        if isinstance(node.value, ast.Name) and node.value.id == "Policy":
            key = (self.path, self.functions[-1] if self.functions else "")
            assert key not in self.found or self.found[key] == node.attr, key
            self.found[key] = node.attr
        self.generic_visit(node)


def test_every_call_site_names_the_policy_of_the_table():
    found: dict[tuple[str, str], str] = {}
    for package in ("workers", "enrichment", "discovery", "controllers", "ui", "shared"):
        for path in sorted((ROOT / package).rglob("*.py")):
            name = path.relative_to(ROOT).as_posix()
            if name.startswith("shared/llm/"):
                continue
            visitor = _PolicyNames(name)
            visitor.visit(ast.parse(path.read_text(encoding="utf-8-sig")))
            found |= visitor.found
    assert found == TABLE

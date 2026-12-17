"""The letter text through the privacy filter.

The page text the letter is written from goes to the AI without names,
email addresses and phone numbers; the firm's own name stays and the
template is untouched. The answer gets the names back. An answer that still
holds a placeholder is asked again, three attempts in all, and only then
counts as unusable under the three-days rule. With the filter on and its
model missing the campaign pauses and no day is counted; with it off the
page text goes as it is. Texts are synthetic (``test/fixtures/pii_de``).
"""

from __future__ import annotations

import json
import threading
import time
from collections.abc import Callable, Iterator
from types import SimpleNamespace

import pytest

from shared.i18n import tr
from shared.i18n_keys import K
from shared.llm import pii
from shared.llm.errors import ErrorKind, LLMError
from test.fixtures.pii_de.docs import DOCS
from test.test_llm_client import FakeAdapter, _client
from test.test_llm_waits import _campaign

IMPRESSUM = DOCS[0]
FIRM = "Holzbau Brennecke Ostwald GmbH"
URL = "https://holzbau-brennecke-ostwald.example"
#: Values the filter is known to miss (a lone first name); the
#: recall test in test_pii_metrics.py counts them.
KNOWN_MISSES = {"Dieter"}


class LetterAdapter(FakeAdapter):
    """Answers each prompt with the next paragraph, as the letter's JSON."""

    def __init__(self, *paragraphs: str) -> None:
        super().__init__()
        self.paragraphs = list(paragraphs)

    def generate(self, entry, prompt: str, **_options: object) -> tuple[str, dict]:
        super().generate(entry, prompt)
        answer = json.dumps({"paragraph": self.paragraphs.pop(0)}, ensure_ascii=False)
        return answer, {"input": 1, "output": 1, "thinking": 0}


def _service(monkeypatch, adapter: FakeAdapter, page: str, filter_on: bool = True):
    """The letter-text service on a real LLM client and *adapter*, reading *page*."""
    from workers.gemini_service import GeminiService

    llm = _client(adapter)
    llm.privacy_filter = lambda: filter_on
    service = GeminiService({"gemini": {}}, llm=llm)
    monkeypatch.setattr(service, "_fetch_website", lambda _url: page)
    return service


def _private_values(doc) -> list[str]:
    return [span.value for span in doc.parse()[1] if span.kind in "PETI"]


@pytest.mark.parametrize("doc", DOCS, ids=lambda doc: doc.firm[:24])
def test_the_letter_prompt_holds_no_personal_data_of_the_page(monkeypatch, doc):
    page = doc.parse()[0] + " Wir bauen seit Jahren für Kunden in der Region." * 3
    adapter = LetterAdapter("Ein Absatz.")
    service = _service(monkeypatch, adapter, page)
    assert service.generate_personalization([URL], doc.firm) == "Ein Absatz."
    prompt = adapter.prompts[0][1]
    for value in set(_private_values(doc)) - KNOWN_MISSES:
        assert value not in prompt
    assert doc.firm in prompt or doc.firm not in page
    assert prompt.startswith(service.prompt_template)


def test_the_template_examples_stay_and_the_names_come_back(monkeypatch):
    page = IMPRESSUM.parse()[0]
    adapter = LetterAdapter("Ihr Geschäftsführer [PERSON_1] baut Holzrahmenhäuser.")
    service = _service(monkeypatch, adapter, page)
    paragraph = service.generate_personalization([URL], FIRM)
    assert paragraph == "Ihr Geschäftsführer Jürgen Kleinschmidt baut Holzrahmenhäuser."
    prompt = adapter.prompts[0][1]
    assert "Jürgen Kleinschmidt" not in prompt and "[PERSON_1]" in prompt
    # The template's own example firm and phrases are not page text.
    assert prompt.startswith(service.prompt_template)
    assert "MÖVE" in service.prompt_template


def test_with_the_switch_off_the_page_text_goes_as_it_is(monkeypatch):
    page = IMPRESSUM.parse()[0]
    adapter = LetterAdapter("Ein Absatz.")
    _service(monkeypatch, adapter, page, filter_on=False).generate_personalization([URL], FIRM)
    assert page in adapter.prompts[0][1]


def test_a_leftover_placeholder_is_asked_again(monkeypatch):
    adapter = LetterAdapter("[PERSON_7] baut Häuser.", "[TELEFON_9] anrufen.",
                            "Ihr Geschäftsführer [PERSON_1] baut Häuser.")
    service = _service(monkeypatch, adapter, IMPRESSUM.parse()[0])
    paragraph = service.generate_personalization([URL], FIRM)
    assert paragraph == "Ihr Geschäftsführer Jürgen Kleinschmidt baut Häuser."
    assert len(adapter.prompts) == 3


def test_three_answers_with_a_placeholder_are_unusable(monkeypatch):
    from shared.ki_text_failures import ai_failure_reason, is_content_failure

    adapter = LetterAdapter(*["[PERSON_7] baut Häuser."] * 4)
    service = _service(monkeypatch, adapter, IMPRESSUM.parse()[0])
    with pytest.raises(Exception) as raised:
        service.generate_personalization([URL], FIRM)
    assert len(adapter.prompts) == 3
    assert raised.value.db_message.startswith("AI_PLACEHOLDER_LEFT (1007)")
    assert ai_failure_reason(raised.value) == K.campaign.ki_reason_placeholders
    assert is_content_failure(raised.value)


def test_the_model_missing_sends_nothing(monkeypatch):
    monkeypatch.setattr(pii, "MODEL", "de_core_news_not_installed")
    monkeypatch.setattr(pii, "_process_engine", None)
    adapter = LetterAdapter("Ein Absatz.")
    with pytest.raises(LLMError) as raised:
        _service(monkeypatch, adapter, IMPRESSUM.parse()[0]).generate_personalization([URL], FIRM)
    assert raised.value.kind is ErrorKind.PRIVACY_GATE
    assert adapter.prompts == []


# --------------------------------------------------------------------------- #
# The campaign
# --------------------------------------------------------------------------- #

def _campaign_on(make_config, monkeypatch, adapter: FakeAdapter) -> object:
    """A one-firm campaign whose letter text runs on the real service and *adapter*."""
    seen = _campaign(make_config, monkeypatch, lambda _name: "unused", firms=1)
    seen.worker.gemini_service = _service(monkeypatch, adapter, IMPRESSUM.parse()[0])
    seen.status = []
    seen.worker.status_changed.connect(seen.status.append)
    seen.worker.run()
    return seen


def test_a_placeholder_twice_counts_no_day(make_config, monkeypatch):
    adapter = LetterAdapter("[PERSON_7] baut.", "[PERSON_8] baut.", "Ein Absatz.")
    seen = _campaign_on(make_config, monkeypatch, adapter)
    assert len(adapter.prompts) == 3
    assert (seen.days.counted, seen.failed, seen.sent) == ([], [], ["Firma 1"])


def test_a_placeholder_three_times_counts_one_day(make_config, monkeypatch):
    adapter = LetterAdapter(*["[PERSON_7] baut."] * 3)
    seen = _campaign_on(make_config, monkeypatch, adapter)
    assert len(adapter.prompts) == 3
    assert (seen.days.counted, seen.failed, seen.sent) == ([1], [], [])
    assert tr(K.campaign.ki_text_left, company="Firma 1",
              reason=tr(K.campaign.ki_reason_placeholders), n=1) in seen.status


def test_the_filter_out_pauses_the_campaign_without_a_day(make_config, monkeypatch):
    pending = [LLMError(ErrorKind.PRIVACY_GATE, "de_core_news_md: OSError")]

    def generate(_name: str) -> str:
        if pending:
            raise pending.pop(0)
        return "Ein Absatz."

    seen = _campaign(make_config, monkeypatch, generate, firms=1)
    seen.status = []
    seen.worker.status_changed.connect(seen.status.append)
    seen.worker.run()
    assert tr(K.campaign.privacy_filter_unavailable, model=pii.MODEL) in seen.status
    assert tr(K.campaign.paused_privacy_filter) in seen.status
    assert (seen.days.counted, seen.failed, seen.sent) == ([], [], ["Firma 1"])
    assert seen.generated == ["Firma 1", "Firma 1"]


# --------------------------------------------------------------------------- #
# The form a mail campaign analyses inline
# --------------------------------------------------------------------------- #

GATE_ERROR = LLMError(ErrorKind.PRIVACY_GATE, "de_core_news_md: OSError")


@pytest.fixture()
def form_daemon(make_config, monkeypatch) -> Iterator[Callable[..., SimpleNamespace]]:
    """Build mail campaigns whose form analysis raises *errors* first, then finds no form.

    The form thread (``seen.thread``, not started) runs ``_send_form_for_company``
    for a firm whose form was never analysed; the analysis ends it before any
    browser. Every campaign is stopped after the test, so no thread outlives it.
    """
    from PyQt6.QtCore import QCoreApplication

    # The form thread's signals are queued to it (referenced until the end).
    app = QCoreApplication.instance() or QCoreApplication([])
    workers: list = []
    yield lambda *errors: _form_daemon(make_config, monkeypatch, workers, *errors)
    for worker in workers:
        worker.stop()
    app.processEvents()


def _form_daemon(make_config, monkeypatch, workers: list, *errors: Exception) -> SimpleNamespace:
    """See :func:`form_daemon`."""
    from workers.email_worker import EmailWorker

    pending = list(errors)
    seen = SimpleNamespace(analysed=[], skipped=[], status=[], stored=[])

    def analyze(_url: str, firm: str = "") -> dict:
        seen.analysed.append(firm)
        if pending:
            raise pending.pop(0)
        return {"status": "none"}

    monkeypatch.setattr(EmailWorker, "_load_profile_data", lambda _self: {})
    db = SimpleNamespace(forms=SimpleNamespace(
        upsert_contact_form=lambda company_id, result: seen.stored.append(result["status"])))
    worker = EmailWorker(
        companies=[], config=make_config({}), gemini_config={}, smtp_config={},
        campaign_settings={}, campaign_dates={}, db_manager=db, pdf_dir="", test_mode=False,
        test_email="", send_forms=True, forms_analyzer=SimpleNamespace(analyze=analyze))
    worker.status_changed.connect(seen.status.append)
    worker.form_skipped.connect(lambda _company, reason: seen.skipped.append(reason))
    worker._running = True
    workers.append(worker)
    company = {"company_id": 7, "firma": FIRM, "website": URL, "form_status": "unknown"}
    seen.worker = worker
    seen.thread = threading.Thread(target=worker._send_form_for_company, args=(company,),
                                   daemon=True)
    return seen


def _until(condition: Callable[[], bool], timeout: float = 5.0) -> None:
    """Deliver the queued signals until *condition()* holds."""
    from PyQt6.QtCore import QCoreApplication

    deadline = time.monotonic() + timeout
    while not condition():
        assert time.monotonic() < deadline, "condition not met"
        QCoreApplication.processEvents()
        time.sleep(0.01)


def _ended(seen: SimpleNamespace) -> None:
    """Wait for the form thread to end, then deliver its signals."""
    from PyQt6.QtCore import QCoreApplication

    seen.thread.join(5)
    assert not seen.thread.is_alive()
    QCoreApplication.processEvents()


def test_the_filter_out_in_a_form_analysis_pauses_the_campaign(form_daemon):
    """Like the letter text: nothing about the firm is known, nothing is recorded."""
    seen = form_daemon(GATE_ERROR)
    seen.thread.start()
    _until(lambda: tr(K.campaign.paused_privacy_filter) in seen.status)
    assert seen.worker.is_paused

    assert tr(K.campaign.privacy_filter_unavailable, model=pii.MODEL) in seen.status
    assert tr(K.campaign.paused_privacy_filter) in seen.status
    assert (seen.skipped, seen.stored) == ([], [])

    seen.worker.resume()  # the same firm is analysed again
    _ended(seen)
    assert seen.analysed == [FIRM, FIRM]
    assert (seen.skipped, seen.stored) == (["none"], ["none"])


def test_stop_during_the_form_pause_records_nothing(form_daemon):
    seen = form_daemon(GATE_ERROR)
    seen.thread.start()
    _until(lambda: seen.worker.is_paused)
    seen.worker.stop()
    _ended(seen)

    assert seen.analysed == [FIRM]
    assert (seen.skipped, seen.stored) == ([], [])


def test_a_campaign_already_paused_is_not_paused_again_by_its_form(form_daemon):
    seen = form_daemon(GATE_ERROR)
    seen.worker.pause()
    seen.thread.start()
    _until(lambda: seen.analysed == [FIRM])
    time.sleep(0.1)
    _until(lambda: "Paused" in seen.status)
    assert tr(K.campaign.paused_privacy_filter) not in seen.status
    seen.worker.resume()
    _ended(seen)
    assert seen.analysed == [FIRM, FIRM] and seen.skipped == ["none"]


@pytest.mark.parametrize("running, error", [
    (False, GATE_ERROR),
    (True, RuntimeError("site did not answer")),
    (True, LLMError(ErrorKind.STALLED)),
], ids=["campaign over", "site error", "no AI entry"])
def test_otherwise_the_form_is_skipped_as_before(form_daemon, running, error):
    """After the last mail there is nothing to pause; other errors skip the firm's form."""
    seen = form_daemon(error)
    seen.worker._running = running
    seen.thread.start()
    _ended(seen)

    assert not seen.worker.is_paused
    assert seen.analysed == [FIRM]
    assert seen.skipped == ["analyze_error"]


def test_the_analysis_on_the_calling_thread(form_daemon):
    """``_analyze_inline`` itself: a ready form, no analyser, Stop during the pause."""
    seen = form_daemon()
    worker = seen.worker
    db = SimpleNamespace(forms=SimpleNamespace(upsert_contact_form=lambda *_a: None))
    ready = {"status": "ready", "form_action": "/senden", "form_method": "post",
             "form_fields": {}, "contact_page_url": f"{URL}/kontakt"}
    worker._forms_analyzer = SimpleNamespace(analyze=lambda _url, firm="": dict(ready))
    company = {"company_id": 7, "website": URL}
    assert worker._analyze_inline(company, FIRM, db)
    assert company["form_status"] == "ready" and company["form_action"] == "/senden"

    worker._forms_analyzer = None
    assert not worker._analyze_inline({"company_id": 7}, FIRM, db)
    assert seen.skipped == ["no_analyzer"]

    def gate(_url: str, firm: str = "") -> dict:
        raise GATE_ERROR

    worker._forms_analyzer = SimpleNamespace(analyze=gate)
    threading.Timer(0.2, worker.stop).start()
    assert not worker._analyze_inline({"company_id": 7, "website": URL}, FIRM, db)
    assert seen.skipped == ["no_analyzer"]  # Stop records nothing


def test_the_texts():
    from shared.i18n import get_i18n

    i18n = get_i18n()
    previous = i18n.current_language
    i18n.set_language("de")
    try:
        assert tr(K.campaign.paused_privacy_filter) == (
            "Kampagne pausiert: Der Datenschutzfilter ist nicht verfügbar, deshalb wird nichts "
            "an die KI gesendet. Die Firma bleibt in der Liste. Nach der Reparatur im Tab "
            "„Aktiv“ auf „Fortsetzen“ klicken.")
        assert tr(K.campaign.privacy_filter_unavailable, model="de_core_news_md") == (
            "Datenschutzfilter nicht verfügbar: Das Sprachmodell „de_core_news_md“ fehlt oder "
            "lässt sich nicht laden. Es werden keine Daten an die KI gesendet.")
        assert tr(K.campaign.ki_reason_placeholders) == "KI-Text enthielt Platzhalter"
        assert tr(K.settings.privacy_filter_label) == (
            "Datenschutzfilter: Namen, E-Mail-Adressen und Telefonnummern vor jeder "
            "KI-Anfrage aus Webseitentexten entfernen")
    finally:
        i18n.set_language(previous)


def test_a_placeholder_variant_comes_back_or_is_asked_again(monkeypatch):
    adapter = LetterAdapter("Fragen an [EMAIL_7].", "Ihr Geschäftsführer [Person_1] baut.")
    service = _service(monkeypatch, adapter, IMPRESSUM.parse()[0])
    assert service.generate_personalization([URL], FIRM) == (
        "Ihr Geschäftsführer Jürgen Kleinschmidt baut.")
    assert len(adapter.prompts) == 2


@pytest.mark.parametrize("tail", [" Mail: max.mustermann@holzbau-beispiel.example und mehr.",
                                  " Geschäftsführer: Jürgen Kleinschmidt und mehr."])
def test_a_page_cut_at_its_limit_leaks_no_part_of_an_address_or_name(monkeypatch, tail):
    from workers.gemini_service import PAGE_CHARS

    filler = ("Wir bauen Häuser aus Holz für Kunden in der Region. " * 200)[:PAGE_CHARS - 16]
    page = filler + tail
    assert len(page) > PAGE_CHARS
    adapter = LetterAdapter("Ein Absatz.")
    _service(monkeypatch, adapter, page).generate_personalization([URL], FIRM)
    prompt = adapter.prompts[0][1]
    for part in ("max", "muster", "Jürgen", "Klein"):
        assert part not in prompt


def _page_part(prompt: str) -> str:
    """The page text of URL 1 in a letter prompt."""
    return prompt.split(f"=== URL 1: {URL} ===\n", 1)[1].split("\n\n", 1)[0]


@pytest.mark.parametrize(("item", "private"), [
    ("thomas.berger (at) holzbau-beispiel (punkt) example", ("thomas", "berger", "holzbau")),
    ("thomas.berger @ holzbau-beispiel . example", ("thomas", "berger", "holzbau")),
    ("DE89 3704 0044 0532 0130 00", ("89", "3704", "0044", "0532", "0130")),
], ids=["spaced-email", "spaced-at", "iban"])
def test_nothing_of_an_address_or_iban_across_the_cut_reaches_the_ai(monkeypatch, item, private):
    """The cut may land anywhere in it: the filter runs on a longer slice first."""
    from workers import gemini_service

    monkeypatch.setattr(gemini_service, "PAGE_CHARS", 300)
    for start in range(300 - len(item) - 1, 302):
        page = ("Holz " * 100)[:start - 1] + " " + item + " und mehr Text danach."
        adapter = LetterAdapter("Ein Absatz.")
        _service(monkeypatch, adapter, page).generate_personalization([URL], FIRM)
        text = _page_part(adapter.prompts[0][1])
        for part in private:
            assert part not in text, (start, text[-80:])


def test_a_page_of_one_long_token_is_cut_hard(monkeypatch):
    from workers import gemini_service

    monkeypatch.setattr(gemini_service, "PAGE_CHARS", 300)
    adapter = LetterAdapter("Ein Absatz.")
    _service(monkeypatch, adapter, "=" * 1000).generate_personalization([URL], FIRM)
    assert _page_part(adapter.prompts[0][1]) == "=" * 300


def test_a_translated_placeholder_is_asked_again(monkeypatch):
    adapter = LetterAdapter("Call [PHONE_1] today.", "Ihr Geschäftsführer [PERSON_1] baut.")
    service = _service(monkeypatch, adapter, IMPRESSUM.parse()[0])
    assert service.generate_personalization([URL], FIRM) == (
        "Ihr Geschäftsführer Jürgen Kleinschmidt baut.")
    assert len(adapter.prompts) == 2


def _address_page(rows: int) -> str:
    """An address list: every row a long address, far longer than its placeholder."""
    return " ".join(f"Abteilung {n:02d} Kontakt: annaliese.musterfrau-beispiel{n:02d}"
                    f"@holzbau-beispiel.example" for n in range(rows))


def test_an_address_list_never_reaches_past_the_cut(monkeypatch):
    """Placeholders are shorter than addresses: the cut follows the original offsets."""
    from workers.gemini_service import PAGE_CHARS

    page = _address_page(80)
    assert len(page) > PAGE_CHARS + 200
    adapter = LetterAdapter("Ein Absatz.")
    _service(monkeypatch, adapter, page).generate_personalization([URL], FIRM)
    text = _page_part(adapter.prompts[0][1])
    for part in ("@", "annaliese", "musterfrau", "holzbau-beispiel"):
        assert part not in text, text[-120:]
    for n in range(80):
        label = f"Abteilung {n:02d} "
        if page.index(label) + len(label) > PAGE_CHARS:
            assert label not in text, text[-120:]


def test_nothing_from_past_the_cut_reaches_the_ai(monkeypatch):
    """Dense addresses then numbered words, slid across the cut."""
    from workers import gemini_service

    monkeypatch.setattr(gemini_service, "PAGE_CHARS", 300)
    for start in range(0, 302, 7):
        head = ("Holz " * 100)[:start] + " " + _address_page(4) + " "
        page = head + " ".join(f"Wort{n:03d}" for n in range(120))
        adapter = LetterAdapter("Ein Absatz.")
        _service(monkeypatch, adapter, page).generate_personalization([URL], FIRM)
        text = _page_part(adapter.prompts[0][1])
        for part in ("@", "annaliese", "musterfrau", "holzbau-beispiel"):
            assert part not in text, (start, text[-120:])
        for n in range(120):
            word = f"Wort{n:03d}"
            if page.index(word) + len(word) > 300:
                assert word not in text, (start, word, text[-120:])


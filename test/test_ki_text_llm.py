"""The letter text (KI-Text) on the LLM client.

When no AI entry can answer, the campaign pauses with a text that says until
when, the firm keeps no failed row and is generated again after Resume. A
failure of this one firm's request counts a failed day and leaves the firm
sendable (``test_ki_text_three_days.py`` has the rule itself). The status line
shows failovers and waits in German. Keys and firms are synthetic; nothing is
sent.
"""

from __future__ import annotations

from datetime import datetime
from types import SimpleNamespace

import pytest

from shared.app_config import AppConfig, LlmEntry
from shared.ki_text_failures import AIFailuresInARow
from shared.i18n import tr
from shared.i18n_keys import K
from shared.llm.errors import AllEntriesOut, ErrorKind, LLMError
from shared.llm.failover import make_entry
from shared.llm.pii import Policy
from shared.llm.retry import LLMEvent
from test.test_llm_waits import _campaign

ENTRY_1 = make_entry(1, "gemini", "AIzaSynthetic0001", "gemini-test-model", "Konto 1")
ENTRY_2 = make_entry(2, "gemini", "AIzaSynthetic0002", "gemini-test-model", "Konto 2")
LONG_TEXT = "Wir fertigen Fenster und Türen aus Holz in dritter Generation. " * 5


# --------------------------------------------------------------------------- #
# GeminiService
# --------------------------------------------------------------------------- #

class FakeLLM:
    """Answers each generate_prompt with the next item; an exception is raised."""

    def __init__(self, *answers: object) -> None:
        self.answers = list(answers)
        self.calls: list[dict] = []
        self.entries = SimpleNamespace(entries=[ENTRY_1])

    def generate_prompt(self, prompt: str, values: dict | None = None,
                        **kwargs: object) -> SimpleNamespace:
        self.calls.append({"prompt": prompt, "values": values, **kwargs})
        answer = self.answers.pop(0)
        if isinstance(answer, Exception):
            raise answer
        return SimpleNamespace(text=answer, entry=ENTRY_1, model=ENTRY_1.model,
                               placeholders={})


def _service(monkeypatch, llm: FakeLLM, site: object = LONG_TEXT):
    from workers.gemini_service import GeminiService

    service = GeminiService({"gemini": {}}, llm=llm)

    def fetch(_url: str) -> str:
        if isinstance(site, Exception):
            raise site
        return site

    monkeypatch.setattr(service, "_fetch_website", fetch)
    return service


def test_the_paragraph_comes_from_the_llm_client(monkeypatch):
    llm = FakeLLM('```json\n{"paragraph": " Ein Absatz. "}\n```')
    service = _service(monkeypatch, llm)
    stop = SimpleNamespace(pressed=False)
    text = service.generate_personalization(["https://firma.example"], "Firma",
                                            is_stopped=lambda: stop.pressed)
    assert text == "Ein Absatz."
    call = llm.calls[0]
    assert (call["task"], call["pii"], call["keep"]) == ("ki_text", Policy.FULL, ["Firma"])
    assert "https://firma.example" in call["prompt"]
    assert call["values"] == {"page_1": LONG_TEXT}
    assert "{page_1}" in call["prompt"] and LONG_TEXT not in call["prompt"]
    call["gate"].check()
    stop.pressed = True
    with pytest.raises(LLMError):
        call["gate"].check()


def test_an_llm_error_reaches_the_worker_unchanged(monkeypatch):
    error = LLMError(ErrorKind.BAD_REQUEST, "invalid", code=400)
    service = _service(monkeypatch, FakeLLM(error))
    with pytest.raises(LLMError) as raised:
        service.generate_personalization(["https://firma.example"], "Firma")
    assert raised.value is error
    assert raised.value.db_message == "BAD_REQUEST (400): invalid"


def test_without_an_entry_there_is_no_service():
    from workers.gemini_service import GeminiService

    llm = FakeLLM()
    llm.entries.entries = []
    with pytest.raises(ValueError):
        GeminiService({"gemini": {}}, llm=llm)
    with pytest.raises(ValueError):
        GeminiService({"gemini": {}, "llm": {"entries": []}})


def test_blocked_websites_in_a_row_never_pause_the_campaign(monkeypatch):
    """The circuit breaker turned three of them into a campaign pause."""
    from shared.ki_text_failures import WebsiteFetchError

    service = _service(monkeypatch, FakeLLM(), site=WebsiteFetchError(
        "HTTP 403 https://firma.example", http_code=1001))
    for _ in range(5):
        with pytest.raises(WebsiteFetchError) as raised:
            service.generate_personalization(["https://firma.example"], "Firma")
        assert raised.value.db_message.startswith("WEBSITE_FETCH_FAILED (1001)")
        assert not hasattr(raised.value, "severity")


def test_an_answer_without_a_paragraph_is_an_answer_failure(monkeypatch):
    service = _service(monkeypatch, FakeLLM('{"other": 1}', "kein JSON"))
    for status in ("AI_EMPTY_RESPONSE", "AI_JSON_PARSE_ERROR"):
        with pytest.raises(Exception) as raised:
            service.generate_personalization(["https://firma.example"], "Firma")
        assert raised.value.db_message.startswith(status)


# --------------------------------------------------------------------------- #
# The campaign
# --------------------------------------------------------------------------- #

def _run(make_config, monkeypatch, *errors: Exception | None, firms: int = 2) -> SimpleNamespace:
    """Run a campaign; each item of *errors* is raised in turn, None answers."""
    pending = list(errors)

    def generate(_name: str) -> str:
        error = pending.pop(0) if pending else None
        if error is not None:
            raise error
        return "Ein Absatz."

    seen = _campaign(make_config, monkeypatch, generate, firms)
    seen.status: list[str] = []
    seen.worker.status_changed.connect(seen.status.append)
    seen.worker.run()
    seen.left = [f"Firma {company_id}" for company_id in seen.days.counted]
    return seen


def test_all_entries_out_pauses_until_the_named_time(make_config, monkeypatch):
    reset = datetime(2026, 12, 8, 9, 0).timestamp()
    seen = _run(make_config, monkeypatch,
                AllEntriesOut(LLMError(ErrorKind.QUOTA_DAY, code=429), reset))
    assert tr(K.campaign.paused_ai_entries_out, time="09:00") in seen.status
    assert (seen.failed, seen.sent) == ([], ["Firma 1", "Firma 2"])
    assert seen.generated == ["Firma 1", "Firma 1", "Firma 2"]


def test_all_entries_out_without_a_time(make_config, monkeypatch):
    seen = _run(make_config, monkeypatch,
                AllEntriesOut(LLMError(ErrorKind.AUTH, code=403), None))
    assert tr(K.campaign.paused_ai_entries_out_no_time) in seen.status
    assert seen.failed == []


@pytest.mark.parametrize(("cause", "key"), [
    (ErrorKind.RATE_UNKNOWN, K.campaign.paused_ai_limits_10_min),
    (ErrorKind.SERVER, K.campaign.paused_ai_outage_10_min),
])
def test_ten_minutes_without_an_answer_pause_the_campaign(make_config, monkeypatch, cause, key):
    stalled = LLMError(ErrorKind.STALLED)
    stalled.cause = cause
    seen = _run(make_config, monkeypatch, stalled)
    assert tr(key) in seen.status
    assert (seen.failed, seen.sent) == ([], ["Firma 1", "Firma 2"])


def test_stop_in_an_ai_wait_ends_the_run_without_a_row(make_config, monkeypatch):
    seen = _run(make_config, monkeypatch, LLMError(ErrorKind.STOPPED))
    assert tr(K.campaign.ai_stopped_in_wait) in seen.status
    assert (seen.failed, seen.sent, seen.generated) == ([], [], ["Firma 1"])
    assert seen.event.waits == 0
    assert seen.days.counted == []


def test_stop_during_the_ai_pause_ends_the_run(make_config, monkeypatch):
    def generate(_name: str) -> str:
        raise AllEntriesOut(LLMError(ErrorKind.QUOTA_DAY), None)

    seen = _campaign(make_config, monkeypatch, generate)
    seen.event.wait = lambda *_args: seen.worker.stop()
    seen.worker.run()
    assert (seen.failed, seen.sent, seen.generated) == ([], [], ["Firma 1"])
    assert seen.days.counted == []


def test_a_failure_of_this_firms_request_leaves_it_for_another_day_and_goes_on(
    make_config, monkeypatch
):
    """Regression: it used to be filed 'AI failed: BAD_REQUEST (400): invalid'."""
    seen = _run(make_config, monkeypatch, LLMError(ErrorKind.BAD_REQUEST, "invalid", code=400))
    assert (seen.failed, seen.left) == ([], ["Firma 1"])
    assert seen.sent == ["Firma 2"]
    assert seen.event.waits == 0


# --------------------------------------------------------------------------- #
# The status line
# --------------------------------------------------------------------------- #

@pytest.fixture
def worker(make_config, monkeypatch):
    seen = _campaign(make_config, monkeypatch, lambda _name: "x")
    worker = seen.worker
    worker.waits: list[tuple[str, int]] = []
    worker.db = SimpleNamespace(stats=SimpleNamespace(
        increment_stat_today=lambda name, seconds: worker.waits.append((name, seconds))))
    worker.status: list[str] = []
    worker.rate_waits: list[int] = []
    worker.status_changed.connect(worker.status.append)
    worker.rate_limit_started.connect(worker.rate_waits.append)
    return worker


@pytest.mark.parametrize(("event", "key", "values"), [
    (LLMEvent("failover", ENTRY_1, ENTRY_2, reason="limit"), K.campaign.ai_failover_limit,
     {"nr": 1, "label": "Konto 1", "next": 2, "next_label": "Konto 2"}),
    (LLMEvent("failover", ENTRY_1, ENTRY_2, reason="outage"), K.campaign.ai_failover_outage,
     {"nr": 1, "label": "Konto 1", "next": 2, "next_label": "Konto 2"}),
    (LLMEvent("back", ENTRY_1), K.campaign.ai_back_to_first, {"label": "Konto 1"}),
    (LLMEvent("wait", seconds=20.0, reason="server"), K.campaign.ai_wait_server,
     {"seconds": 20}),
])
def test_failovers_and_waits_in_the_status_line(worker, event, key, values):
    worker._on_llm_event(event)
    assert worker.status == [tr(key, **values)]
    assert worker.rate_waits == []


def test_a_minute_limit_wait_starts_the_rate_limit_countdown(worker):
    worker._on_llm_event(LLMEvent("wait", seconds=7.4, reason="rate"))
    assert worker.status == [tr(K.campaign.ai_wait_rate, seconds=7)]
    assert worker.rate_waits == [7]
    assert worker.waits == [("gemini_wait_seconds", 7)]


def test_the_german_texts():
    from shared.i18n import get_i18n

    i18n = get_i18n()
    previous = i18n.current_language
    i18n.set_language("de")
    try:
        assert tr(K.campaign.ai_failover_limit, nr=1, label="A", next=2, next_label="B") == (
            "KI-Eintrag 1 (A) hat ein Limit erreicht – weiter mit Eintrag 2 (B).")
        assert tr(K.dashboard.gemini_idle) == "KI-Pause"
        assert tr(K.campaign.paused_ai_failures_in_a_row, count=AIFailuresInARow.LIMIT,
                  reason=tr(K.campaign.ki_reason_refused)) == (
            "Kampagne pausiert: Bei 3 Firmen in Folge konnte kein KI-Text erstellt werden "
            "(zuletzt: KI hat abgelehnt). Die aktuelle Firma bleibt in der Liste und wird "
            "nach „Fortsetzen“ erneut versucht. Bitte die KI-Einträge unter "
            "„Einstellungen ▸ KI“ prüfen, dann im Tab „Aktiv“ auf „Fortsetzen“ klicken.")
    finally:
        i18n.set_language(previous)


# --------------------------------------------------------------------------- #
# The orchestrator
# --------------------------------------------------------------------------- #

def test_the_orchestrator_uses_the_process_wide_list_with_the_profile_keys():
    from controllers.campaign_orchestrator import CampaignOrchestrator
    from shared.llm.client import make_llm

    settings = AppConfig.model_validate({"llm": {"entries": [
        {"api_key": "AIzaGlobal000", "model": "gemini-test-model", "label": "Default"}]}})
    orchestrator = CampaignOrchestrator(
        db=None, config=SimpleNamespace(settings=settings),
        profile_manager=SimpleNamespace(
            profile_gemini_keys=lambda: [("Firma A", "AIzaFirmA0000")]),
        campaign_registry=None, template_loader=None)
    llm = orchestrator._llm()
    assert llm is make_llm(settings)
    assert [(e.number, e.label) for e in llm.entries.entries] == [(1, "Default"), (2, "Firma A")]
    assert orchestrator._make_analyzer()._llm is llm


# --------------------------------------------------------------------------- #
# The forms analyser of a campaign
# --------------------------------------------------------------------------- #

class FakeFileLLM:
    """``generate(prompt_path, values, task=...)`` answers or raises the next item."""

    def __init__(self, *answers: object) -> None:
        self.answers = list(answers)
        self.calls: list[tuple] = []

    def generate(self, path: str, values: dict, **kwargs: object) -> SimpleNamespace:
        self.calls.append((path, values, kwargs))
        answer = self.answers.pop(0)
        if isinstance(answer, Exception):
            raise answer
        return SimpleNamespace(text=answer, placeholders={})


def test_the_forms_analyser_asks_through_the_llm_client():
    from enrichment.contact_form_analyzer import ContactFormAnalyzer

    llm = FakeFileLLM('{"form_on_current_page": false, '
                      '"suggested_urls": ["https://firma.example/kontakt"]}')
    analyzer = ContactFormAnalyzer(llm=llm)
    result = analyzer._find_contact_urls("<html>Start</html>", "https://firma.example")
    assert result["suggested_urls"] == ["https://firma.example/kontakt"]
    [(path, values, kwargs)] = llm.calls
    assert path == "prompts/contact_suggest_pages.txt"
    assert values == {"html": "<html>Start</html>"}
    assert kwargs == {"task": "enrichment", "pii": Policy.FULL_HTML, "keep": [""],
                      "fixed": {"base_url": "https://firma.example"}, "limit": 100_000,
                      "gate": analyzer.gate, "on_event": None}


@pytest.mark.parametrize("error", [
    AllEntriesOut(LLMError(ErrorKind.QUOTA_DAY), None),
    LLMError(ErrorKind.STALLED),
    LLMError(ErrorKind.STOPPED),
])
def test_no_answer_now_is_not_recorded_as_no_form(error):
    from enrichment.contact_form_analyzer import ContactFormAnalyzer

    analyzer = ContactFormAnalyzer(llm=FakeFileLLM(error, error))
    with pytest.raises(LLMError):
        analyzer._find_contact_urls("<html/>", "https://firma.example")
    with pytest.raises(LLMError):
        analyzer._gemini_analyze("<form/>", "https://firma.example/kontakt")


def test_a_failed_request_still_counts_as_nothing_found():
    from enrichment.contact_form_analyzer import ContactFormAnalyzer

    analyzer = ContactFormAnalyzer(llm=FakeFileLLM(LLMError(ErrorKind.BAD_REQUEST)))
    assert analyzer._find_contact_urls("<html/>", "https://firma.example") == {
        "form_on_current_page": False, "suggested_urls": []}


def _form_run(analyze) -> SimpleNamespace:
    """The Contact Forms tab's worker with two firms not yet analysed."""
    from workers.contact_form_sender import ContactFormSender

    seen = SimpleNamespace(rows=[], status=[], analysed=[])

    def record(company: int, status: str, *_: object, **__: object) -> None:
        seen.rows.append((company, status))

    def analyze_and_note(url: str, firm: str = "") -> dict:
        seen.analysed.append(url)
        return analyze(url)

    db = SimpleNamespace(forms=SimpleNamespace(
        mark_form_result_atomic=record, upsert_contact_form=lambda *_: None))
    seen.worker = ContactFormSender(
        companies=[{"company_id": n, "name": f"Firma {n}", "website": f"https://firma{n}.example",
                    "form_status": "unknown"} for n in (1, 2)],
        campaign_dates={}, db_manager=db, analyzer=SimpleNamespace(analyze=analyze_and_note),
        profile_sender={}, form_subject="", request_timeout=1, delay_between_forms=0)
    seen.worker.status_update.connect(seen.status.append)
    return seen


def test_the_form_run_hands_its_stop_to_the_analyser():
    seen = _form_run(lambda _url: {})
    gate = seen.worker.analyzer.gate
    seen.worker._running = True
    gate.check()
    seen.worker.stop()
    with pytest.raises(LLMError) as raised:
        gate.check()
    assert raised.value.kind is ErrorKind.STOPPED


def test_a_mail_campaign_hands_its_stop_to_the_forms_analyser(make_config, monkeypatch):
    from workers.email_worker import EmailWorker

    # The profile would come from <app data>/profiles: real firms' data in a checkout.
    monkeypatch.setattr(EmailWorker, "_load_profile_data", lambda _self: {})
    analyzer = SimpleNamespace(analyze=lambda _url, firm="": {})
    worker = EmailWorker(
        companies=[], config=make_config({}), gemini_config={}, smtp_config={},
        campaign_settings={}, campaign_dates={}, db_manager=SimpleNamespace(), pdf_dir="",
        test_mode=False, test_email="", send_forms=True, forms_analyzer=analyzer)
    analyzer.gate.check()
    worker.stop()
    with pytest.raises(LLMError):
        analyzer.gate.check()


@pytest.mark.parametrize("error", [
    AllEntriesOut(LLMError(ErrorKind.QUOTA_DAY), None),
    LLMError(ErrorKind.STALLED),
])
def test_no_ai_answer_stops_the_form_run_and_marks_no_firm(error):
    def analyze(_url: str, firm: str = "") -> dict:
        raise error

    seen = _form_run(analyze)
    seen.worker.run()
    assert seen.rows == []
    assert seen.analysed == ["https://firma1.example"]
    assert seen.status[-1] == tr(K.campaign.forms_stopped_no_ai)
    assert "Form submission complete" not in seen.status


def test_a_completed_form_run_says_so():
    seen = _form_run(lambda _url: {"status": "none"})
    seen.worker.run()
    assert seen.status[-1] == "Form submission complete"


def test_stop_in_an_ai_wait_ends_the_form_run_without_a_mark():
    def analyze(_url: str, firm: str = "") -> dict:
        raise LLMError(ErrorKind.STOPPED)

    seen = _form_run(analyze)
    seen.worker.run()
    assert (seen.rows, seen.analysed) == ([], ["https://firma1.example"])
    assert tr(K.campaign.forms_stopped_no_ai) not in seen.status


# --------------------------------------------------------------------------- #
# AI failures in a row: the pause stays; the firms before it count a day
# --------------------------------------------------------------------------- #

def _timeout() -> LLMError:
    return LLMError(ErrorKind.TIMEOUT, "ReadTimeout")


def test_the_third_ai_failure_in_a_row_pauses_and_keeps_that_firm(make_config, monkeypatch):
    seen = _run(make_config, monkeypatch, _timeout(), _timeout(), _timeout(), firms=4)
    assert seen.failed == []
    assert seen.left == ["Firma 1", "Firma 2"]
    reason = tr(K.campaign.ki_reason_timeout)
    assert tr(K.campaign.paused_ai_failures_in_a_row, count=3, reason=reason) in seen.status
    assert seen.event.waits == 1
    assert seen.generated == ["Firma 1", "Firma 2", "Firma 3", "Firma 3", "Firma 4"]
    assert seen.sent == ["Firma 3", "Firma 4"]


@pytest.mark.parametrize(("error", "key"), [
    (LLMError(ErrorKind.TRUNCATED), K.campaign.ki_reason_unusable),
    (LLMError(ErrorKind.EMPTY), K.campaign.ki_reason_unusable),
    (LLMError(ErrorKind.REFUSED), K.campaign.ki_reason_refused),
    (LLMError(ErrorKind.BAD_REQUEST, code=400), K.campaign.ki_reason_service),
    (Exception("AI_EMPTY_RESPONSE: Gemini returned ERROR for Firma"),
     K.campaign.ki_reason_unusable),
    (RuntimeError("something of the SDK"), K.campaign.ki_reason_service),
])
def test_every_kind_of_ai_failure_counts(make_config, monkeypatch, error, key):
    seen = _run(make_config, monkeypatch, error, error, error, firms=3)
    assert (seen.failed, len(seen.left)) == ([], 2)
    assert tr(K.campaign.paused_ai_failures_in_a_row, count=3, reason=tr(key)) in seen.status


@pytest.mark.parametrize("error", [
    "website",
    Exception("AI_JSON_PARSE_ERROR: Firma: Expecting value"),
])
def test_website_failures_do_not_count(make_config, monkeypatch, error):
    from shared.ki_text_failures import WebsiteFetchError

    if error == "website":
        error = WebsiteFetchError("HTTP 403 https://firma.example", http_code=1001)
    seen = _run(make_config, monkeypatch, error, error, error, error, firms=4)
    assert (seen.failed, len(seen.left)) == ([], 4)
    assert seen.event.waits == 0


def test_a_website_failure_between_does_not_end_the_row(make_config, monkeypatch):
    from shared.ki_text_failures import WebsiteFetchError

    blocked = WebsiteFetchError("HTTP 403 https://firma.example", http_code=1001)
    seen = _run(make_config, monkeypatch, _timeout(), blocked, _timeout(), _timeout(), firms=4)
    assert (seen.failed, len(seen.left)) == ([], 3)
    assert seen.event.waits == 1


def test_a_paragraph_ends_the_row(make_config, monkeypatch):
    seen = _run(make_config, monkeypatch, _timeout(), _timeout(), None, _timeout(), _timeout(),
                firms=5)
    assert (seen.failed, len(seen.left)) == ([], 4)
    assert seen.event.waits == 0
    assert seen.sent == ["Firma 3"]


# --------------------------------------------------------------------------- #
# The held firm after Resume
# --------------------------------------------------------------------------- #

def _refused() -> LLMError:
    return LLMError(ErrorKind.REFUSED, "blocked")


@pytest.mark.parametrize("error", [
    _refused(),
    LLMError(ErrorKind.TRUNCATED),
    LLMError(ErrorKind.EMPTY),
    LLMError(ErrorKind.BAD_REQUEST, code=400),
    Exception("AI_EMPTY_RESPONSE: Gemini returned ERROR for Firma"),
])
def test_a_held_firm_the_ai_refuses_again_counts_a_day_and_the_next_firm_goes_on(
    make_config, monkeypatch, error
):
    """Before, the firm paused the campaign again on every Resume. The pause
    itself counted no day: only the refusal after Resume did."""
    seen = _run(make_config, monkeypatch, error, error, error, error, firms=4)
    assert seen.event.waits == 1
    assert (seen.failed, seen.left) == ([], ["Firma 1", "Firma 2", "Firma 3"])
    assert seen.generated == ["Firma 1", "Firma 2", "Firma 3", "Firma 3", "Firma 4"]
    assert seen.sent == ["Firma 4"]


def test_after_a_filed_held_firm_the_next_ai_failure_pauses_again(make_config, monkeypatch):
    seen = _run(make_config, monkeypatch, *[_refused()] * 5, firms=5)
    assert seen.event.waits == 2
    assert (seen.failed, seen.left) == ([], ["Firma 1", "Firma 2", "Firma 3"])
    assert seen.generated == ["Firma 1", "Firma 2", "Firma 3", "Firma 3",
                              "Firma 4", "Firma 4", "Firma 5"]
    assert seen.sent == ["Firma 4", "Firma 5"]


def test_a_held_firm_that_times_out_again_pauses_again_and_stays(make_config, monkeypatch):
    seen = _run(make_config, monkeypatch, *[_timeout() for _ in range(4)], firms=4)
    assert seen.event.waits == 2
    assert (seen.failed, seen.left) == ([], ["Firma 1", "Firma 2"])
    text = tr(K.campaign.paused_ai_failures_in_a_row, count=3,
              reason=tr(K.campaign.ki_reason_timeout))
    assert seen.status.count(text) == 2
    assert seen.generated == ["Firma 1", "Firma 2", "Firma 3", "Firma 3", "Firma 3", "Firma 4"]
    assert seen.sent == ["Firma 3", "Firma 4"]


def test_a_paragraph_after_resume_starts_a_new_row(make_config, monkeypatch):
    seen = _run(make_config, monkeypatch, _timeout(), _timeout(), _timeout(), None,
                _timeout(), _timeout(), firms=6)
    assert seen.event.waits == 1
    assert (seen.failed, seen.left) == ([], ["Firma 1", "Firma 2", "Firma 4", "Firma 5"])
    assert seen.sent == ["Firma 3", "Firma 6"]


def test_a_written_text_clears_the_held_firm():
    row = AIFailuresInARow()
    for _ in range(AIFailuresInARow.LIMIT):
        row.note(written=False, ai_failed=True, content=True)
    assert row.held
    assert row.note(written=True, ai_failed=False) is False
    assert (row.held, row.in_a_row) == (False, 0)


def test_after_the_held_firm_is_written_a_refusal_counts_from_one_again(
    make_config, monkeypatch
):
    """A held flag left over from the written firm would file the next refusal as
    the held one (row at LIMIT - 1) and pause one firm early."""
    seen = _run(make_config, monkeypatch, _refused(), _refused(), _refused(), None,
                _refused(), _refused(), firms=6)
    assert seen.event.waits == 1
    assert (seen.failed, seen.left) == ([], ["Firma 1", "Firma 2", "Firma 4", "Firma 5"])
    assert seen.sent == ["Firma 3", "Firma 6"]


# --------------------------------------------------------------------------- #
# Resume after a rejected key: the saved settings and the entry again
# --------------------------------------------------------------------------- #

OLD_KEY, NEW_KEY = "AIzaSyntheticOld0", "AIzaSyntheticNew0"


class KeyAdapter:
    """Rejects the old key with 403 and answers the new one; counts the calls."""

    def __init__(self) -> None:
        self.keys: list[str] = []

    def generate(self, entry, _prompt: str) -> tuple[str, dict]:
        from google.genai import errors as genai_errors

        self.keys.append(entry.api_key)
        if entry.api_key == OLD_KEY:
            raise genai_errors.ClientError(403, {"error": {
                "code": 403, "status": "PERMISSION_DENIED", "message": "synthetic"}})
        return '{"paragraph": "Ein Absatz."}', {"input": 1, "output": 1, "thinking": 0}


def _rejected_key_campaign(make_config, monkeypatch, on_resume) -> SimpleNamespace:
    """A campaign of one firm on the process client whose only key is rejected.

    *on_resume* runs at each click on Resume, before the worker goes on.
    """
    from shared.llm.client import make_llm

    adapter = KeyAdapter()
    seen = None

    def generate(_name: str) -> str:
        return seen.worker._llm.generate_prompt("Prompt", task="ki_text", pii=Policy.NONE).text

    seen = _campaign(make_config, monkeypatch, generate, firms=1)
    settings = seen.worker.config.settings
    settings.llm.entries = [LlmEntry(api_key=OLD_KEY, model="gemini-test-model")]
    seen.worker._llm = make_llm(settings, [])
    seen.worker._llm._adapters = {"gemini": adapter}
    seen.adapter = adapter
    clicks = seen.event.wait

    def wait(*args: object) -> bool:
        on_resume(seen)
        if seen.event.waits >= 3:  # paused again and again: end the test run
            seen.worker.stop()
        return clicks(*args)

    seen.event.wait = wait
    return seen


def test_a_new_key_saved_during_the_pause_is_used_after_resume(make_config, monkeypatch):
    def save_a_new_key(seen: SimpleNamespace) -> None:
        seen.worker.config.settings.llm.entries = [
            LlmEntry(api_key=NEW_KEY, model="gemini-test-model")]

    seen = _rejected_key_campaign(make_config, monkeypatch, save_a_new_key)
    seen.worker.run()
    assert seen.adapter.keys == [OLD_KEY, NEW_KEY]
    assert (seen.failed, seen.sent) == ([], ["Firma 1"])


def test_resume_with_the_same_key_tries_it_once_more(make_config, monkeypatch):
    def stop_at_the_second_pause(seen: SimpleNamespace) -> None:
        if seen.event.waits == 1:
            seen.worker.stop()

    seen = _rejected_key_campaign(make_config, monkeypatch, stop_at_the_second_pause)
    seen.worker.run()
    assert seen.adapter.keys == [OLD_KEY, OLD_KEY]
    assert (seen.failed, seen.sent) == ([], [])


# --------------------------------------------------------------------------- #
# A refusal names the provider
# --------------------------------------------------------------------------- #

def test_a_refused_letter_text_is_filed_with_the_provider_on_its_third_day(
    make_config, monkeypatch
):
    from datetime import date

    from workers.llm_status import provider_name

    def refuse(_name: str) -> str:
        raise LLMError(ErrorKind.REFUSED, "stop reason refusal", provider="claude")

    seen = _campaign(make_config, monkeypatch, refuse, 1)
    for day in (9, 10, 11):
        seen.clock.day = date(2026, 12, day)
        seen.worker.run()
    assert seen.failed == [("Firma 1", tr(
        K.campaign.ki_text_failed_three_days,
        reason=tr(K.campaign.ai_refused_db, provider=provider_name("claude"))))]


def test_the_refusal_failover_names_the_firm_in_the_status_line(make_config, monkeypatch):
    from shared.llm.failover import make_entry
    from shared.llm.retry import LLMEvent
    from workers.llm_status import provider_name

    seen = _campaign(make_config, monkeypatch, lambda _name: "Ein Absatz.", 1)
    status: list[str] = []
    seen.worker.status_changed.connect(status.append)
    seen.worker._ki_company = "Firma 1"
    one = make_entry(1, "openai", "sk-synthetic-0001", "gpt-6-luna", "Luna")
    two = make_entry(2, "gemini", "AIzaSynthetic0002", "gemini-test-model", "Konto 2")
    seen.worker._on_llm_event(LLMEvent("failover", one, two, reason="refused"))
    assert status == [tr(K.campaign.ai_refused_next_provider,
                         provider=provider_name("openai"), company="Firma 1")]

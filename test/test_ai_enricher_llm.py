"""The AI Enricher on the LLM client.

Every AI mode of ``EnrichmentWorker`` (CEO validation, extraction and the two
fixes, CEO finder, contact forms, e-mail finder, website finder, industry)
asks through the process-wide LLM client with the run's Stop. When no AI
entry can answer, the run ends with a German text instead of counting every
remaining firm as an error; a failure of one firm's request still counts for
that firm only. Firms, keys and answers are synthetic; nothing is sent.
"""

from __future__ import annotations

import ast
import json
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace

import pytest

from shared.i18n import tr
from shared.i18n_keys import K
from shared.llm.errors import AllEntriesOut, ErrorKind, LLMError
from shared.llm.failover import FailoverList, make_entry
from shared.llm.gate import Gate
from shared.llm.pii import Policy
from shared.llm.retry import LLMEvent
from workers.enrichment_worker import EnrichmentConfig, EnrichmentMode, EnrichmentWorker
from workers.worker_base import WorkerBase

ROOT = Path(__file__).parent.parent
ENTRY_1 = make_entry(1, "gemini", "AIzaSynthetic0001", "gemini-test-model", "Konto 1")
ENTRY_2 = make_entry(2, "gemini", "AIzaSynthetic0002", "gemini-test-model", "Konto 2")


@pytest.fixture(autouse=True)
def _the_fake_db_is_the_runs_own(monkeypatch: pytest.MonkeyPatch) -> None:
    """The worker's own connection is the fake it was given (``test_enrichment_own_db.py``
    checks that the run never uses the shared one)."""
    monkeypatch.setattr(WorkerBase, "open_own_db", staticmethod(lambda db: db))


class FakeLLM:
    """Answers each call with the next item; an exception is raised."""

    def __init__(self, *answers: object) -> None:
        self.answers = list(answers)
        self.calls: list[dict] = []
        self.reprobed = 0
        self.entries = SimpleNamespace(entries=[ENTRY_1], reprobe=self._reprobe)

    def _reprobe(self) -> int:
        self.reprobed += 1
        return 0

    def _answer(self, call: dict) -> SimpleNamespace:
        self.calls.append(call)
        answer = self.answers.pop(0) if self.answers else "{}"
        if isinstance(answer, BaseException):
            raise answer
        return SimpleNamespace(text=answer, entry=ENTRY_1, model=ENTRY_1.model,
                               placeholders={})

    def generate(self, prompt_path: str, values: dict, **kwargs: object) -> SimpleNamespace:
        return self._answer({"path": str(prompt_path), "values": values, **kwargs})

    def generate_prompt(self, prompt: str, values: dict | None = None,
                        **kwargs: object) -> SimpleNamespace:
        return self._answer({"prompt": prompt, "values": values, **kwargs})


def _validation(*ids: int) -> str:
    return json.dumps({"results": [
        {"id": n, "ceo_name": f"Anna Muster{n}", "ceo_gender": "Frau", "valid": True,
         "confidence": 0.9, "reason": ""} for n in ids]})


class FakeDB:
    """The repository calls of the AI modes, recorded."""

    def __init__(self, firms: int = 3) -> None:
        rows = [{"id": n, "name": f"Firma {n}", "website": f"https://firma{n}.example",
                 "ceo_name": f"anna muster\n{n}", "ceo_gender": None, "city": "Ulm",
                 "country": "DE", "impressum_url": f"https://firma{n}.example/impressum"}
                for n in range(1, firms + 1)]
        self.ceo_updates: list[tuple] = []
        self.websites: list[tuple] = []
        self.industries: list[tuple] = []
        self.enrichment = SimpleNamespace(
            get_companies_for_ceo_validation=lambda **_kw: rows,
            get_companies_for_ceo_extraction=lambda **_kw: rows,
            get_companies_for_ceo_finding=lambda **_kw: rows,
            get_companies_for_email_finding=lambda **_kw: rows,
            get_companies_for_industry_enrichment=lambda **_kw: rows,
            update_company_ceo=lambda *args: self.ceo_updates.append(args),
            update_ceo_by_website=lambda *args: self.ceo_updates.append(args) or 1,
            update_industry_by_website=lambda *args: self.industries.append(args) or 1,
            update_email_by_website=lambda *_args: 1,
        )
        self.companies = SimpleNamespace(
            get_companies_without_website=lambda **_kw: rows,
            update_company_website=lambda *args: self.websites.append(args),
        )

    def disconnect(self) -> None:
        """The run closes its own connection at the end."""


def _worker(mode: EnrichmentMode, llm: object, firms: int = 3,
            batch_size: int = 20, web_search: bool = False) -> SimpleNamespace:
    db = FakeDB(firms)
    worker = EnrichmentWorker(EnrichmentConfig(mode=mode, llm=llm, batch_size=batch_size,
                                               web_search=web_search), db)
    seen = SimpleNamespace(worker=worker, db=db, log=[], stats=[])
    worker.log_line.connect(seen.log.append)
    worker.finished_stats.connect(seen.stats.append)
    worker._sleep = lambda _seconds: None
    return seen


# --------------------------------------------------------------------------- #
# The CEO modes
# --------------------------------------------------------------------------- #

def test_ceo_validation_asks_the_llm_client_with_the_schema_and_the_runs_stop():
    from enrichment.ceo_gemini_client import CEOValidationBatch

    llm = FakeLLM(_validation(1, 2, 3))
    seen = _worker(EnrichmentMode.CEO_VALIDATE, llm)
    seen.worker.run()
    assert [update[0] for update in seen.db.ceo_updates] == [1, 2, 3]
    assert seen.stats == [{"valid": 3, "invalid": 0, "low_confidence": 0, "errors": 0,
                           "dropped": 0,
                           "total": 3}]
    call = llm.calls[0]
    assert (call["task"], call["schema"]) == ("enrichment", CEOValidationBatch)
    assert '"id": 1' in call["prompt"]
    call["gate"].check()
    seen.worker.stop()
    with pytest.raises(LLMError):
        call["gate"].check()


class StopInTheWait(FakeLLM):
    """Stop is pressed while the client waits; the wait runs on the gate it was given.

    The run's gate ends the wait at once. A call without it would wait the
    whole (short, real) 0.5 s and answer, so its firms would be written.
    """

    def __init__(self, worker_box: list, *answers: object) -> None:
        super().__init__(*answers)
        self.worker_box = worker_box

    def generate_prompt(self, prompt: str, values: dict | None = None,
                        **kwargs: object) -> SimpleNamespace:
        self.worker_box[0].stop()
        (kwargs.get("gate") or Gate()).wait(0.5)
        return super().generate_prompt(prompt, values, **kwargs)


@pytest.mark.parametrize("mode", [EnrichmentMode.CEO_VALIDATE, EnrichmentMode.CEO_FIX_DIRTY,
                                  EnrichmentMode.CEO_FIX_QUALITY])
def test_stop_in_an_ai_wait_ends_a_ceo_batch_mode_at_once(mode):
    box: list = []
    llm = StopInTheWait(box, _validation(1), _validation(2))
    seen = _worker(mode, llm, firms=2, batch_size=1)
    box.append(seen.worker)
    seen.worker.run()
    assert seen.db.ceo_updates == []
    assert len(llm.calls) == 0
    assert tr(K.campaign.ai_stopped_in_wait) in seen.log
    assert "error" not in seen.stats[-1]


def test_stop_in_an_ai_wait_ends_the_ceo_extraction_at_once(monkeypatch):
    from enrichment import impressum_fetcher

    monkeypatch.setattr(impressum_fetcher.WebsiteFetcher, "fetch_impressum",
                        lambda _self, url: f"Impressum {url}")
    box: list = []
    llm = StopInTheWait(box, "{}")
    seen = _worker(EnrichmentMode.CEO_EXTRACT, llm, firms=2)
    box.append(seen.worker)
    seen.worker.run()
    assert seen.db.ceo_updates == [] and llm.calls == []
    assert tr(K.campaign.ai_stopped_in_wait) in seen.log


def test_a_firms_own_failure_counts_for_its_batch_only():
    llm = FakeLLM(LLMError(ErrorKind.BAD_REQUEST, code=400), _validation(2))
    seen = _worker(EnrichmentMode.CEO_VALIDATE, llm, firms=2, batch_size=1)
    seen.worker.run()
    assert seen.stats[-1]["errors"] == 1
    assert seen.stats[-1]["valid"] == 1


def test_ceo_extraction_asks_the_llm_client(monkeypatch):
    from enrichment import impressum_fetcher

    monkeypatch.setattr(impressum_fetcher.WebsiteFetcher, "fetch_impressum",
                        lambda _self, url: f"Geschäftsführerin Anna Muster, {url}")
    answer = json.dumps({"id": 1, "ceo_name": "Anna Muster", "ceo_gender": "Frau",
                         "found": True, "confidence": 0.9, "reason": ""})
    llm = FakeLLM(answer)
    seen = _worker(EnrichmentMode.CEO_EXTRACT, llm, firms=1)
    seen.worker.run()
    assert seen.db.ceo_updates == [(1, "Anna Muster", "Frau")]
    # The imprint is a value, filtered MINIMISE: the name is what it is for.
    assert "Anna Muster" in llm.calls[0]["values"]["impressum_page"]
    assert "{impressum_page}" in llm.calls[0]["prompt"]
    assert llm.calls[0]["pii"] is Policy.MINIMISE


def _all_out() -> AllEntriesOut:
    return AllEntriesOut(LLMError(ErrorKind.QUOTA_DAY, code=429),
                         datetime(2026, 12, 9, 9, 0).timestamp())


def _stalled(cause: ErrorKind) -> LLMError:
    error = LLMError(ErrorKind.STALLED)
    error.cause = cause
    return error


@pytest.mark.parametrize(("error", "text"), [
    (_all_out(), tr(K.enrichment.ai_stopped_entries_out, time="09:00")),
    (AllEntriesOut(LLMError(ErrorKind.AUTH, code=403), None),
     tr(K.enrichment.ai_stopped_no_entry_answers)),
    (_stalled(ErrorKind.RATE_UNKNOWN), tr(K.enrichment.ai_stopped_limits_10_min)),
    (_stalled(ErrorKind.SERVER), tr(K.enrichment.ai_stopped_outage_10_min)),
])
def test_no_ai_answer_ends_the_run_with_a_text(error, text):
    llm = FakeLLM(error, _validation(2), _validation(3))
    seen = _worker(EnrichmentMode.CEO_VALIDATE, llm, batch_size=1)
    seen.worker.run()
    assert len(llm.calls) == 1
    assert text in seen.log
    assert seen.stats[-1]["error"] == text
    assert seen.stats[-1]["errors"] == 0


def test_a_minute_limit_on_every_call_stops_after_ten_minutes_not_never(monkeypatch):
    """Regression: the CEO modes used to retry a 429 forever and ignore Stop."""
    from google.genai import errors as genai_errors

    from shared.llm import client as llm_client
    from shared.llm.client import LLMClient
    from test.test_llm_retry import Clock

    clock = Clock()
    llm = LLMClient(FailoverList([ENTRY_1, ENTRY_2], clock=clock.time,
                                 jitter=lambda _s: 0.0), timeout=30, clock=clock.time)
    calls: list[int] = []

    class Limited:
        def generate(self, entry, _prompt: str, **_output: object) -> tuple[str, dict]:
            calls.append(entry.number)
            raise genai_errors.ClientError(429, {"error": {"code": 429}})

    llm._adapters = {"gemini": Limited()}
    # Every wait on fake time, even one without the run's gate: no test can hang.
    monkeypatch.setattr(llm_client, "Gate",
                        lambda *a, **_kw: Gate(*a, clock=clock.time, sleep=clock.sleep))
    seen = _worker(EnrichmentMode.CEO_VALIDATE, llm, batch_size=1)
    seen.worker._gate = Gate(lambda: not seen.worker._running, clock=clock.time,
                             sleep=clock.sleep)
    seen.worker.run()
    assert tr(K.enrichment.ai_stopped_limits_10_min) in seen.log
    assert clock.now < 700
    assert len(seen.stats) == 1


def test_the_ceo_modes_hand_waits_and_failovers_to_the_log():
    seen = _worker(EnrichmentMode.CEO_VALIDATE, FakeLLM())
    seen.worker._on_llm_event(LLMEvent("failover", ENTRY_1, ENTRY_2, reason="limit"))
    seen.worker._on_llm_event(LLMEvent("wait", seconds=7.4, reason="rate"))
    assert seen.log == [
        tr(K.campaign.ai_failover_limit, nr=1, label="Konto 1", next=2, next_label="Konto 2"),
        tr(K.campaign.ai_wait_rate, seconds=7)]


@pytest.mark.parametrize("mode", [EnrichmentMode.CEO_VALIDATE, EnrichmentMode.WEBSITE_FINDER])
def test_every_run_tries_rejected_entries_again_at_its_start(mode):
    """A key fixed after "Schlüssel abgelehnt" works on the next start."""
    llm = FakeLLM(_validation(1, 2, 3))
    _worker(mode, llm).worker.run()
    assert llm.reprobed == 1


def test_without_an_ai_entry_the_run_does_not_start():
    llm = FakeLLM()
    llm.entries.entries = []
    seen = _worker(EnrichmentMode.CEO_VALIDATE, llm)
    seen.worker.run()
    assert seen.stats == [{"error": tr(K.common.ai_no_entries)}]
    assert llm.calls == []


def test_no_execute_with_retry_and_no_key_pool_is_left_in_the_ai_enricher():
    for name in ("workers/enrichment_worker.py", "enrichment/ceo_finder.py",
                 "enrichment/ceo_gemini_client.py", "enrichment/contact_form_analyzer.py",
                 "enrichment/email_finder.py"):
        source = (ROOT / name).read_text(encoding="utf-8-sig")
        tree = ast.parse(source)
        attributes = {node.attr for node in ast.walk(tree) if isinstance(node, ast.Attribute)}
        assert "execute_with_retry" not in attributes, name
        assert "key_pool" not in source, name
        assert "genai.Client" not in source, name


# --------------------------------------------------------------------------- #
# Website finder and industry
# --------------------------------------------------------------------------- #

def test_the_website_finder_asks_the_llm_client_from_memory_by_default():
    """Google search is opt-in per run; off, one memory call per firm."""
    llm = FakeLLM("https://firma1.example", "unavailable",
                  LLMError(ErrorKind.TIMEOUT, "ReadTimeout"))
    seen = _worker(EnrichmentMode.WEBSITE_FINDER, llm)
    seen.worker.run()
    assert seen.db.websites == [(1, "https://firma1.example")]
    assert seen.stats[-1] == {"found": 1, "unavailable": 1, "errors": 1, "total": 3}
    assert len(llm.calls) == 3
    call = llm.calls[0]
    assert call["path"] == "prompts/website_finder.txt"
    assert call["values"] == {"name": "Firma 1", "city": "Ulm", "country": "DE"}
    assert call["task"] == "enrichment" and isinstance(call["gate"], Gate)
    # No Gemini-only option: the call runs on the common entry list.
    assert all("web_search" not in call for call in llm.calls)


def test_the_website_finder_from_memory_refuses_directories_and_sentences():
    llm = FakeLLM("https://www.northdata.de/Firma1,Ulm",
                  "Die offizielle Website ist https://www.firma2.example/.",
                  "https://firma3.example")
    seen = _worker(EnrichmentMode.WEBSITE_FINDER, llm)
    seen.worker.run()
    assert seen.db.websites == [(3, "https://firma3.example")]
    assert seen.stats[-1] == {"found": 1, "unavailable": 2, "errors": 0, "total": 3}
    assert len(llm.calls) == 3


def test_the_website_finder_with_the_checkbox_asks_with_the_google_search():
    llm = FakeLLM("https://firma1.example")
    seen = _worker(EnrichmentMode.WEBSITE_FINDER, llm, firms=1, web_search=True)
    seen.worker.run()
    assert seen.db.websites == [(1, "https://firma1.example")]
    assert llm.calls[0]["web_search"] is True


def _sent_configs(monkeypatch, web_search: bool) -> list:
    """Run the website finder on the real LLM client; the configs sent to Gemini."""
    from google.genai import types

    from shared.llm import client as llm_client
    from shared.llm import gemini

    sent: list[dict] = []

    def generate_content(**kwargs: object) -> types.GenerateContentResponse:
        sent.append(kwargs)
        return types.GenerateContentResponse(candidates=[types.Candidate(
            content=types.Content(parts=[types.Part(text="https://firma1.example")]),
            finish_reason="STOP")])

    monkeypatch.setattr(gemini.genai, "Client", lambda **_kw: SimpleNamespace(
        models=SimpleNamespace(generate_content=generate_content)))
    llm = llm_client.LLMClient(FailoverList([ENTRY_1]), timeout=30)
    seen = _worker(EnrichmentMode.WEBSITE_FINDER, llm, firms=1, web_search=web_search)
    seen.worker.run()
    assert seen.db.websites == [(1, "https://firma1.example")]
    return [call["config"] for call in sent]


def test_the_website_finder_sends_no_search_tool_by_default(monkeypatch):
    configs = _sent_configs(monkeypatch, web_search=False)
    assert len(configs) == 1 and not getattr(configs[0], "tools", None)


def test_the_website_finder_sends_the_google_search_tool_when_chosen(monkeypatch):
    configs = _sent_configs(monkeypatch, web_search=True)
    assert [tool.google_search is not None for tool in configs[0].tools] == [True]
    assert configs[0].response_schema is None


@pytest.mark.parametrize(("answer", "url"), [
    ("https://www.firma1.example/", "https://www.firma1.example/"),
    ("https://firma1.example\n", "https://firma1.example"),
    ("  https://firma1.example.  ", "https://firma1.example"),
    # Only an answer that is a URL, as before: a URL in a sentence is no answer.
    ("Die offizielle Website ist https://www.firma1.example/.", None),
    ("unavailable – siehe https://www.northdata.de/Firma1", None),
    ("https://vertexaisearch.cloud.google.com/grounding-api-redirect/AbC", None),
    # Directories and portals of discovery's denylist are not a firm's website.
    ("https://www.northdata.de/Firma1,Ulm", None),
    ("https://www.gelbeseiten.de/gsbiz/123", None),
    ("unavailable", None),
    ("Keine Website gefunden.", None),
])
def test_the_website_is_read_from_a_grounded_answer(answer: str, url: str | None):
    from workers.enrichment_worker import website_from_answer

    assert website_from_answer(answer) == url


def test_no_ai_answer_ends_the_website_finder():
    llm = FakeLLM(_all_out(), "https://firma2.example")
    seen = _worker(EnrichmentMode.WEBSITE_FINDER, llm)
    seen.worker.run()
    assert seen.db.websites == [] and len(llm.calls) == 1
    assert seen.stats[-1]["error"] == tr(K.enrichment.ai_stopped_entries_out, time="09:00")


def test_the_search_quota_ends_the_website_finder_with_its_text():
    """The Google search quota stops this run only, with its own text."""
    from shared.i18n import get_i18n

    llm = FakeLLM(LLMError(ErrorKind.SEARCH_QUOTA, code=429), "https://firma2.example")
    seen = _worker(EnrichmentMode.WEBSITE_FINDER, llm, web_search=True)
    i18n = get_i18n()
    previous = i18n.current_language
    i18n.set_language("de")
    try:
        seen.worker.run()
    finally:
        i18n.set_language(previous)
    assert seen.db.websites == [] and len(llm.calls) == 1
    assert seen.stats[-1]["error"].startswith(
        "Website-Finder gestoppt: Das Tageslimit der Google-Suche ist erreicht. Ab ")


def test_without_the_google_search_no_search_quota_text_ends_the_run():
    """The search quota text belongs to grounding: off, such an error is one firm's error."""
    llm = FakeLLM(LLMError(ErrorKind.SEARCH_QUOTA, code=429), "https://firma2.example")
    seen = _worker(EnrichmentMode.WEBSITE_FINDER, llm, firms=2)
    seen.worker.run()
    assert seen.db.websites == [(2, "https://firma2.example")]
    assert seen.stats[-1] == {"found": 1, "unavailable": 0, "errors": 1, "total": 2}
    quota_text = tr(K.enrichment.website_finder_search_quota_day, time="")[:30]
    assert not any(quota_text in line for line in seen.log)


def test_the_industry_classification_asks_with_the_category_schema(monkeypatch):
    from shared import http_fetcher
    from shared.industry_taxonomy import industry_response_schema

    monkeypatch.setattr(http_fetcher, "fetch_raw_html",
                        lambda url, timeout=15: f"<html><body>Schreinerei {url}</body></html>")
    llm = FakeLLM('{"category": "Handwerk", "subcategory": "Schreinerei"}',
                  LLMError(ErrorKind.EMPTY), '{"category": "Handwerk", "subcategory": "x"}')
    seen = _worker(EnrichmentMode.INDUSTRY_CLASSIFY, llm)
    seen.worker.run()
    call = llm.calls[0]
    assert call["path"] == "prompts/industry_classification.txt"
    assert call["schema"] == industry_response_schema()
    assert "Schreinerei https://firma1.example" in call["values"]["website_text"]
    # The taxonomy guide is part of the prompt, not page text: never filtered.
    assert call["fixed"]["industry_categories"]
    assert set(call["values"]) == {"website_text"}
    assert call["pii"] is Policy.FULL
    assert seen.stats[-1]["classified"] == 2
    assert seen.stats[-1]["errors"] == 1


@pytest.mark.parametrize("odd", ["null", "[1, 2]", '"Handwerk"'])
def test_an_answer_that_is_not_an_object_is_one_firms_error(monkeypatch, odd):
    from shared import http_fetcher

    monkeypatch.setattr(http_fetcher, "fetch_raw_html",
                        lambda url, timeout=15: f"<html><body>Schreinerei {url}</body></html>")
    llm = FakeLLM(odd, '{"category": "Handwerk", "subcategory": "x"}')
    seen = _worker(EnrichmentMode.INDUSTRY_CLASSIFY, llm, firms=2)
    seen.worker.run()
    assert len(seen.stats) == 1 and "error" not in seen.stats[-1]
    assert (seen.stats[-1]["errors"], seen.stats[-1]["classified"]) == (1, 1)


def test_the_industry_helpers_stay_short():
    import inspect

    from workers.enrichment_worker import EnrichmentWorker as Worker

    for name in ("_run_industry_classify", "_classify_industry", "_industry_answer"):
        assert len(inspect.getsource(getattr(Worker, name)).splitlines()) <= 50, name


# --------------------------------------------------------------------------- #
# CEO finder, e-mail finder, contact forms
# --------------------------------------------------------------------------- #

def test_the_ceo_finder_asks_the_llm_client(monkeypatch):
    from enrichment import ceo_finder

    monkeypatch.setattr(ceo_finder, "fetch_raw_html",
                        lambda url: f"<html><body>Team {url}</body></html>")
    llm = FakeLLM('{"suggested_urls": ["https://firma.example/team"]}',
                  '{"found": true, "ceo_name": "Anna Muster", "ceo_gender": "Frau",'
                  ' "confidence": 0.9}')
    finder = ceo_finder.CeoFinder(llm)
    result = finder.find("firma.example")
    assert (result["ceo_name"], result["source_url"]) == ("Anna Muster",
                                                          "https://firma.example/team")
    assert [call["path"] for call in llm.calls] == ["prompts/ceo_page_finder.txt",
                                                    "prompts/ceo_from_page.txt"]
    assert llm.calls[0]["fixed"] == {"base_url": "https://firma.example"}
    assert llm.calls[0]["values"]["html"].startswith("<html>")
    assert (llm.calls[0]["pii"], llm.calls[1]["pii"]) == (Policy.FULL_HTML, Policy.MINIMISE)
    assert llm.calls[1]["fixed"] == {"page_url": "https://firma.example/team"}


@pytest.mark.parametrize("error", [_all_out(), LLMError(ErrorKind.STOPPED)])
def test_the_ceo_finder_lets_no_ai_answer_through(monkeypatch, error):
    from enrichment import ceo_finder

    monkeypatch.setattr(ceo_finder, "fetch_raw_html", lambda _url: "<html>x</html>")
    with pytest.raises(LLMError):
        ceo_finder.CeoFinder(FakeLLM(error)).find("firma.example")


@pytest.mark.parametrize("error", [_all_out(), LLMError(ErrorKind.STOPPED)])
def test_the_ceo_finder_lets_no_ai_answer_of_the_extraction_through(monkeypatch, error):
    """The second AI call (CEO from the team page) must not record "not found"."""
    from enrichment import ceo_finder

    monkeypatch.setattr(ceo_finder, "fetch_raw_html", lambda _url: "<html>Team</html>")
    llm = FakeLLM('{"suggested_urls": ["https://firma.example/team"]}', error)
    with pytest.raises(LLMError):
        ceo_finder.CeoFinder(llm).find("firma.example")
    assert [call["path"] for call in llm.calls] == ["prompts/ceo_page_finder.txt",
                                                    "prompts/ceo_from_page.txt"]


def test_the_ceo_finder_mode_ends_on_no_ai_answer(monkeypatch):
    from enrichment import ceo_finder

    monkeypatch.setattr(ceo_finder, "fetch_raw_html", lambda _url: "<html>x</html>")
    seen = _worker(EnrichmentMode.CEO_FIND, FakeLLM(_all_out()))
    seen.worker.run()
    assert seen.stats[-1]["error"] == tr(K.enrichment.ai_stopped_entries_out, time="09:00")
    assert seen.stats[-1]["errors"] == 0


def test_the_email_finder_asks_the_llm_client_for_the_contact_page(monkeypatch):
    """Addresses with "example" in them are filtered as noise, so .invalid here."""
    from enrichment import email_finder

    pages = {"https://firma-muster.invalid": "<html>nichts</html>",
             "https://firma-muster.invalid/kontakt": "<p>info@firma-muster.invalid</p>"}
    monkeypatch.setattr(email_finder, "fetch_raw_html", lambda url: pages.get(url))
    llm = FakeLLM('{"suggested_urls": ["https://firma-muster.invalid/kontakt"]}')
    result = email_finder.EmailFinder(llm).find("firma-muster.invalid")
    assert result["email"] == "info@firma-muster.invalid"
    assert llm.calls[0]["path"] == "prompts/contact_suggest_pages.txt"


def test_the_email_finder_without_an_ai_entry_reads_the_homepage_only(monkeypatch):
    from enrichment import email_finder

    monkeypatch.setattr(email_finder, "fetch_raw_html", lambda _url: "<html>nichts</html>")
    llm = FakeLLM()
    llm.entries.entries = []
    assert email_finder.EmailFinder(llm).find("firma.example")["email"] is None
    assert email_finder.EmailFinder(None).find("firma.example")["email"] is None
    assert llm.calls == []


def test_the_email_finder_lets_no_ai_answer_through(monkeypatch):
    from enrichment import email_finder

    monkeypatch.setattr(email_finder, "fetch_raw_html", lambda _url: "<html>nichts</html>")
    with pytest.raises(LLMError):
        email_finder.EmailFinder(FakeLLM(_all_out())).find("firma.example")


def test_the_contact_form_mode_hands_its_stop_to_the_analyser(monkeypatch):
    from enrichment import contact_form_analyzer

    seen_gates: list[Gate] = []

    def analyze(self, website: str, firm: str = "") -> dict:
        seen_gates.append(self.gate)
        raise _all_out()

    monkeypatch.setattr(contact_form_analyzer.ContactFormAnalyzer, "analyze", analyze)
    db = SimpleNamespace(forms=SimpleNamespace(
        get_companies_for_forms_preparer=lambda *_a, **_kw: [
            {"name": "Firma 1", "website": "https://firma1.example"},
            {"name": "Firma 2", "website": "https://firma2.example"}],
        upsert_contact_form_for_website=lambda **_kw: pytest.fail("no firm is marked")),
        disconnect=lambda: None)
    worker = EnrichmentWorker(EnrichmentConfig(mode=EnrichmentMode.CONTACT_FORMS,
                                               llm=FakeLLM()), db)
    stats: list[dict] = []
    worker.finished_stats.connect(stats.append)
    worker.run()
    assert len(seen_gates) == 1
    worker.stop()
    with pytest.raises(LLMError):
        seen_gates[0].check()
    assert stats[-1]["error"] == tr(K.enrichment.ai_stopped_entries_out, time="09:00")


def test_the_contact_form_analyser_has_no_path_of_its_own_to_gemini():
    import inspect

    from enrichment.contact_form_analyzer import ContactFormAnalyzer

    assert list(inspect.signature(ContactFormAnalyzer).parameters) == ["llm"]

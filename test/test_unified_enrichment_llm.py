"""The unified enrichment, the e-mail import and the discovery auto-enrichment on the LLM client.

The unified pipeline asks every prompt through the process-wide LLM client
(JSON answers, the homepage with the industry schema) under the run's Stop.
When no AI entry can answer the run ends with a German text and the firms
not reached are neither written nor stamped as checked. Firms, sites and
answers are synthetic; nothing leaves the machine.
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
from shared.llm.pii import Policy
from shared.llm.failover import make_entry
from shared.llm.gate import Gate
from workers.unified_enrichment_worker import UnifiedEnrichmentConfig, UnifiedEnrichmentWorker

ROOT = Path(__file__).parent.parent
ENTRY = make_entry(1, "gemini", "AIzaSynthetic0001", "gemini-test-model", "Konto 1")
HOMEPAGE = json.dumps({"impressum_url": None, "contact_form_url": None,
                       "industry_category": "Handwerk", "industry_subcategory": "Schreinerei"})


class FakeLLM:
    """Answers each generate_prompt with the next item; an exception is raised."""

    def __init__(self, *answers: object) -> None:
        self.answers = list(answers)
        self.calls: list[dict] = []
        self.reprobed = 0
        self.entries = SimpleNamespace(entries=[ENTRY], reprobe=self._reprobe)

    def _reprobe(self) -> int:
        self.reprobed += 1
        return 0

    def generate_prompt(self, prompt: str, values: dict | None = None,
                        **kwargs: object) -> SimpleNamespace:
        self.calls.append({"prompt": prompt, "values": values, **kwargs})
        answer = self.answers.pop(0) if self.answers else HOMEPAGE
        if isinstance(answer, BaseException):
            raise answer
        return SimpleNamespace(text=answer, entry=ENTRY, model=ENTRY.model, placeholders={})


class FakeDB:
    """The enrichment repository calls of the unified pipeline, recorded."""

    def __init__(self, firms: int) -> None:
        rows = [{"id": n, "name": f"Firma {n}", "website": f"https://firma{n}.invalid",
                 "plz": ""} for n in range(1, firms + 1)]
        self.checked: list[str] = []
        self.written: list[tuple] = []
        self.enrichment = SimpleNamespace(
            get_companies_for_unified_enrichment=lambda **_kw: rows,
            mark_unified_checked=self.checked.append,
            update_company_unified_enrichment=lambda website, data, **_kw:
                self.written.append((website, data)) or 1,
            save_company_final_url=lambda *_args: 1,
        )
        self.forms = SimpleNamespace(upsert_contact_form_for_website=lambda *_a: 1)


@pytest.fixture
def sites(monkeypatch):
    """Every homepage answers with a little text and no links."""
    from shared import http_fetcher

    def fetch(url: str, timeout: int = 15) -> SimpleNamespace:
        return SimpleNamespace(html=f"<html><body>Schreinerei {url}</body></html>",
                               final_url=url)

    monkeypatch.setattr(http_fetcher, "fetch_with_redirect_info", fetch)
    monkeypatch.setattr(http_fetcher, "fetch_raw_html", lambda *_a, **_kw: None)


def _run(llm: object, firms: int = 3, workers: int = 1) -> SimpleNamespace:
    db = FakeDB(firms)
    worker = UnifiedEnrichmentWorker(
        UnifiedEnrichmentConfig(llm=llm, parallel_workers=workers, forms_delay=0), db)
    seen = SimpleNamespace(worker=worker, db=db, log=[], stats=[])
    worker.log_line.connect(seen.log.append)
    worker.finished_stats.connect(seen.stats.append)
    worker.run()
    return seen


def _all_out() -> AllEntriesOut:
    return AllEntriesOut(LLMError(ErrorKind.QUOTA_DAY, code=429),
                         datetime(2026, 12, 9, 9, 0).timestamp())


def test_the_homepage_is_asked_through_the_llm_client_with_the_industry_schema(sites):
    from shared.industry_taxonomy import homepage_response_schema

    llm = FakeLLM()
    seen = _run(llm, firms=1)
    call = llm.calls[0]
    assert call["task"] == "enrichment" and call["as_json"] is True
    assert call["schema"] == homepage_response_schema()
    assert "https://firma1.invalid" in call["prompt"]
    assert seen.db.written[0][1]["industry_ai_category"] == "Handwerk"
    assert seen.db.checked == ["https://firma1.invalid"]
    assert isinstance(call["gate"], Gate)
    call["gate"].check()
    seen.worker.stop()
    with pytest.raises(LLMError):
        call["gate"].check()


def test_a_firms_own_failure_keeps_the_run_going(sites):
    llm = FakeLLM(LLMError(ErrorKind.BAD_REQUEST, code=400), HOMEPAGE)
    seen = _run(llm, firms=2)
    assert len(llm.calls) == 2
    assert seen.db.checked == ["https://firma1.invalid", "https://firma2.invalid"]
    assert "error" not in seen.stats[-1]


@pytest.mark.parametrize("workers", [1, 4])
def test_no_ai_answer_ends_the_run_and_leaves_the_firms_unchecked(sites, workers):
    llm = FakeLLM(_all_out(), _all_out(), _all_out())
    seen = _run(llm, firms=3, workers=workers)
    text = tr(K.enrichment.ai_stopped_entries_out, time="09:00")
    assert seen.stats[-1]["error"] == text
    assert text in seen.log
    assert seen.db.checked == [] and seen.db.written == []
    if workers == 1:
        assert len(llm.calls) == 1


def test_stop_in_an_ai_wait_ends_the_run_without_an_error(sites):
    seen = _run(FakeLLM(LLMError(ErrorKind.STOPPED)), firms=2)
    assert tr(K.campaign.ai_stopped_in_wait) in seen.log
    assert "error" not in seen.stats[-1]
    assert seen.db.checked == []


def test_ten_minutes_of_limits_end_the_run(sites):
    stalled = LLMError(ErrorKind.STALLED)
    stalled.cause = ErrorKind.RATE_MINUTE
    seen = _run(FakeLLM(stalled), firms=2)
    assert seen.stats[-1]["error"] == tr(K.enrichment.ai_stopped_limits_10_min)


def test_the_run_tries_rejected_entries_again_at_its_start(sites):
    llm = FakeLLM()
    _run(llm, firms=1)
    assert llm.reprobed == 1


def test_without_an_ai_entry_the_run_does_not_start():
    llm = FakeLLM()
    llm.entries.entries = []
    seen = _run(llm)
    assert seen.stats == [{"error": tr(K.common.ai_no_entries)}]
    assert llm.calls == []


def test_no_key_pool_or_handler_retry_is_left_in_the_unified_enrichment():
    for name in ("workers/unified_enrichment_worker.py", "workers/email_lead_import_worker.py",
                 "ui/tabs/email_import_tab.py"):
        source = (ROOT / name).read_text(encoding="utf-8-sig")
        calls = {getattr(node.func, "attr", "") for node in ast.walk(ast.parse(source))
                 if isinstance(node, ast.Call)}
        assert "execute_with_retry" not in calls, name
        assert "GeminiKeyPool" not in source and "genai" not in source, name


# --------------------------------------------------------------------------- #
# The e-mail import and the discovery auto-enrichment
# --------------------------------------------------------------------------- #

def _app_config() -> SimpleNamespace:
    from shared.app_config import AppConfig

    settings = AppConfig.model_validate({"llm": {"entries": [
        {"api_key": "AIzaSyntheticImport1", "model": "gemini-test-model",
         "label": "Default"}]}})
    return SimpleNamespace(settings=settings)


def test_the_email_import_runs_on_the_process_wide_client():
    from shared.llm.client import make_llm
    from workers.email_lead_import_worker import build_config

    app_config = _app_config()
    config = build_config(["info@firma.invalid"], "messe", app_config)
    assert config.llm is make_llm(app_config.settings)
    assert [entry.label for entry in config.llm.entries.entries] == ["Default"]


def test_the_discovery_auto_enrichment_runs_on_the_process_wide_client(monkeypatch):
    from controllers import discovery_controller
    from shared.llm.client import make_llm

    built: list[UnifiedEnrichmentConfig] = []

    class Worker(SimpleNamespace):
        def __init__(self, config: UnifiedEnrichmentConfig, _db: object) -> None:
            built.append(config)
            signal = SimpleNamespace(connect=lambda *_a: None)
            super().__init__(log_line=signal, progress=signal, finished_stats=signal,
                             start=lambda: None)

    monkeypatch.setattr(discovery_controller, "UnifiedEnrichmentWorker", Worker)
    monkeypatch.setattr(discovery_controller, "wait_and_release", lambda *_a, **_kw: None)
    app_config = _app_config()
    controller = discovery_controller.DiscoveryController(None, app_config)
    controller._start_enrichment([7, 8])
    assert built[0].llm is make_llm(app_config.settings)
    assert built[0].filter_ids == [7, 8]


def _combined(*answers: object) -> tuple[tuple[dict, dict], FakeLLM]:
    """``_call_impressum_and_form`` on a worker whose client gives *answers*."""
    llm = FakeLLM(*answers)
    worker = UnifiedEnrichmentWorker(UnifiedEnrichmentConfig(llm=llm), FakeDB(0))
    assert worker._load_prompts()
    result = worker._call_impressum_and_form("Impressum Firma 1", "<form></form>",
                                             "https://firma1.invalid/kontakt", "Firma 1")
    return result, llm


def test_the_combined_impressum_and_form_call_answers_both_in_one():
    answer = json.dumps({"impressum": {"found": True, "ceo_name": "Anna Muster"},
                         "contact_form": {"found": True, "fields": {}}})
    (imp, form), llm = _combined(answer)
    assert (imp["ceo_name"], form["found"], len(llm.calls)) == ("Anna Muster", True, 1)
    assert llm.calls[0]["pii"] is Policy.MINIMISE and llm.calls[0]["keep"] == ["Firma 1"]


@pytest.mark.parametrize("first", ['{"impressum": "nein"}', "kein JSON",
                                   LLMError(ErrorKind.BAD_REQUEST)])
def test_an_unusable_combined_answer_falls_back_to_two_calls(first):
    single_imp = json.dumps({"found": True, "ceo_name": "Anna Muster"})
    single_form = json.dumps({"found": False})
    (imp, form), llm = _combined(first, single_imp, single_form)
    assert (imp["ceo_name"], form, len(llm.calls)) == ("Anna Muster", {"found": False}, 3)


def test_no_ai_answer_in_the_combined_call_propagates():
    with pytest.raises(LLMError):
        _combined(_all_out())


@pytest.mark.parametrize("answer, both_found, expected", [
    ({"impressum_url": "https://h.invalid/imp", "contact_form_url": "/kontakt"}, False,
     ("https://h.invalid/imp", "https://h.invalid/kontakt")),
    ({}, False, ("https://h.invalid/impressum", "https://h.invalid/kontakt")),
    ({"impressum_url": "https://a.invalid/imp"}, True,
     ("https://h.invalid/impressum", "https://h.invalid/kontakt")),
])
def test_the_homepages_links_prefer_the_ais_absolute_urls(answer, both_found, expected):
    from workers.unified_enrichment_worker import _homepage_links

    links = _homepage_links(answer, "https://h.invalid/impressum", "https://h.invalid/kontakt",
                            both_found, own=("https://h.invalid",))
    assert (links["impressum_url"], links["contact_form_url"]) == expected
    assert _homepage_links({}, None, "", False, own=()) == {"impressum_url": None,
                                                            "contact_form_url": None}

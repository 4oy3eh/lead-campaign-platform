"""Discovery on the LLM client: the Gemini entries, Google search and the run's Stop.

The supplier search asks the process-wide LLM client with the Google search
tool, on the Gemini entries in list order and on discovery's own model. Stop
in any wait of the client ends the run without another request; when no
Gemini entry can answer the run ends with a German text. Keys, firms and
answers are synthetic; nothing leaves the machine.
"""

from __future__ import annotations

from datetime import datetime
from types import SimpleNamespace

import pytest
from google.genai import errors as genai_errors
from google.genai import types

from discovery.llm_client import DiscoveryLLMError, GeminiDiscoveryLLM
from shared.app_config import AppConfig
from shared.i18n import get_i18n, tr
from shared.i18n_keys import K
from shared.llm import client as llm_client
from shared.llm import gemini
from shared.llm.errors import AllEntriesOut, ErrorKind, LLMError
from shared.llm.failover import FailoverList, make_entry
from shared.llm.gate import Gate
from shared.llm.pii import Policy
from workers.discovery_worker import DiscoveryConfig, DiscoveryWorker

ANSWER = '[{"name": "Firma A", "url": "https://firma-a.example"}]'


@pytest.fixture(autouse=True)
def _german():
    i18n = get_i18n()
    previous = i18n.current_language
    i18n.set_language("de")
    yield
    i18n.set_language(previous)


def _response(text: str = ANSWER) -> types.GenerateContentResponse:
    return types.GenerateContentResponse(
        candidates=[types.Candidate(content=types.Content(parts=[types.Part(text=text)]),
                                    finish_reason="STOP")],
        usage_metadata=types.GenerateContentResponseUsageMetadata(
            prompt_token_count=3000, candidates_token_count=50, thoughts_token_count=400))


class FakeModels:
    """``client.models`` of one key: answers in turn, an exception is raised."""

    def __init__(self, log: list[dict], key: str, answers: list[object]) -> None:
        self.log, self.key, self.answers = log, key, answers

    def generate_content(self, **kwargs: object) -> types.GenerateContentResponse:
        self.log.append({"key": self.key, **kwargs})
        answer = self.answers.pop(0) if self.answers else _response()
        if isinstance(answer, BaseException):
            raise answer
        return answer


def _llm(monkeypatch, answers: dict[str, list[object]] | None = None,
         providers: tuple[str, ...] = ("gemini", "gemini")) -> tuple:
    """An LLM client on two synthetic entries whose SDK calls are recorded."""
    answers = answers or {}
    log: list[dict] = []

    def fake_client(**kwargs: object) -> SimpleNamespace:
        key = str(kwargs["api_key"])
        return SimpleNamespace(models=FakeModels(log, key, answers.setdefault(key, [])))

    monkeypatch.setattr(gemini.genai, "Client", fake_client)
    entries = [make_entry(n, provider, f"AIzaSynthetic{n:04d}", "gemini-letter-model",
                          f"Konto {n}") for n, provider in enumerate(providers, 1)]
    return llm_client.LLMClient(FailoverList(entries, jitter=lambda _s: 0.0), timeout=60), log


def _limit(quota: str, delay: str | None = None) -> genai_errors.ClientError:
    details: list[dict] = [{"@type": "type.googleapis.com/google.rpc.QuotaFailure",
                            "violations": [{"quotaId": quota}]}]
    if delay:
        details.append({"@type": "type.googleapis.com/google.rpc.RetryInfo",
                        "retryDelay": delay})
    return genai_errors.ClientError(429, {"error": {"code": 429, "details": details}})


def _server_error() -> genai_errors.ServerError:
    return genai_errors.ServerError(503, {"error": {"code": 503, "status": "UNAVAILABLE"}})


# --------------------------------------------------------------------------- #
# The request
# --------------------------------------------------------------------------- #

def test_the_search_sends_the_google_search_tool_on_the_discovery_model(monkeypatch):
    llm, log = _llm(monkeypatch)
    search = GeminiDiscoveryLLM(llm, "gemini-discovery-model", timeout=180,
                                thinking_budget=512)
    assert search.search_suppliers("Edelstahlrohre", 10) == [
        {"name": "Firma A", "url": "https://firma-a.example"}]
    config = log[0]["config"]
    assert log[0]["model"] == "gemini-discovery-model"
    assert log[0]["key"] == "AIzaSynthetic0001"
    assert [tool.google_search is not None for tool in config.tools] == [True]
    assert config.response_schema is None
    assert config.response_mime_type == "application/json"
    assert config.http_options.timeout == 180_000
    assert config.thinking_config.thinking_budget == 512
    assert (search.usage.calls, search.usage.tokens_in, search.usage.tokens_thinking) == (
        1, 3000, 400)
    assert search.last_grounded  # 3000 prompt tokens billed for a short prompt


def test_the_refinement_uses_a_schema_and_no_search(monkeypatch):
    llm, log = _llm(monkeypatch, {"AIzaSynthetic0001": [
        _response('{"ok": true, "query": "Edelstahlrohre DN50"}')]})
    result = GeminiDiscoveryLLM(llm, "gemini-discovery-model").refine_query("Rohre")
    assert (result.ok, result.query) == (True, "Edelstahlrohre DN50")
    assert log[0]["config"].tools is None
    assert log[0]["config"].response_schema is not None


def test_only_gemini_entries_are_used(monkeypatch):
    llm, log = _llm(monkeypatch, providers=("openai", "gemini"))
    GeminiDiscoveryLLM(llm, "gemini-discovery-model").search_suppliers("Rohre", 5)
    assert [call["key"] for call in log] == ["AIzaSynthetic0002"]


def test_a_minute_limit_on_entry_1_is_answered_by_entry_2(monkeypatch):
    llm, log = _llm(monkeypatch, {"AIzaSynthetic0001": [_limit("PerMinute", "7s")]})
    events: list = []
    search = GeminiDiscoveryLLM(llm, "gemini-discovery-model", on_event=events.append)
    assert len(search.search_suppliers("Rohre", 5)) == 1
    assert [call["key"] for call in log] == ["AIzaSynthetic0001", "AIzaSynthetic0002"]
    assert [event.kind for event in events] == ["failover"]


def test_a_bad_request_fails_the_call_at_once(monkeypatch):
    bad = genai_errors.ClientError(400, {"error": {"code": 400, "status": "INVALID_ARGUMENT"}})
    llm, log = _llm(monkeypatch, {"AIzaSynthetic0001": [bad]})
    with pytest.raises(DiscoveryLLMError):
        GeminiDiscoveryLLM(llm, "gemini-discovery-model").search_suppliers("Rohre", 5)
    assert len(log) == 1


def test_a_missing_discovery_model_leaves_the_entries_for_the_other_tasks(monkeypatch):
    missing = genai_errors.ClientError(404, {"error": {"code": 404, "status": "NOT_FOUND"}})
    llm, log = _llm(monkeypatch, {"AIzaSynthetic0001": [missing]})
    with pytest.raises(DiscoveryLLMError, match="gemini-retired"):
        GeminiDiscoveryLLM(llm, "gemini-retired").search_suppliers("Rohre", 5)
    assert len(log) == 1
    assert [status.state for status in llm.entries.statuses()] == ["ready", "ready"]


# --------------------------------------------------------------------------- #
# Stop and the end of the run
# --------------------------------------------------------------------------- #

def test_stop_in_a_wait_sends_no_further_request(monkeypatch):
    llm, log = _llm(monkeypatch, {"AIzaSynthetic0001": [_server_error()]},
                    providers=("gemini",))
    stop = {"pressed": False}

    def sleep(_seconds: float) -> None:
        stop["pressed"] = True  # the user presses Stop during the 10 s wait

    gate = Gate(lambda: stop["pressed"], clock=lambda: 0.0, sleep=sleep)
    with pytest.raises(LLMError) as raised:
        GeminiDiscoveryLLM(llm, "gemini-discovery-model", gate=gate).search_suppliers(
            "Rohre", 5)
    assert raised.value.kind is ErrorKind.STOPPED
    assert len(log) == 1


def test_all_gemini_entries_out_ends_the_search(monkeypatch):
    llm, _log = _llm(monkeypatch, {"AIzaSynthetic0001": [_limit("PerDay")],
                                   "AIzaSynthetic0002": [_limit("PerDay")]})
    with pytest.raises(AllEntriesOut):
        GeminiDiscoveryLLM(llm, "gemini-discovery-model").search_suppliers("Rohre", 5)


def _run_worker(llm: object) -> tuple[dict, list[str]]:
    worker = DiscoveryWorker(DiscoveryConfig(query="Rohre", count=5,
                                             model="gemini-discovery-model", llm=llm),
                             SimpleNamespace())
    finished: list[dict] = []
    lines: list[str] = []
    worker.finished_stats.connect(finished.append)
    worker.log_line.connect(lines.append)
    worker.run()
    assert len(finished) == 1
    return finished[0], lines


class RaisingLLM:
    """An LLM client whose every call raises *error*."""

    def __init__(self, error: Exception) -> None:
        self.error = error
        self.calls = 0

    def generate_prompt(self, _prompt: str, **_kwargs: object) -> None:
        self.calls += 1
        raise self.error


def test_the_run_ends_with_the_reset_time_when_every_entry_is_out():
    reset = 1_800_000_000.0
    error = AllEntriesOut(LLMError(ErrorKind.QUOTA_DAY, code=429), reset)
    stats, _lines = _run_worker(RaisingLLM(error))
    at = datetime.fromtimestamp(reset).strftime("%H:%M")
    assert stats["status"] == "failed"
    assert stats["error"] == (
        f"Lieferantensuche gestoppt: Alle Gemini-Einträge haben ihr Limit erreicht oder "
        f"sind gesperrt. Ab {at} Uhr erneut starten.")


def test_the_run_ends_when_no_entry_names_a_time():
    stats, _lines = _run_worker(RaisingLLM(AllEntriesOut(LLMError(ErrorKind.AUTH), None)))
    assert stats["error"] == tr(K.discovery.ai_stopped_no_entry_answers)


@pytest.mark.parametrize(("cause", "key"), [
    (ErrorKind.RATE_MINUTE, K.discovery.ai_stopped_limits_10_min),
    (ErrorKind.SERVER, K.discovery.ai_stopped_outage_10_min),
])
def test_the_run_ends_after_ten_minutes_without_an_answer(cause: ErrorKind, key: str):
    stalled = LLMError(ErrorKind.STALLED)
    stalled.cause = cause
    stats, _lines = _run_worker(RaisingLLM(stalled))
    assert stats["error"] == tr(key)


def test_stop_in_an_ai_wait_ends_the_run_as_stopped():
    stats, lines = _run_worker(RaisingLLM(LLMError(ErrorKind.STOPPED)))
    assert (stats["status"], stats["error"]) == ("stopped", "")
    assert "⏹ Gestoppt während des Wartens auf die KI." in lines


# --------------------------------------------------------------------------- #
# No Gemini entry
# --------------------------------------------------------------------------- #

def test_without_a_gemini_entry_the_run_does_not_start():
    from controllers.discovery_controller import DiscoveryController

    config = SimpleNamespace(settings=AppConfig.model_validate({"gemini": {"api_key": ""}}))
    controller = DiscoveryController(SimpleNamespace(), config)
    errors: list[str] = []
    controller.error_occurred.connect(errors.append)
    assert controller.start_run("Rohre", 5) is False
    assert errors == ["Für die Lieferantensuche ist ein Google-Gemini-Eintrag nötig. Bitte "
                      "unter „Einstellungen ▸ KI“ einen Gemini-Schlüssel eintragen."]


def test_stop_during_an_ai_wait_of_the_worker_ends_the_run_without_another_call(
        monkeypatch):
    """The worker hands its own Stop to the LLM client (``Gate(lambda: self.is_stopped)``)."""
    from workers import discovery_worker

    llm, log = _llm(monkeypatch, {"AIzaSynthetic0001": [_server_error()]},
                    providers=("gemini",))
    worker = DiscoveryWorker(DiscoveryConfig(query="Rohre", count=5,
                                             model="gemini-discovery-model", llm=llm,
                                             refined_query="Rohre"), SimpleNamespace())
    now = {"t": 0.0}

    def sleep(seconds: float) -> None:
        worker.stop()  # the user presses Stop during the 10 s wait after the 503
        now["t"] += seconds

    real_gate = discovery_worker.Gate
    monkeypatch.setattr(discovery_worker, "Gate", lambda stopped, *args, **kwargs: real_gate(
        stopped, clock=lambda: now["t"], sleep=sleep))
    monkeypatch.setattr(discovery_worker.WorkerBase, "open_dedicated_db",
                        staticmethod(lambda db: (SimpleNamespace(discovery=SimpleNamespace(
                            create_discovery_run=lambda **_kw: 7,
                            finish_discovery_run=lambda *_a: None)), None)))
    finished: list[dict] = []
    lines: list[str] = []
    worker.finished_stats.connect(finished.append)
    worker.log_line.connect(lines.append)
    worker.run()
    assert len(log) == 1
    assert finished[0]["status"] == "stopped"
    assert "⏹ Gestoppt während des Wartens auf die KI." in lines


# --------------------------------------------------------------------------- #
# The Google search quota is not the entry's daily quota
# --------------------------------------------------------------------------- #

def _search_quota(field: str = "quotaId"):
    violation = ({"quotaId": "SearchGroundingRequestsPerDayPerProject"} if field == "quotaId"
                 else {"quotaId": "RequestsPerDayPerProject",
                       "quotaMetric": "generativelanguage.googleapis.com/grounding_requests"})
    return genai_errors.ClientError(429, {"error": {"code": 429, "details": [
        {"@type": "type.googleapis.com/google.rpc.QuotaFailure", "violations": [violation]}]}})


@pytest.mark.parametrize("field", ["quotaId", "quotaMetric"])
def test_a_search_quota_is_classified_from_the_details(field: str):
    error = gemini.classify_gemini(_search_quota(field))
    assert error.kind is ErrorKind.SEARCH_QUOTA


def test_the_word_search_in_the_message_alone_is_an_ordinary_daily_quota():
    plain = genai_errors.ClientError(429, {"error": {
        "code": 429, "message": "Search grounding quota exceeded", "details": [
            {"@type": "type.googleapis.com/google.rpc.QuotaFailure",
             "violations": [{"quotaId": "GenerateRequestsPerDayPerProjectPerModel"}]}]}})
    assert gemini.classify_gemini(plain).kind is ErrorKind.QUOTA_DAY


def test_a_search_quota_in_discovery_leaves_the_entry_for_the_letter_text(monkeypatch):
    llm, log = _llm(monkeypatch, {"AIzaSynthetic0001": [_search_quota()]})
    with pytest.raises(LLMError) as raised:
        GeminiDiscoveryLLM(llm, "gemini-discovery-model").search_suppliers("Rohre", 5)
    assert raised.value.kind is ErrorKind.SEARCH_QUOTA
    assert len(log) == 1  # not asked again on entry 2: the search is what is used up
    assert [status.state for status in llm.entries.statuses()] == ["ready", "ready"]
    answer = llm.generate_prompt("Brief", task="ki_text", pii=Policy.NONE)
    assert answer.entry.number == 1


def test_an_ordinary_daily_quota_still_takes_the_entry_out(monkeypatch):
    llm, _log = _llm(monkeypatch, {"AIzaSynthetic0001": [_limit("PerDay")]})
    GeminiDiscoveryLLM(llm, "gemini-discovery-model").search_suppliers("Rohre", 5)
    assert [status.state for status in llm.entries.statuses()] == ["quota_day", "ready"]


def test_a_search_quota_ends_the_discovery_run_with_its_text():
    stats, _lines = _run_worker(RaisingLLM(LLMError(ErrorKind.SEARCH_QUOTA, code=429)))
    assert stats["status"] == "failed"
    assert stats["error"].startswith("Lieferantensuche gestoppt: Das Tageslimit der "
                                     "Google-Suche ist erreicht. Ab ")

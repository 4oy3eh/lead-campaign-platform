"""The LLM client: the Gemini adapter, prompts, the catalog and the process-wide client.

SDK clients are stand-ins; no key is real and no request is sent.
"""

from __future__ import annotations

import ast
from pathlib import Path
from types import SimpleNamespace

import pytest
from google.genai import errors as genai_errors
from google.genai import types

from shared.app_config import AppConfig
from shared.llm import catalog, client as llm_client, gemini, prompts
from shared.llm.errors import ErrorKind, LLMError
from shared.llm.failover import FailoverList, make_entry
from shared.llm.gate import Gate
from shared.llm.pii import Policy

ROOT = Path(__file__).parent.parent


def _response(text: str | None = "Antwort", finish: str = "STOP",
              blocked: str | None = None) -> types.GenerateContentResponse:
    parts = [types.Part(text=text)] if text is not None else []
    return types.GenerateContentResponse(
        candidates=[types.Candidate(content=types.Content(parts=parts), finish_reason=finish)],
        prompt_feedback=(types.GenerateContentResponsePromptFeedback(block_reason=blocked)
                         if blocked else None),
        usage_metadata=types.GenerateContentResponseUsageMetadata(
            prompt_token_count=11, candidates_token_count=5, thoughts_token_count=3))


# --------------------------------------------------------------------------- #
# Gemini adapter
# --------------------------------------------------------------------------- #

def _genai_client_calls(path: Path) -> list[ast.Call]:
    tree = ast.parse(path.read_text(encoding="utf-8-sig"))
    return [node for node in ast.walk(tree) if isinstance(node, ast.Call)
            and isinstance(node.func, ast.Attribute) and node.func.attr == "Client"
            and getattr(node.func.value, "id", "") == "genai"]


@pytest.mark.parametrize("path", sorted((ROOT / "shared" / "llm").glob("*.py"))
                         + [ROOT / "workers" / "gemini_service.py"],
                         ids=lambda path: path.name)
def test_every_genai_client_of_the_llm_client_has_a_timeout(path: Path):
    for call in _genai_client_calls(path):
        assert "http_options" in {keyword.arg for keyword in call.keywords}, (
            f"{path.name}:{call.lineno} builds a genai.Client without a timeout")


def test_the_adapter_builds_one_client_per_entry_with_the_timeout(monkeypatch):
    built: list[dict] = []

    def fake_client(**kwargs: object) -> SimpleNamespace:
        built.append(kwargs)
        return SimpleNamespace(models=SimpleNamespace(
            generate_content=lambda **_kw: _response()))

    monkeypatch.setattr(gemini.genai, "Client", fake_client)
    adapter = gemini.GeminiAdapter(timeout=45)
    entry = make_entry(1, "gemini", "AIzaSynthetic0001", "gemini-test-model", "A")
    assert adapter.generate(entry, "Prompt") == (
        "Antwort", {"input": 11, "output": 5, "thinking": 3, "searches": 0})
    adapter.generate(entry, "Prompt")
    assert len(built) == 1
    assert built[0]["http_options"].timeout == 45_000
    assert built[0]["api_key"] == "AIzaSynthetic0001"


@pytest.mark.parametrize(("response", "kind"), [
    (_response(blocked="SAFETY"), ErrorKind.REFUSED),
    (_response(finish="SAFETY"), ErrorKind.REFUSED),
    (_response(finish="PROHIBITED_CONTENT"), ErrorKind.REFUSED),
    (_response("{\"paragraph\": \"Abgeschni", finish="MAX_TOKENS"), ErrorKind.TRUNCATED),
    (_response(None), ErrorKind.EMPTY),
    (_response("   "), ErrorKind.EMPTY),
])
def test_the_finish_reason_is_read_before_the_text(response, kind):
    with pytest.raises(LLMError) as raised:
        gemini.read_response(response)
    assert raised.value.kind is kind


def test_a_normal_answer():
    assert gemini.read_response(_response("Ein Absatz.")) == "Ein Absatz."


# --------------------------------------------------------------------------- #
# Prompts and catalog
# --------------------------------------------------------------------------- #

def test_gemini_gets_the_common_prompt(tmp_path):
    common = tmp_path / "x.txt"
    common.write_text("common", encoding="utf-8")
    (tmp_path / "openai").mkdir()
    (tmp_path / "openai" / "x.txt").write_text("openai", encoding="utf-8")
    assert prompts.load(common, "gemini") == "common"
    assert prompts.load(common, "openai") == "openai"
    assert prompts.load(common, "claude") == "common"


def test_a_config_path_is_found_in_the_bundle():
    assert prompts.resolve("prompts/ki_personalization.txt", "gemini").is_file()


def test_fill_keeps_json_braces():
    assert prompts.fill('{"url": "{base_url}"}', {"base_url": "https://a.example"}) == (
        '{"url": "https://a.example"}')


def test_the_catalog_has_one_default_per_provider():
    for provider in ("gemini", "openai", "claude"):
        assert sum(model.default for model in catalog.models(provider)) == 1
        assert catalog.default_model(provider) in {m.id for m in catalog.models(provider)}
    ids = [model.id for model in catalog.MODELS]
    assert len(ids) == len(set(ids))
    assert catalog.default_model("gemini") == "gemini-3.1-flash-lite"


# --------------------------------------------------------------------------- #
# LLMClient
# --------------------------------------------------------------------------- #

class FakeAdapter:
    """Answers with the prompt and the entry's label; errors per entry number first."""

    def __init__(self, errors: dict[int, list[Exception]] | None = None) -> None:
        self.errors = errors or {}
        self.prompts: list[tuple[int, str]] = []

    def generate(self, entry, prompt: str, **_options: object) -> tuple[str, dict]:
        self.prompts.append((entry.number, prompt))
        pending = self.errors.get(entry.number, [])
        if pending:
            raise pending.pop(0)
        return f"{prompt} / {entry.label}", {"input": 1, "output": 1, "thinking": 0}


def _client(adapter: FakeAdapter, providers: tuple[str, ...] = ("gemini", "gemini")):
    entries = [make_entry(n, provider, f"AIzaSynthetic{n:04d}", "gemini-test-model",
                          f"Konto {n}") for n, provider in enumerate(providers, 1)]
    llm = llm_client.LLMClient(FailoverList(entries, jitter=lambda _s: 0.0), timeout=30)
    llm._adapters = {"gemini": adapter, "openai": adapter}
    return llm


def test_an_answer_names_its_entry_and_model():
    result = _client(FakeAdapter()).generate_prompt("Hallo", task="ki_text", pii=Policy.NONE)
    assert (result.text, result.entry.number, result.model, result.retries) == (
        "Hallo / Konto 1", 1, "gemini-test-model", 0)


def test_a_limit_on_entry_1_is_answered_by_entry_2():
    limit = genai_errors.ClientError(429, {"error": {"code": 429, "details": [
        {"@type": "type.googleapis.com/google.rpc.QuotaFailure",
         "violations": [{"quotaId": "PerMinute"}]}]}})
    adapter = FakeAdapter({1: [limit]})
    events: list = []
    result = _client(adapter).generate_prompt("Hallo", task="ki_text", pii=Policy.NONE, on_event=events.append)
    assert (result.entry.number, result.retries) == (2, 1)
    assert [event.kind for event in events] == ["failover"]


def test_a_prompt_file_is_filled_for_each_entry(tmp_path):
    prompt = tmp_path / "suggest.txt"
    prompt.write_text('Seite {base_url} -> {"x": 1}', encoding="utf-8")
    adapter = FakeAdapter()
    _client(adapter).generate(prompt, {"base_url": "https://a.example"}, task="enrichment", pii=Policy.NONE)
    assert adapter.prompts == [(1, 'Seite https://a.example -> {"x": 1}')]


def test_a_gemini_only_task_skips_other_providers():
    adapter = FakeAdapter()
    result = _client(adapter, ("openai", "gemini")).generate_prompt("x", task="discovery", pii=Policy.NONE)
    assert result.entry.number == 2


def test_an_unknown_task_is_refused():
    with pytest.raises(ValueError):
        _client(FakeAdapter()).generate_prompt("x", task="poetry", pii=Policy.NONE)


def test_stop_reaches_the_client():
    adapter = FakeAdapter()
    with pytest.raises(LLMError) as raised:
        _client(adapter).generate_prompt("x", task="ki_text", pii=Policy.NONE, gate=Gate(lambda: True))
    assert raised.value.kind is ErrorKind.STOPPED
    assert adapter.prompts == []


# --------------------------------------------------------------------------- #
# make_llm
# --------------------------------------------------------------------------- #

def _settings(api_key: str, **gemini: object) -> AppConfig:
    return AppConfig.model_validate({"gemini": gemini, "llm": {"entries": [
        {"api_key": api_key, "model": "gemini-test-model", "label": "Default"}]}})


def test_one_client_per_process_kept_up_to_date():
    first = llm_client.make_llm(_settings(api_key="AIzaFirst0000"), [("Firma A", "AIzaFirmA00")])
    entry = first.entries.entries[0]
    first.entries.mark(entry, LLMError(ErrorKind.QUOTA_DAY))
    second = llm_client.make_llm(_settings(api_key="AIzaFirst0000", requests_per_minute=5))
    assert second is first
    assert [e.label for e in second.entries.entries] == ["Default", "Firma A"]
    assert second.entries.pick().label == "Firma A"  # entry 1 is still out


def test_new_profile_keys_replace_the_old_ones():
    llm_client.make_llm(_settings(api_key="AIzaFirst0000"), [("Firma A", "AIzaFirmA00")])
    llm = llm_client.make_llm(_settings(api_key="AIzaFirst0000"), [])
    assert [e.label for e in llm.entries.entries] == ["Default"]


# --------------------------------------------------------------------------- #
# JSON answers
# --------------------------------------------------------------------------- #

def _recording_adapter(monkeypatch) -> list[dict]:
    sent: list[dict] = []

    def fake_client(**_kwargs: object) -> SimpleNamespace:
        def generate_content(**kwargs: object) -> types.GenerateContentResponse:
            sent.append(kwargs)
            return _response('{"a": 1}')
        return SimpleNamespace(models=SimpleNamespace(generate_content=generate_content))

    monkeypatch.setattr(gemini.genai, "Client", fake_client)
    return sent


def test_a_schema_asks_gemini_for_json_in_that_shape(monkeypatch):
    sent = _recording_adapter(monkeypatch)
    adapter = gemini.GeminiAdapter(timeout=30)
    entry = make_entry(1, "gemini", "AIzaSynthetic0001", "gemini-test-model", "A")
    schema = {"type": "OBJECT", "properties": {"a": {"type": "INTEGER"}}}
    adapter.generate(entry, "Prompt", schema=schema)
    adapter.generate(entry, "Prompt", as_json=True)
    adapter.generate(entry, "Prompt")
    assert sent[0]["config"].response_mime_type == "application/json"
    assert sent[0]["config"].response_schema == schema
    assert sent[1]["config"].response_mime_type == "application/json"
    assert sent[1]["config"].response_schema is None
    assert sent[2]["config"] is None
    # No sampling settings: Gemini 3 and the other providers want their defaults.
    assert sent[0]["config"].temperature is None


def test_the_client_hands_the_output_format_to_the_adapter():
    class Recording(FakeAdapter):
        def generate(self, entry, prompt: str, **output: object) -> tuple[str, dict]:
            self.output = output
            return super().generate(entry, prompt)

    adapter = Recording()
    llm = _client(adapter)
    llm.generate_prompt("P", task="enrichment", pii=Policy.NONE, schema={"type": "OBJECT"})
    assert adapter.output == {"schema": {"type": "OBJECT"}, "as_json": False}
    llm.generate_prompt("P", task="enrichment", pii=Policy.NONE, as_json=True)
    assert adapter.output == {"schema": None, "as_json": True}


# --------------------------------------------------------------------------- #
# Google search (grounding) and the Gemini-only options
# --------------------------------------------------------------------------- #

def test_web_search_sends_the_google_search_tool_without_a_schema(monkeypatch):
    sent = _recording_adapter(monkeypatch)
    adapter = gemini.GeminiAdapter(timeout=30)
    entry = make_entry(1, "gemini", "AIzaSynthetic0001", "gemini-test-model", "A")
    adapter.generate(entry, "Prompt", as_json=True, web_search=True, model="gemini-own",
                     timeout=180, thinking_budget=512)
    config = sent[0]["config"]
    assert sent[0]["model"] == "gemini-own"
    assert [tool.google_search is not None for tool in config.tools] == [True]
    assert config.response_mime_type == "application/json"
    assert config.response_schema is None
    assert config.http_options.timeout == 180_000
    assert config.thinking_config.thinking_budget == 512


def test_a_schema_with_web_search_is_refused(monkeypatch):
    _recording_adapter(monkeypatch)
    adapter = gemini.GeminiAdapter(timeout=30)
    entry = make_entry(1, "gemini", "AIzaSynthetic0001", "gemini-test-model", "A")
    with pytest.raises(ValueError):
        adapter.generate(entry, "Prompt", schema={"type": "OBJECT"}, web_search=True)


def test_the_usage_counts_the_reported_searches():
    response = _response()
    response.candidates[0].grounding_metadata = types.GroundingMetadata(
        web_search_queries=["Firma A Website", "Firma A Impressum"])
    assert gemini.usage_from(response)["searches"] == 2
    assert gemini.usage_from(_response())["searches"] == 0


def test_a_gemini_option_runs_a_common_task_on_gemini_entries_only():
    class Recording(FakeAdapter):
        def generate(self, entry, prompt: str, **output: object) -> tuple[str, dict]:
            self.output = output
            return super().generate(entry, prompt)

    adapter = Recording()
    result = _client(adapter, ("openai", "gemini")).generate_prompt(
        "P", task="enrichment", pii=Policy.NONE, web_search=True)
    assert result.entry.number == 2
    assert adapter.output == {"web_search": True}


def test_an_unknown_option_is_refused():
    with pytest.raises(TypeError):
        _client(FakeAdapter()).generate_prompt("P", task="enrichment", pii=Policy.NONE, temperature=0.2)


def test_a_missing_own_model_does_not_take_the_entry_out():
    missing = genai_errors.ClientError(404, {"error": {"code": 404, "status": "NOT_FOUND"}})
    adapter = FakeAdapter({1: [missing]})
    llm = _client(adapter)
    with pytest.raises(genai_errors.ClientError):
        llm.generate_prompt("P", task="discovery", pii=Policy.NONE, model="gemini-retired")
    assert [status.state for status in llm.entries.statuses()] == ["ready", "ready"]
    assert adapter.prompts == [(1, "P")]


def test_the_answer_names_the_own_model():
    result = _client(FakeAdapter()).generate_prompt("P", task="discovery", pii=Policy.NONE,
                                                    model="gemini-own")
    assert result.model == "gemini-own"


# --------------------------------------------------------------------------- #
# Batch API helpers
# --------------------------------------------------------------------------- #

def _batches(*names: str) -> SimpleNamespace:
    jobs = [SimpleNamespace(name=f"batches/{n}", display_name=name)
            for n, name in enumerate(names)]
    return SimpleNamespace(batches=SimpleNamespace(list=lambda **_kw: iter(jobs)))


def test_find_batch_job_by_its_display_name():
    job, complete = gemini.find_batch_job(_batches("a", "b", "c"), "b")
    assert (job.name, complete) == ("batches/1", True)
    assert gemini.find_batch_job(_batches("a", "c"), "b") == (None, True)
    assert gemini.find_batch_job(_batches("a", "c", "b"), "b", max_listed=2) == (None, False)


@pytest.mark.parametrize(("error", "refused"), [
    (genai_errors.ClientError(400, {"error": {"code": 400}}), True),
    (genai_errors.ClientError(429, {"error": {"code": 429}}), True),
    (genai_errors.ServerError(503, {"error": {"code": 503}}), False),
    (RuntimeError("400 in the text"), False),
])
def test_only_a_4xx_answer_proves_that_nothing_was_created(error, refused):
    assert gemini.refused_by_server(error) is refused

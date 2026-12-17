"""One client over Gemini, OpenAI and Claude entries.

* Each entry is sent through its provider's adapter, each failure classified
  by its provider's rules, so a limit on an OpenAI entry hands over to the
  next entry of any provider.
* A refusal is asked once more, of another provider: never the
  same provider again, never a third time.
* Gemini-only tasks use only the Gemini entries.

Adapters are stand-ins; keys are synthetic, nothing is sent.
"""

from __future__ import annotations

import httpx2
import openai
import pytest

from shared.llm import client as llm_client
from shared.llm.errors import ErrorKind, LLMError
from shared.llm.failover import FailoverList, make_entry
from shared.llm.pii import Policy


class FakeAdapter:
    """Answers with the entry's label; errors per entry number first."""

    def __init__(self, provider: str, errors: dict[int, list[Exception]] | None = None,
                 log: list[int] | None = None) -> None:
        self.provider = provider
        self.errors = errors if errors is not None else {}
        self.log = log if log is not None else []

    def generate(self, entry, prompt: str, **_options: object) -> tuple[str, dict]:
        assert entry.provider == self.provider
        self.log.append(entry.number)
        pending = self.errors.get(entry.number, [])
        if pending:
            raise pending.pop(0)
        return f"{prompt} / {entry.label}", {"input": 1, "output": 1, "thinking": 0}


def _client(providers: tuple[str, ...], errors: dict[int, list[Exception]] | None = None):
    log: list[int] = []
    entries = [make_entry(n, provider, f"synthetic-key-{n:04d}", f"{provider}-model",
                          f"Konto {n}") for n, provider in enumerate(providers, 1)]
    llm = llm_client.LLMClient(FailoverList(entries, jitter=lambda _s: 0.0), timeout=30)
    llm._adapters = {name: FakeAdapter(name, errors, log)
                     for name in ("gemini", "openai", "claude")}
    return llm, log


def _refused(provider: str) -> LLMError:
    return LLMError(ErrorKind.REFUSED, "stop reason refusal", provider=provider)


def _openai_429(code: str) -> openai.RateLimitError:
    request = httpx2.Request("POST", "https://api.openai.example/v1/chat/completions")
    response = httpx2.Response(429, request=request, headers={"retry-after": "5"})
    return openai.RateLimitError("synthetic", response=response,
                                 body={"code": code, "message": "synthetic"})


def test_the_client_has_an_adapter_per_provider():
    llm = llm_client.LLMClient(FailoverList([]), timeout=30)
    assert set(llm._adapters) == {"gemini", "openai", "claude"}


def test_each_entry_goes_through_its_own_adapter():
    llm, log = _client(("openai", "claude", "gemini"))
    result = llm.generate_prompt("Hallo", task="ki_text", pii=Policy.NONE)
    assert (result.provider, result.model, log) == ("openai", "openai-model", [1])


def test_a_limit_on_an_openai_entry_hands_over_to_the_next_entry():
    llm, log = _client(("openai", "gemini"), {1: [_openai_429("rate_limit_exceeded")]})
    events: list = []
    result = llm.generate_prompt("Hallo", task="ki_text", pii=Policy.NONE, on_event=events.append)
    assert (result.entry.number, log) == (2, [1, 2])
    assert [(event.kind, event.reason) for event in events] == [("failover", "limit")]


def test_a_spend_cap_takes_the_openai_entry_out_until_tomorrow():
    llm, log = _client(("openai", "claude"), {1: [_openai_429("insufficient_quota")]})
    llm.generate_prompt("Hallo", task="ki_text", pii=Policy.NONE)
    llm.generate_prompt("Hallo", task="ki_text", pii=Policy.NONE)
    assert log == [1, 2, 2]
    assert llm.entries.statuses()[0].state == "spend_cap"


def test_a_refusal_goes_to_another_provider_once():
    llm, log = _client(("claude", "claude", "gemini"), {1: [_refused("claude")]})
    events: list = []
    result = llm.generate_prompt("Brief", task="ki_text", pii=Policy.NONE, on_event=events.append)
    assert (result.entry.number, log) == (3, [1, 3])
    assert [(event.kind, event.reason, event.entry.number, event.next_entry.number)
            for event in events] == [("failover", "refused", 1, 3)]


def test_a_second_refusal_fails_the_item():
    llm, log = _client(("claude", "openai", "gemini"),
                       {1: [_refused("claude")], 2: [_refused("openai")]})
    with pytest.raises(LLMError) as raised:
        llm.generate_prompt("Brief", task="ki_text", pii=Policy.NONE)
    assert raised.value.kind is ErrorKind.REFUSED
    assert log == [1, 2]


def test_a_refusal_without_another_provider_fails_the_item():
    llm, log = _client(("claude", "claude"), {1: [_refused("claude")]})
    with pytest.raises(LLMError) as raised:
        llm.generate_prompt("Brief", task="ki_text", pii=Policy.NONE)
    assert raised.value.kind is ErrorKind.REFUSED
    assert log == [1]


def test_a_refusal_leaves_the_entry_in_the_list():
    llm, log = _client(("claude", "gemini"), {1: [_refused("claude")]})
    llm.generate_prompt("Brief", task="ki_text", pii=Policy.NONE)
    llm.generate_prompt("Brief", task="ki_text", pii=Policy.NONE)
    assert log == [1, 2, 1]


@pytest.mark.parametrize("task", ["discovery", "embeddings", "batch_enrichment"])
def test_gemini_only_tasks_skip_openai_and_claude_entries(task: str):
    llm, log = _client(("openai", "claude", "gemini"))
    assert llm.generate_prompt("x", task=task, pii=Policy.NONE).entry.number == 3
    assert log == [3]


def test_a_gemini_only_task_without_a_gemini_entry_has_no_entry():
    from shared.llm.errors import AllEntriesOut

    llm, log = _client(("openai", "claude"))
    with pytest.raises(AllEntriesOut):
        llm.generate_prompt("x", task="discovery", pii=Policy.NONE)
    assert log == []


def test_the_refusal_status_line_names_the_provider_and_the_firm():
    from shared.i18n import tr
    from shared.i18n_keys import K
    from shared.llm.retry import LLMEvent
    from workers.llm_status import event_text, provider_name

    one, two = (make_entry(n, provider, f"k{n}", "m", f"Konto {n}")
                for n, provider in ((1, "claude"), (2, "gemini")))
    text = event_text(LLMEvent("failover", one, two, reason="refused"), company="Musterbau")
    assert text == tr(K.campaign.ai_refused_next_provider, provider=provider_name("claude"),
                      company="Musterbau")
    assert provider_name("claude") == tr(K.settings.llm_provider_claude)


# --------------------------------------------------------------------------- #
# The refusing provider stays out for the rest of the call
# --------------------------------------------------------------------------- #

@pytest.mark.parametrize("second", [
    lambda: _openai_429("rate_limit_exceeded"),
    lambda: LLMError(ErrorKind.TIMEOUT, "synthetic", provider="openai"),
], ids=["429", "timeout"])
def test_after_a_refusal_the_refusing_provider_is_never_asked_again(second):
    llm, log = _client(("gemini", "openai", "openai"),
                       {1: [_refused("gemini")], 2: [second()]})
    result = llm.generate_prompt("Brief", task="ki_text", pii=Policy.NONE)
    assert result.entry.number == 3
    assert log == [1, 2, 3]


def test_a_refusal_with_the_other_provider_out_fails_as_a_refusal():
    from shared.llm.errors import AllEntriesOut

    llm, log = _client(("gemini", "openai"),
                       {1: [_refused("gemini")],
                        2: [LLMError(ErrorKind.AUTH, "synthetic", code=401,
                                     provider="openai")]})
    with pytest.raises(LLMError) as raised:
        llm.generate_prompt("Brief", task="ki_text", pii=Policy.NONE)
    assert not isinstance(raised.value, AllEntriesOut)
    assert raised.value.kind is ErrorKind.REFUSED
    assert log == [1, 2]

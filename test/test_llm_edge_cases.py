"""Edge cases of the LLM client, its failover and its settings.

* The website finder's Google search is off unless a run asks for it.
* Only the DAILY Google search quota fails a searching call; a per-minute
  search limit is an ordinary minute limit that is waited out.
* A bare grounding redirect is no firm's website.
* With every entry out, the one that comes back FIRST names the reset.
* After a refusal, the wait for a cooling entry of the other provider is
  that entry's time: the refusing provider's free entries do not count, or
  the call would retry at once in a loop.
* After a refusal, a timeout on the other provider is not asked again on a
  refusing entry or the same one: the item fails with the timeout.
* A Gemini key an older app version wrote is appended on the catalog
  default, whatever ``gemini.model`` says; on the first move the old model
  is kept.
* Two entries may carry the label "Default"; their numbers tell them apart.

Keys and URLs are synthetic; nothing is sent.
"""

from __future__ import annotations

import pytest
from google.genai import errors as genai_errors

from shared.llm.errors import AllEntriesOut, ErrorKind, LLMError
from shared.llm.failover import (
    FailoverList,
    make_entry,
    next_gemini_reset,
    next_local_midnight,
)
from shared.llm.gemini import classify_gemini

_QUOTA = "type.googleapis.com/google.rpc.QuotaFailure"
_RETRY = "type.googleapis.com/google.rpc.RetryInfo"


def test_the_website_finder_search_is_off_by_default():
    from workers.enrichment_worker import EnrichmentConfig

    assert EnrichmentConfig().web_search is False


def _search_429(quota_id: str) -> genai_errors.APIError:
    return genai_errors.ClientError(429, {"error": {
        "code": 429, "status": "RESOURCE_EXHAUSTED", "message": "synthetic",
        "details": [
            {"@type": _QUOTA, "violations": [{
                "quotaId": quota_id,
                "quotaMetric": "generativelanguage.googleapis.com/search_grounding_requests"}]},
            {"@type": _RETRY, "retryDelay": "9s"}]}})


def test_a_per_minute_search_limit_waits_instead_of_stopping():
    error = classify_gemini(_search_429("SearchGroundingRequestsPerMinutePerProject"))
    assert error.kind is ErrorKind.RATE_MINUTE
    assert error.retry_after == 9.0


def test_the_daily_search_quota_stops_the_search():
    error = classify_gemini(_search_429("SearchGroundingRequestsPerDayPerProject"))
    assert error.kind is ErrorKind.SEARCH_QUOTA


@pytest.mark.parametrize("answer", [
    "https://vertexaisearch.cloud.google.com/grounding-api-redirect/AbCdEf123",
    "https://VERTEXAISEARCH.cloud.google.com/grounding-api-redirect/xyz.",
])
def test_a_bare_grounding_redirect_is_no_website(answer: str):
    from workers.enrichment_worker import website_from_answer

    assert website_from_answer(answer) is None


def test_the_entry_that_comes_back_first_names_the_reset():
    now = 1_800_000_000.0  # a weekday, 08:00 UTC
    day, spend = next_gemini_reset(now), next_local_midnight(now)
    assert day != spend
    later, earlier = ((ErrorKind.QUOTA_DAY, ErrorKind.SPEND_CAP) if day > spend
                      else (ErrorKind.SPEND_CAP, ErrorKind.QUOTA_DAY))
    entries = FailoverList(
        [make_entry(n, "gemini", f"AIzaSynthetic{n:04d}", "gemini-test-model", f"Konto {n}")
         for n in (1, 2)], clock=lambda: now)
    one, two = entries.entries
    entries.mark(one, LLMError(later))
    entries.mark(two, LLMError(earlier))
    with pytest.raises(AllEntriesOut) as raised:
        entries.pick()
    assert raised.value.earliest_reset == min(day, spend)
    assert raised.value.kind is earlier


# --------------------------------------------------------------------------- #
# The refusal and the waits after it
# --------------------------------------------------------------------------- #

def _refusal_list(clock):
    """Entry 1 Gemini, entry 2 OpenAI, on the fake clock, without jitter."""
    return FailoverList(
        [make_entry(1, "gemini", "AIzaSynthetic0001", "gemini-test-model", "Konto 1"),
         make_entry(2, "openai", "sk-synthetic-0002", "gpt-test-model", "Luna")],
        clock=clock.time, jitter=lambda _seconds: 0.0)


class _PerEntry:
    """Raises the errors queued for each entry number, then answers."""

    def __init__(self, errors: dict[int, list[Exception]]) -> None:
        self.errors, self.used = errors, []

    def __call__(self, entry) -> str:
        self.used.append(entry.number)
        pending = self.errors.get(entry.number, [])
        if pending:
            raise pending.pop(0)
        return f"Antwort {entry.number}"


def _no_busy_loop(events: list):
    """Collect events; fail instead of spinning when waits come without end."""

    def note(event) -> None:
        events.append(event)
        if sum(1 for seen in events if seen.kind == "wait") > 5:
            raise AssertionError("the call retries without waiting (busy loop)")

    return note


def test_after_a_refusal_the_wait_is_the_other_providers_cooldown():
    """retry.py, _next_entry: the refusing entries are left out of the wait."""
    from shared.llm.gate import Gate
    from shared.llm.retry import run
    from test.test_llm_retry import Clock

    clock = Clock()
    calls = _PerEntry({
        1: [LLMError(ErrorKind.REFUSED, "refusal", provider="gemini")],
        2: [LLMError(ErrorKind.RATE_MINUTE, "synthetic", retry_after=7.0, provider="openai")],
    })
    events: list = []
    answer = run(calls, lambda _exc: None, _refusal_list(clock),
                 Gate(clock=clock.time, sleep=clock.sleep), _no_busy_loop(events),
                 clock=clock.time)
    assert (answer, calls.used) == ("Antwort 2", [1, 2, 2])
    assert [event.seconds for event in events if event.kind == "wait"] == [7.0]
    assert clock.slept() == 7.0


def test_after_a_refusal_a_timeout_fails_the_item_without_asking_again():
    """retry.py, _after: the timeout's second chance excludes the refusing entries."""
    from shared.llm.gate import Gate
    from shared.llm.retry import run
    from test.test_llm_retry import Clock

    clock = Clock()
    timeout = LLMError(ErrorKind.TIMEOUT, "ReadTimeout", provider="openai")
    calls = _PerEntry({1: [LLMError(ErrorKind.REFUSED, "refusal", provider="gemini")],
                       2: [timeout, timeout]})
    events: list = []
    with pytest.raises(LLMError) as raised:
        run(calls, lambda _exc: None, _refusal_list(clock),
            Gate(clock=clock.time, sleep=clock.sleep), _no_busy_loop(events),
            clock=clock.time)
    assert raised.value.kind is ErrorKind.TIMEOUT
    assert calls.used == [1, 2]


# --------------------------------------------------------------------------- #
# Gemini keys of an older app version
# --------------------------------------------------------------------------- #

_LUNA = {"id": "e1", "provider": "openai", "api_key": "sk-synthetic-0001",
         "model": "gpt-6-luna", "label": "Luna"}


def test_an_appended_old_key_gets_the_catalog_default_not_the_old_model():
    """config_manager._move_gemini_keys: entries exist, gemini.model is ignored."""
    from config_manager import migrate_config
    from shared.llm.catalog import default_model

    data = {"gemini": {"api_key": "AIzaSyntheticNew0001", "model": "gemini-pro-latest"},
            "llm": {"entries": [dict(_LUNA)]}}
    assert migrate_config(data) is True
    assert [(e["api_key"], e["model"]) for e in data["llm"]["entries"]][1:] == [
        ("AIzaSyntheticNew0001", default_model("gemini"))]


def test_the_first_move_keeps_the_old_model():
    from config_manager import migrate_config

    data = {"gemini": {"api_key": "AIzaSyntheticNew0001", "model": "gemini-pro-latest"}}
    assert migrate_config(data) is True
    assert [(e["api_key"], e["model"]) for e in data["llm"]["entries"]] == [
        ("AIzaSyntheticNew0001", "gemini-pro-latest")]


def test_two_entries_labelled_default_are_told_apart_by_their_number():
    """An old version wrote gemini.api_key again: the appended entry is "Default" too.

    Not a fault: labels need not be unique (the settings check provider, key
    and model only), and every status text names the entry's number.
    """
    from config_manager import migrate_config
    from shared.app_config import LlmConfig
    from shared.i18n import tr
    from shared.i18n_keys import K
    from shared.llm.failover import list_entries
    from shared.llm.retry import LLMEvent
    from workers.llm_status import event_text

    data = {"gemini": {"api_key": "AIzaSyntheticNew0002"},
            "llm": {"entries": [{"id": "e1", "provider": "gemini",
                                 "api_key": "AIzaSyntheticOld0001",
                                 "model": "gemini-test-model", "label": "Default"}]}}
    migrate_config(data)
    entries = list_entries(LlmConfig.model_validate(data["llm"]))
    assert [(e.number, e.label) for e in entries] == [(1, "Default"), (2, "Default")]
    assert event_text(LLMEvent("failover", entries[0], entries[1], reason="limit")) == tr(
        K.campaign.ai_failover_limit, nr=1, label="Default", next=2, next_label="Default")

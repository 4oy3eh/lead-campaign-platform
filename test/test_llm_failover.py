"""The ordered failover list, alone and under the retry engine, on a fake clock.

Entry 1 is always used first; the next entry only while entry 1 is cooling,
down or out; entry 1 comes back as soon as it is usable. Keys are synthetic,
nothing is sent.
"""

from __future__ import annotations

import threading
from datetime import datetime, timezone

import pytest
from google.genai import errors as genai_errors

from shared.app_config import LlmConfig, LlmEntry
from shared.llm.errors import AllEntriesOut, ErrorKind, LLMError
from shared.llm.failover import (
    FailoverList,
    list_entries,
    make_entry,
    next_gemini_reset,
)
from shared.llm.gate import Gate
from shared.llm.gemini import classify_gemini
from shared.llm.retry import run
from test.test_llm_retry import Clock

_QUOTA = "type.googleapis.com/google.rpc.QuotaFailure"
_RETRY = "type.googleapis.com/google.rpc.RetryInfo"


def _entries(count: int) -> list:
    return [make_entry(n, "gemini", f"AIzaSynthetic{n:04d}", "gemini-test-model", f"Konto {n}")
            for n in range(1, count + 1)]


def _list(clock: Clock, count: int = 2, rpm: int = 0) -> FailoverList:
    return FailoverList(_entries(count), requests_per_minute=rpm, clock=clock.time,
                        jitter=lambda _seconds: 0.0)


def _limit(quota_id: str, delay: str | None = None) -> genai_errors.APIError:
    details = [{"@type": _QUOTA, "violations": [{"quotaId": quota_id}]}]
    if delay:
        details.append({"@type": _RETRY, "retryDelay": delay})
    return genai_errors.ClientError(429, {"error": {
        "code": 429, "status": "RESOURCE_EXHAUSTED", "message": "synthetic",
        "details": details}})


class Calls:
    """Answers per entry number: a list of errors to raise first."""

    def __init__(self, errors: dict[int, list[Exception]]) -> None:
        self.errors = errors
        self.used: list[int] = []

    def __call__(self, entry) -> str:
        self.used.append(entry.number)
        pending = self.errors.get(entry.number, [])
        if pending:
            raise pending.pop(0)
        return f"Antwort {entry.number}"


def _run(clock: Clock, entries: FailoverList, calls: Calls, events: list | None = None):
    gate = Gate(clock=clock.time, sleep=clock.sleep)
    return run(calls, classify_gemini, entries, gate,
               events.append if events is not None else None, clock=clock.time)


@pytest.fixture
def clock() -> Clock:
    clock = Clock()
    clock.now = datetime(2026, 6, 10, 12, tzinfo=timezone.utc).timestamp()
    return clock


def test_entry_1_is_always_used_first(clock):
    entries = _list(clock, 3)
    for _ in range(3):
        assert entries.pick().number == 1


def test_a_minute_limit_cools_entry_1_and_entry_2_answers_at_once(clock):
    entries = _list(clock)
    calls = Calls({1: [_limit("GenerateRequestsPerMinutePerProjectPerModel", "7s")]})
    events: list = []
    start = clock.now
    assert _run(clock, entries, calls, events) == "Antwort 2"
    assert clock.now == start
    assert [(e.kind, e.entry.number, e.next_entry.number, e.reason) for e in events] == [
        ("failover", 1, 2, "limit")]

    clock.now += 6.9
    assert entries.pick().number == 2
    clock.now += 0.1
    events.clear()
    assert _run(clock, entries, Calls({}), events) == "Antwort 1"
    assert [(e.kind, e.entry.number) for e in events] == [("back", 1)]


def test_the_server_wait_is_clamped(clock):
    entries = _list(clock, 1)
    entry = entries.pick()
    entries.mark(entry, LLMError(ErrorKind.RATE_MINUTE, retry_after=900.0))
    assert entries.seconds_until_free() == 120.0
    entries.mark(entry, LLMError(ErrorKind.RATE_MINUTE, retry_after=0.1))
    assert entries.seconds_until_free() == 1.0
    entries.mark(entry, LLMError(ErrorKind.RATE_UNKNOWN))
    assert entries.seconds_until_free() == 60.0


def test_the_jitter_adds_at_most_a_tenth():
    clock = Clock()
    entries = FailoverList(_entries(1), clock=clock.time)
    for _ in range(50):
        entries.mark(entries.entries[0], LLMError(ErrorKind.RATE_MINUTE, retry_after=10.0))
        assert 10.0 <= entries.seconds_until_free() <= 11.0


def test_when_all_entries_cool_the_engine_waits_for_the_first_free_one(clock):
    entries = _list(clock)
    calls = Calls({1: [_limit("PerMinute", "30s")], 2: [_limit("PerMinute", "9s")]})
    events: list = []
    start = clock.now
    assert _run(clock, entries, calls, events) == "Antwort 2"
    assert calls.used == [1, 2, 2]
    assert clock.now - start == pytest.approx(9.0)
    assert ("wait", "rate", 9.0) in [(e.kind, e.reason, e.seconds) for e in events]


def test_a_day_limit_with_a_retry_delay_costs_one_call_and_takes_the_entry_out(clock):
    entries = _list(clock, 1)
    calls = Calls({1: [_limit("GenerateRequestsPerDayPerProjectPerModel-FreeTier", "40s")]})
    with pytest.raises(AllEntriesOut) as raised:
        _run(clock, entries, calls)
    assert calls.used == [1]
    assert raised.value.kind is ErrorKind.QUOTA_DAY
    assert raised.value.earliest_reset == next_gemini_reset(clock.now)


def test_a_day_limit_on_entry_1_moves_to_entry_2_until_the_pacific_midnight(clock):
    entries = _list(clock)
    calls = Calls({1: [_limit("GenerateRequestsPerDayPerProjectPerModel")]})
    assert _run(clock, entries, calls) == "Antwort 2"
    reset = next_gemini_reset(clock.now)
    clock.now = reset - 1
    assert entries.pick().number == 2
    clock.now = reset
    assert entries.pick().number == 1


@pytest.mark.parametrize(("now", "reset"), [
    # Winter: PST (UTC-8); 09:00 German time.
    ("2026-01-10T12:00", "2026-01-11T08:00"),
    # Summer: PDT (UTC-7); 09:00 German time.
    ("2026-06-10T12:00", "2026-06-11T07:00"),
    # March gap: the US is on summer time, Germany not yet: 08:00 German time.
    ("2026-03-10T12:00", "2026-03-11T07:00"),
    # The US switch day itself, before and after 02:00 Pacific.
    ("2026-03-08T09:30", "2026-03-09T07:00"),
    # October gap: Germany is back on winter time, the US not yet: 08:00 German time.
    ("2026-10-28T12:00", "2026-10-29T07:00"),
    # Just before midnight Pacific.
    ("2026-06-11T06:59", "2026-06-11T07:00"),
])
def test_the_gemini_day_resets_at_midnight_pacific(now: str, reset: str):
    def utc(text: str) -> float:
        return datetime.fromisoformat(text).replace(tzinfo=timezone.utc).timestamp()

    assert next_gemini_reset(utc(now)) == utc(reset)


def test_all_entries_out_names_the_earliest_reset(clock):
    entries = _list(clock, 3)
    first, second, third = entries.entries
    entries.mark(first, LLMError(ErrorKind.AUTH))
    entries.mark(second, LLMError(ErrorKind.QUOTA_DAY))
    entries.mark(third, LLMError(ErrorKind.SPEND_CAP))
    with pytest.raises(AllEntriesOut) as raised:
        entries.pick()
    assert raised.value.earliest_reset == min(next_gemini_reset(clock.now),
                                              raised.value.earliest_reset)
    assert raised.value.earliest_reset is not None
    assert entries.seconds_until_free() is None


def test_rejected_keys_everywhere_name_no_reset(clock):
    entries = _list(clock)
    for entry in entries.entries:
        entries.mark(entry, LLMError(ErrorKind.AUTH))
    with pytest.raises(AllEntriesOut) as raised:
        entries.pick()
    assert raised.value.earliest_reset is None
    assert raised.value.kind is ErrorKind.AUTH


@pytest.mark.parametrize("kind", [ErrorKind.AUTH, ErrorKind.MODEL])
def test_a_rejected_key_or_missing_model_hands_over_to_the_next_entry(clock, kind):
    entries = _list(clock)
    code = {ErrorKind.AUTH: 403, ErrorKind.MODEL: 404}[kind]
    error = genai_errors.ClientError(code, {"error": {"code": code, "status": "X"}})
    calls = Calls({1: [error]})
    assert _run(clock, entries, calls) == "Antwort 2"
    clock.now += 86400 * 3
    assert entries.pick().number == 2


def test_three_bad_requests_in_a_row_count_as_a_missing_model(clock):
    entries = _list(clock)
    first = entries.entries[0]
    bad = LLMError(ErrorKind.BAD_REQUEST)
    assert entries.mark(first, bad) is ErrorKind.BAD_REQUEST
    assert entries.mark(first, bad) is ErrorKind.BAD_REQUEST
    assert entries.mark(first, bad) is ErrorKind.MODEL
    assert entries.pick().number == 2


def test_an_answer_resets_the_bad_request_count(clock):
    entries = _list(clock)
    first = entries.entries[0]
    bad = LLMError(ErrorKind.BAD_REQUEST)
    entries.mark(first, bad)
    entries.mark(first, bad)
    entries.mark_success(first)
    assert entries.mark(first, bad) is ErrorKind.BAD_REQUEST


@pytest.mark.parametrize("kinds", [
    [ErrorKind.AUTH], [ErrorKind.MODEL], [ErrorKind.BAD_REQUEST] * 3,
])
def test_reprobe_tries_a_rejected_key_or_missing_model_again(clock, kinds):
    entries = _list(clock, count=1)
    first = entries.entries[0]
    for kind in kinds:
        entries.mark(first, LLMError(kind))
    with pytest.raises(AllEntriesOut):
        entries.pick()
    assert entries.reprobe() == 1
    assert entries.pick().number == 1
    assert entries.mark(first, LLMError(ErrorKind.BAD_REQUEST)) is ErrorKind.BAD_REQUEST


def test_reprobe_keeps_the_daily_quota_and_the_cooldowns(clock):
    entries = _list(clock, count=3)
    one, two, three = entries.entries
    entries.mark(one, LLMError(ErrorKind.QUOTA_DAY, code=429))
    entries.mark(two, LLMError(ErrorKind.SPEND_CAP, code=429))
    entries.mark(three, LLMError(ErrorKind.RATE_MINUTE, retry_after=30))
    assert entries.reprobe() == 0
    assert entries.pick() is None
    assert entries.seconds_until_free() == pytest.approx(30)


def test_a_timeout_goes_to_the_next_entry_once(clock):
    import httpx

    entries = _list(clock)
    calls = Calls({1: [httpx.ReadTimeout("read")], 2: [httpx.ReadTimeout("read")]})
    with pytest.raises(LLMError) as raised:
        _run(clock, entries, calls)
    assert raised.value.kind is ErrorKind.TIMEOUT
    assert calls.used == [1, 2]


def test_an_outage_on_entry_1_hands_over_after_its_retries(clock):
    entries = _list(clock)
    server = [genai_errors.ServerError(503, {"error": {"code": 503, "status": "UNAVAILABLE"}})
              for _ in range(3)]
    events: list = []
    assert _run(clock, entries, Calls({1: server}), events) == "Antwort 2"
    assert [e.kind for e in events] == ["wait", "wait", "failover"]
    assert events[-1].reason == "outage"


def test_the_minute_cap_holds_across_threads(clock):
    entries = _list(clock, 1, rpm=5)
    picked: list = []
    barrier = threading.Barrier(8)

    def take() -> None:
        barrier.wait()
        picked.append(entries.pick())

    threads = [threading.Thread(target=take) for _ in range(8)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    assert sum(entry is not None for entry in picked) == 5
    assert entries.seconds_until_free() == pytest.approx(60.0)


def test_new_settings_keep_the_state_of_an_entry_by_its_id(clock):
    entries = _list(clock, 2)
    first, second = entries.entries
    entries.mark(first, LLMError(ErrorKind.QUOTA_DAY))
    third = make_entry(1, "gemini", "AIzaSyntheticNew0", "gemini-test-model", "Neu")
    entries.update([third, make_entry(2, *[first.provider, first.api_key, first.model],
                                      first.label)])
    assert entries.pick().number == 1  # the new entry
    entries.mark(entries.entries[0], LLMError(ErrorKind.AUTH))
    with pytest.raises(AllEntriesOut):
        entries.pick()  # the old entry 1 is still out under its new number


# --------------------------------------------------------------------------- #
# Today's keys
# --------------------------------------------------------------------------- #

def test_the_entries_of_the_settings_and_the_old_profile_keys():
    llm = LlmConfig(entries=[
        LlmEntry(api_key="AIzaFirst0000", model="gemini-test-model", label="Default"),
        LlmEntry(api_key="AIzaPool00001", model="gemini-test-model", label="Pool 1"),
        LlmEntry(api_key="AIzaFirst0000", model="gemini-test-model", label="duplicate"),
        LlmEntry(api_key="AIzaPool00002", model="gemini-test-model", label="")])
    entries = list_entries(llm, [("Firma A", "AIzaFirmA0000"), ("Firma B", "AIzaPool00001"),
                                 ("Firma C", "")])
    assert [(e.number, e.label, e.api_key) for e in entries] == [
        (1, "Default", "AIzaFirst0000"), (2, "Pool 1", "AIzaPool00001"),
        (3, "AIzaPool…", "AIzaPool00002"), (4, "Firma A", "AIzaFirmA0000")]
    assert {e.model for e in entries} == {"gemini-test-model"}
    assert {e.provider for e in entries} == {"gemini"}


def test_the_id_and_repr_never_show_the_key():
    entry = make_entry(1, "gemini", "AIzaSecretSynthetic", "m", "A")
    assert "AIzaSecretSynthetic" not in repr(entry)
    assert "AIza" not in entry.id


def test_the_old_profile_keys_are_read_for_the_list(tmp_path):
    import json

    from shared.profile_manager import ProfileManager, ProfileStore

    for name, data in [("Firma A", {"gemini_api_key": " AIzaFirmA0000 "}),
                       ("Firma B", {"id": "x"}), ("Firma C", {"gemini_api_key": ""})]:
        (tmp_path / name).mkdir()
        (tmp_path / name / "profile.json").write_text(json.dumps(data), encoding="utf-8")
    manager = ProfileManager.__new__(ProfileManager)
    manager._store = ProfileStore(tmp_path)
    assert manager.profile_gemini_keys() == [("Firma A", "AIzaFirmA0000")]


# --------------------------------------------------------------------------- #
# Statuses for the key list, key fingerprints
# --------------------------------------------------------------------------- #

def test_the_status_of_each_entry(clock):
    from shared.llm.failover import next_gemini_reset

    entries = _list(clock, count=5)
    first, second, third, fourth, fifth = entries.entries
    entries.mark(second, LLMError(ErrorKind.RATE_MINUTE, retry_after=7.0))
    entries.mark_down(third, 60.0)
    entries.mark(fourth, LLMError(ErrorKind.QUOTA_DAY))
    entries.mark(fifth, LLMError(ErrorKind.AUTH, code=403))
    statuses = {status.entry.number: (status.state, status.until)
                for status in entries.statuses()}
    assert statuses == {1: ("ready", None),
                        2: ("cooling", clock.now + 7.0),
                        3: ("down", clock.now + 60.0),
                        4: ("quota_day", next_gemini_reset(clock.now)),
                        5: ("auth", None)}
    clock.now += 61.0
    assert [status.state for status in entries.statuses()][:3] == ["ready"] * 3
    entries.mark(first, LLMError(ErrorKind.RATE_MINUTE, retry_after=5.0))
    assert entries.statuses()[0].state == "cooling"


def test_three_bad_requests_show_as_a_missing_model(clock):
    entries = _list(clock, count=1)
    for _ in range(3):
        entries.mark(entries.entries[0], LLMError(ErrorKind.BAD_REQUEST, code=400))
    assert entries.statuses()[0].state == "model"


def test_a_key_fingerprint_is_short_stable_and_hides_the_key():
    from shared.llm.failover import key_fingerprint

    fingerprint = key_fingerprint("AIzaSynthetic0001")
    assert fingerprint == key_fingerprint("AIzaSynthetic0001")
    assert len(fingerprint) == 12 and "Synthetic" not in fingerprint
    assert fingerprint != key_fingerprint("AIzaSynthetic0002")


# --------------------------------------------------------------------------- #
# Every entry out for mixed reasons: the text follows the mix
# --------------------------------------------------------------------------- #

def _all_out(first: ErrorKind, second: ErrorKind) -> AllEntriesOut:
    clock = Clock()
    clock.now = 1_800_000_000.0
    entries = _list(clock)
    one, two = entries.entries
    entries.mark(one, LLMError(first, code=429))
    entries.mark(two, LLMError(second, code=403))
    with pytest.raises(AllEntriesOut) as raised:
        entries.pick()
    return raised.value


def test_a_daily_quota_next_to_a_rejected_key_names_the_reset():
    out = _all_out(ErrorKind.QUOTA_DAY, ErrorKind.AUTH)
    assert out.earliest_reset == next_gemini_reset(1_800_000_000.0)
    # The kind is the one of the entry that comes back first, not the last one.
    assert out.kind is ErrorKind.QUOTA_DAY
    assert out.kinds == frozenset({ErrorKind.QUOTA_DAY, ErrorKind.AUTH})


def test_only_rejected_keys_and_missing_models_name_no_time():
    out = _all_out(ErrorKind.AUTH, ErrorKind.MODEL)
    assert out.earliest_reset is None
    assert out.kinds == frozenset({ErrorKind.AUTH, ErrorKind.MODEL})


@pytest.mark.parametrize(("first", "second", "timed"), [
    (ErrorKind.QUOTA_DAY, ErrorKind.AUTH, True),
    (ErrorKind.AUTH, ErrorKind.QUOTA_DAY, True),
    (ErrorKind.AUTH, ErrorKind.MODEL, False),
])
def test_the_stop_texts_follow_the_mix(first: ErrorKind, second: ErrorKind, timed: bool):
    from enrichment.wz_classifier.batch import QuotaDayHalt, llm_halt
    from shared.i18n import tr
    from shared.i18n_keys import K
    from workers.llm_status import discovery_stop_text, enrichment_stop_text

    out = _all_out(first, second)
    if timed:
        at = datetime.fromtimestamp(out.earliest_reset).strftime("%H:%M")
        assert enrichment_stop_text(out) == tr(K.enrichment.ai_stopped_entries_out, time=at)
        assert discovery_stop_text(out) == tr(K.discovery.ai_stopped_entries_out, time=at)
        assert isinstance(llm_halt(out, "embedding"), QuotaDayHalt)
    else:
        assert enrichment_stop_text(out) == tr(K.enrichment.ai_stopped_no_entry_answers)
        assert discovery_stop_text(out) == tr(K.discovery.ai_stopped_no_entry_answers)
        halt = llm_halt(out, "embedding")
        assert (type(halt).__name__, halt.status) == ("Halt", "failed")

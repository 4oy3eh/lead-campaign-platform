#!/usr/bin/env python3
"""Integration tests for the LLM judge, with the SDK replaced by a stub.

No network: a fake client returns canned JSON, which is enough to test
everything that can actually break offline — that the prompt is blind, that the
constrained schema is sent, that a reply becomes a label record, and that one
bad answer costs one document rather than the batch.

The five fixture documents are the shapes the corpus audit found: a full real
site, a parked domain, a hijacked domain serving gambling spam, an empty
document, and the case the whole exercise is about — a real business whose
document is three words long.
"""

from __future__ import annotations

import json
import os
import sys

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from eval import judge as judge_module  # noqa: E402
from eval.judge import GeminiJudge, JudgeUsage, prompt_version  # noqa: E402
from eval.labels import SOURCE_JUDGE  # noqa: E402
from eval.sampler import SampleItem  # noqa: E402
from eval.tasks import DOC_QUALITY_TASK as TASK  # noqa: E402

PROMPT = (
    "Answer the questions.\nLanguage: {{LANGUAGE}}\n"
    "Questions:\n{{QUESTIONS}}\n--- BEGIN ---\n{{DOCUMENT}}\n--- END ---\n"
)

FIXTURES = {
    "brandts-elektro.example": (
        "TITLE: Brandts Elektrotechnik GmbH | Photovoltaik, Wallboxen, "
        "Gebäudeautomation in Musterstadt. Meisterbetrieb seit 1982.",
        {
            "is_real_business": "yes",
            "has_classifiable_signal": "yes",
            "correct_status": "ok",
            "junk_kind": "-",
            "note": "",
        },
    ),
    "parkplatz-beispiel.example": (
        "Diese Domain steht zum Verkauf. Domain parking. Jetzt anfragen.",
        {
            "is_real_business": "no",
            "has_classifiable_signal": "no",
            "correct_status": "junk",
            "junk_kind": "parked",
            "note": "",
        },
    ),
    "tischlerei-nord.example": (
        "Situs judi slot gacor terpercaya. Jackpot besar setiap hari.",
        {
            "is_real_business": "no",
            "has_classifiable_signal": "no",
            "correct_status": "junk",
            "junk_kind": "hijacked",
            "note": "",
        },
    ),
    "leerstand-beispiel.example": (
        "",
        {
            "is_real_business": "unsure",
            "has_classifiable_signal": "no",
            "correct_status": "empty",
            "junk_kind": "-",
            "note": "no text",
        },
    ),
    "tanzschule-beispiel.example": (
        "TITLE: Tanzschule Beispiel - Tanzkurse in Beispielhausen",
        {
            "is_real_business": "yes",
            "has_classifiable_signal": "yes",
            "correct_status": "ok",
            "junk_kind": "-",
            "note": "short but clear",
        },
    ),
}


class FakeResponse:
    """A stand-in for the SDK's GenerateContentResponse."""

    def __init__(self, text: str) -> None:
        """Store the reply and a plausible token usage.

        Args:
            text: The response body.
        """
        self.text = text
        self.usage_metadata = type(
            "Usage", (), {"prompt_token_count": 900, "candidates_token_count": 40}
        )()


class FakeModels:
    """The ``client.models`` surface the judge calls."""

    def __init__(self, client: FakeClient) -> None:
        """Bind this surface to its client.

        Args:
            client: The owning fake client.
        """
        self._client = client

    def generate_content(self, model: str, contents: str, config: dict):
        """Return the canned reply for whichever fixture is in the prompt.

        Args:
            model: Model id, recorded for assertions.
            contents: The rendered prompt.
            config: The generation config, recorded for assertions.

        Returns:
            A :class:`FakeResponse`.

        Raises:
            RuntimeError: When the fixture is marked as failing.
        """
        self._client.calls.append(
            {"model": model, "prompt": contents, "config": config,
             "key": self._client.api_key}
        )
        if self._client.fail:
            raise RuntimeError("INVALID_ARGUMENT: stub failure")
        if self._client.bad_reply:
            return FakeResponse("I would rather explain my reasoning in prose.")
        for text, answers in FIXTURES.values():
            if text and text in contents:
                return FakeResponse(json.dumps(answers))
        return FakeResponse(json.dumps(FIXTURES["leerstand-beispiel.example"][1]))


class FakeClient:
    """A stand-in for ``genai.Client``."""

    calls: list = []
    fail: bool = False
    bad_reply: bool = False

    def __init__(self, api_key: str, http_options: object = None) -> None:
        """Record the key and expose a models surface.

        Args:
            api_key: The key the judge picked.
            http_options: The request timeout (every client must have one).
        """
        assert http_options is not None and http_options.timeout
        self.api_key = api_key
        self.models = FakeModels(self)


@pytest.fixture(autouse=True)
def fake_sdk(monkeypatch):
    """Replace the SDK with the stub for every test in this module.

    Args:
        monkeypatch: pytest's patcher.

    Yields:
        The fake client class, with its call log reset.
    """
    FakeClient.calls = []
    FakeClient.fail = False
    FakeClient.bad_reply = False
    monkeypatch.setattr(judge_module, "genai", type("SDK", (), {"Client": FakeClient}))
    yield FakeClient


def make_judge() -> GeminiJudge:
    """Build a judge wired to the stub.

    Returns:
        The judge.
    """
    return GeminiJudge(
        task=TASK,
        prompt_template=PROMPT,
        model="gemini-2.5-flash-lite",
        api_keys=[{"key": "key-a", "label": "a"}, {"key": "key-b", "label": "b"}],
        prompt_version=prompt_version(PROMPT),
    )


def item(website: str, split: str = "holdout") -> SampleItem:
    """Build a sample item for one fixture document.

    Args:
        website: Fixture key.
        split: Which split the document belongs to.

    Returns:
        The sample item.
    """
    return SampleItem(
        website=website,
        stratum="ok|s5-20|clear",
        weight=4.5,
        split=split,
        language="de",
        text=FIXTURES[website][0],
    )


def test_every_fixture_is_labelled_and_parses():
    """Five documents in, five valid label records out."""
    judge = make_judge()
    records = judge.judge_all([item(site) for site in FIXTURES])
    assert len(records) == len(FIXTURES)
    for record in records:
        assert TASK.validate(record.labels) == ()
        assert record.source == SOURCE_JUDGE
        assert record.task_version == TASK.version
    by_site = {record.website: record.labels for record in records}
    assert by_site["tischlerei-nord.example"]["junk_kind"] == "hijacked"
    assert by_site["tanzschule-beispiel.example"]["is_real_business"] == "yes"


def test_the_prompt_never_shows_the_machine_verdict():
    """Blindness: the judge grades the document, not the extractor's answer.

    Asserted as an equality rather than as absent keywords, because that is the
    property that matters — nothing reaches the model but the questions, the
    language and the document itself.
    """
    judge = make_judge()
    judge.judge(item("parkplatz-beispiel.example"))
    prompt = FakeClient.calls[0]["prompt"]
    expected = (
        PROMPT.replace("{{QUESTIONS}}", judge.questions())
        .replace("{{LANGUAGE}}", "de")
        .replace("{{DOCUMENT}}", FIXTURES["parkplatz-beispiel.example"][0])
    )
    assert prompt == expected
    assert "signal_score" not in prompt


def test_the_questions_come_from_the_task():
    """One wording for both raters, or the agreement figure means nothing."""
    prompt = make_judge().build_prompt(item("tanzschule-beispiel.example"))
    for field in TASK.fields:
        assert field.name in prompt
    assert "Tanzschule" in prompt


def test_the_call_is_constrained_and_deterministic():
    """Schema plus temperature 0 — a judge that drifts cannot be calibrated."""
    make_judge().judge(item("leerstand-beispiel.example"))
    config = FakeClient.calls[0]["config"]
    assert config["temperature"] == 0.0
    assert config["response_mime_type"] == "application/json"
    assert config["response_schema"] == TASK.response_schema()


def test_the_record_carries_provenance():
    """A run is comparable with another only if both say what produced them."""
    judge = make_judge()
    record = judge.judge(item("brandts-elektro.example", split="calib"))
    assert record.annotator == "gemini-2.5-flash-lite"
    assert record.meta["prompt_version"] == prompt_version(PROMPT)
    assert record.split == "calib"
    assert record.weight == 4.5
    assert record.labeled_at


def test_key_1_answers_and_key_2_takes_over_on_a_limit(monkeypatch):
    """The ordered key list of the app, not a rotation; a limit fails over."""
    from google.genai import errors

    judge = make_judge()
    judge.judge_all([item(site) for site in list(FIXTURES)[:2]])
    assert {call["model"] for call in FakeClient.calls} == {"gemini-2.5-flash-lite"}
    assert {call["key"] for call in FakeClient.calls} == {"key-a"}

    limit = errors.ClientError(429, {"error": {"code": 429, "details": [
        {"@type": "type.googleapis.com/google.rpc.QuotaFailure",
         "violations": [{"quotaId": "PerMinute"}]}]}})
    real = FakeModels.generate_content
    pending = [limit]

    def limited(self, **kwargs):
        if pending and self._client.api_key == "key-a":
            raise pending.pop()
        return real(self, **kwargs)

    monkeypatch.setattr(FakeModels, "generate_content", limited)
    FakeClient.calls = []
    assert make_judge().judge(item("leerstand-beispiel.example")) is not None
    assert [call["key"] for call in FakeClient.calls] == ["key-b"]


def test_a_failing_call_costs_one_document():
    """A batch of three hundred must not end on one unanswerable document."""
    FakeClient.fail = True
    judge = make_judge()
    records = judge.judge_all([item(site) for site in FIXTURES])
    assert records == []
    assert judge.usage.failures == len(FIXTURES)


def test_an_unparseable_reply_is_counted_as_a_failure():
    """A reply outside the schema is dropped, never stored as a blank label."""
    FakeClient.bad_reply = True
    judge = make_judge()
    assert judge.judge(item("leerstand-beispiel.example")) is None
    assert judge.usage.failures == 1


def test_usage_tracks_tokens_and_cost():
    """Cost has to be visible in the run log, not on the bill."""
    usage = JudgeUsage()
    usage.add(FakeResponse("{}"))
    usage.add(FakeResponse("{}"))
    assert usage.calls == 2
    assert usage.tokens_in == 1800
    assert usage.tokens_out == 80
    assert 0 < usage.estimated_usd < 0.01
    assert "calls" in usage.line()

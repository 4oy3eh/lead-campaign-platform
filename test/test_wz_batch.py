"""Tests for the WZ 2025 batch runner (batch.py, batch_jobs.py, report.py, export.py).

Offline throughout: a fake Gemini client (embeddings, ``generate_content``,
the Files and Batches APIs), a fake crawler, and a tiny one-hot index over
real WZ 2025 leaves. Judge responses are real ``GenerateContentResponse``
objects built from REST JSON, so the code under test reads them exactly as
it reads Google's. No request leaves the machine.

PostgreSQL tests use throwaway databases on the test server (the
``pg_module_database`` fixture in conftest.py) and are skipped without one.
"""
from __future__ import annotations

import argparse
import csv
import hashlib
import json
import os
import random
import re
import shutil
import subprocess
import threading
import time
from dataclasses import replace
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace

import numpy as np
import pytest

psycopg2 = pytest.importorskip("psycopg2")

from database.connection import Database  # noqa: E402
from database.wz import WZBusyError, WzStore  # noqa: E402
from enrichment.site_extractor.cache import to_json  # noqa: E402
from enrichment.site_extractor.models import CompactSiteDoc, content_hash  # noqa: E402
from enrichment.wz_classifier import batch, batch_jobs, export, report  # noqa: E402
from enrichment.wz_classifier.batch import (  # noqa: E402
    BatchOptions,
    JudgeSettings,
    Resources,
    RetryPolicy,
    RunIdentity,
    Sample,
)
from enrichment.wz_classifier.embeddings import (  # noqa: E402
    EmbeddingConfig,
    GeminiEmbedder,
)
from enrichment.wz_classifier.gemini_keys import GeminiKeys, NoGeminiEntry  # noqa: E402
from enrichment.wz_classifier.index import Candidate, WZIndex  # noqa: E402
from enrichment.wz_classifier.lexical import LexicalIndex  # noqa: E402
from enrichment.wz_classifier.contacts_stage import ContactsSettings  # noqa: E402
from enrichment.wz_classifier.retrieval import CandidateConfig  # noqa: E402
from shared.llm.failover import FailoverList, key_fingerprint, make_entry  # noqa: E402
from shared.wz_taxonomy import WZ_VERSION, leaves  # noqa: E402
from test.revision_ddl import create  # noqa: E402 - after the importorskip above

APP_DIR = Path(__file__).resolve().parents[1]
#: Twelve real WZ 2025 leaves, spread over the catalog.
CODES = tuple(leaves()[::80][:12])
TEMPLATE = (APP_DIR / "prompts" / "wz_classify.txt").read_text(encoding="utf-8")
# gemini-3.5-flash-lite: gemini-2.5-flash's price (it serves that model since
# 2026-12-01), so the cost pins below hold; 2.5-flash itself only reads old runs.
SETTINGS = JudgeSettings(model="gemini-3.5-flash-lite", thinking_level="minimal",
                         temperature=batch.MODEL_DEFAULT_TEMPERATURE)
BATCH_SETTINGS = replace(SETTINGS, mode="batch")
#: A 2.5 model with a thinking budget and a pilot cost per document.
LITE_BATCH = JudgeSettings(model="gemini-2.5-flash-lite", thinking_budget=0, mode="batch")
FAST = RetryPolicy(retries=3, base_delay=0.01, max_delay=0.05, jitter=0.0)
CANDIDATE_LINE = re.compile(r"^## \d+\. (\S+) — ", re.M)


# =========================================================================
# Fakes
# =========================================================================

def fake_index() -> WZIndex:
    """One axis per code: a document marked WZCODE=X retrieves X first."""
    return WZIndex(np.array(CODES, dtype="U8"), np.eye(len(CODES), dtype=np.float32),
                   EmbeddingConfig().space_key(), "2026-10-03T00:00:00+00:00",
                   WZ_VERSION)


RESOURCES = Resources(template=TEMPLATE, index=fake_index(), index_sha256="i" * 64,
                      catalog_sha256="c" * 64, embedding_config=EmbeddingConfig())


def rest_response(text: str | None, prompt: int = 5000, output: int = 300,
                  thinking: int = 0, cached: int = 0, finish: str = "STOP") -> dict:
    """A generateContent response as the REST API returns it."""
    content: dict = {"role": "model"}
    if text is not None:
        content["parts"] = [{"text": text}]
    return {"candidates": [{"content": content, "finishReason": finish}],
            "usageMetadata": {"promptTokenCount": prompt,
                              "candidatesTokenCount": output,
                              "thoughtsTokenCount": thinking,
                              "cachedContentTokenCount": cached}}


def sdk_response(rest: dict):
    """The SDK object for a REST response."""
    from google.genai import types

    return types.GenerateContentResponse.model_validate(rest)


def verdict_for(prompt: str, evidence: str = "Elektromeister in Köln-Mülheim") -> str:
    """The judge's JSON: the marked code when offered, else candidate 1."""
    codes = CANDIDATE_LINE.findall(prompt)
    marker = re.search(r"WZCODE=(\S+)", prompt)
    primary = marker.group(1) if marker and marker.group(1) in codes else codes[0]
    secondary = ([{"code": code, "confidence": "mittel"}
                  for code in codes if code != primary][:1]
                 if "ZWEITCODE" in prompt else [])
    return json.dumps({
        "primary_code": primary, "primary_confidence": "hoch",
        "primary_evidence": evidence,
        "reasoning": "Der Text nennt die Tätigkeit ausdrücklich.",
        "secondary_codes": secondary, "language_mismatch": False,
    }, ensure_ascii=False)


def site_of(prompt: str) -> str:
    """The website a prompt is about (the fake documents name it)."""
    return re.search(r"SITE=(\S+)", prompt).group(1)


class FakeModels:
    """``client.models`` with embed_content and generate_content."""

    def __init__(self, behaviour=None) -> None:
        self.behaviour = behaviour or (
            lambda prompt, n: rest_response(verdict_for(prompt)))
        self.prompts: list[str] = []
        self.embedded: list[str] = []
        self.lock = threading.Lock()
        self.active = 0
        self.max_active = 0
        self.delay = 0.0

    def embed_content(self, *, model, contents, config=None):
        with self.lock:
            self.embedded.extend(contents)
        vectors = []
        for text in contents:
            marker = re.search(r"WZCODE=(\S+)", text)
            axis = CODES.index(marker.group(1)) if marker else 0
            vectors.append(SimpleNamespace(
                values=[1.0 if i == axis else 0.0 for i in range(len(CODES))]))
        return SimpleNamespace(embeddings=vectors)

    def generate_content(self, *, model, contents, config=None):
        with self.lock:
            number = len(self.prompts)
            self.prompts.append(contents)
            self.active += 1
            self.max_active = max(self.max_active, self.active)
        try:
            if self.delay:
                time.sleep(self.delay)
            result = self.behaviour(contents, number)
            return sdk_response(result) if isinstance(result, dict) else result
        finally:
            with self.lock:
                self.active -= 1


class FakeServer:
    """The state Google keeps for files and batch jobs.

    Args:
        queue_limit_lines: Lines the key's batch queue holds at once (pending
            and running jobs); a job over it is refused with 429, as Google
            refuses one over the enqueued-token limit. None: no limit.
        complete_after: A pending job completes on this many reads of its
            state (``batches.get``), as if Google finished it meanwhile.
    """

    def __init__(self, queue_limit_lines: int | None = None,
                 complete_after: int | None = None) -> None:
        self.files: dict[str, bytes] = {}
        self.jobs: dict[str, dict] = {}
        self.uploads: list[tuple[str, bytes]] = []
        self.deleted: list[str] = []
        self.counter = 0
        self.queue_limit_lines = queue_limit_lines
        self.complete_after = complete_after
        self.reads: dict[str, int] = {}
        self.pages_listed = 0

    def next_name(self, prefix: str) -> str:
        self.counter += 1
        return f"{prefix}/{self.counter:04d}"

    def file_lines(self, name: str) -> list[dict]:
        data = self.files[name].decode("utf-8")
        return [json.loads(line) for line in data.splitlines() if line.strip()]

    def input_lines(self, job_name: str) -> list[dict]:
        return self.file_lines(self.jobs[job_name]["src"])

    def queued_lines(self) -> int:
        """Lines of the jobs Google still has to run."""
        return sum(len(self.input_lines(name)) for name, job in self.jobs.items()
                   if job["state"] in ("JOB_STATE_PENDING", "JOB_STATE_RUNNING"))

    def complete(self, job_name: str, *, errors: frozenset = frozenset(),
                 drop: frozenset = frozenset(), seed: int = 7, respond=None,
                 state: str = "JOB_STATE_SUCCEEDED", error_code: int = 500) -> None:
        """Answer every line, write a shuffled results file, set the state."""
        status = "INTERNAL" if error_code >= 500 else "INVALID_ARGUMENT"
        out = []
        for line in self.input_lines(job_name):
            key = line["key"]
            if key in drop:
                continue
            if key in errors:
                out.append({"key": key, "error": {"code": error_code,
                                                  "status": status,
                                                  "message": "backend error"}})
                continue
            prompt = line["request"]["contents"][0]["parts"][0]["text"]
            body = respond(prompt) if respond else rest_response(verdict_for(prompt))
            out.append({"key": key, "response": body})
        random.Random(seed).shuffle(out)
        name = self.next_name("files/out")
        self.files[name] = "\n".join(json.dumps(o, ensure_ascii=False)
                                     for o in out).encode("utf-8")
        self.jobs[job_name].update(state=state, dest=name)


class FakeFiles:
    """``client.files``."""

    def __init__(self, server: FakeServer) -> None:
        self.server = server

    def upload(self, *, file, config=None):
        data = Path(file).read_bytes()
        name = self.server.next_name("files/in")
        self.server.files[name] = data
        self.server.uploads.append(((config or {}).get("display_name"), data))
        return SimpleNamespace(name=name)

    def download(self, *, file, config=None):
        return self.server.files[file]

    def delete(self, *, name, config=None):
        self.server.files.pop(name)
        self.server.deleted.append(name)


def quota_error():
    """What Google answers when the key's batch queue is full."""
    from google.genai import errors

    return errors.ClientError(429, {"error": {
        "code": 429, "status": "RESOURCE_EXHAUSTED",
        "message": "You exceeded your current quota, please check your plan"}})


class FakeBatches:
    """``client.batches``."""

    def __init__(self, server: FakeServer) -> None:
        self.server = server

    def _job(self, name: str):
        from google.genai import types

        job = self.server.jobs[name]
        dest = SimpleNamespace(file_name=job["dest"]) if job.get("dest") else None
        return SimpleNamespace(name=name, state=types.JobState(job["state"]),
                               display_name=job["display_name"], dest=dest)

    def create(self, *, model, src, config=None):
        limit = self.server.queue_limit_lines
        if limit is not None and (self.server.queued_lines()
                                  + len(self.server.file_lines(src))) > limit:
            raise quota_error()
        name = self.server.next_name("batches")
        self.server.jobs[name] = {"src": src, "model": model,
                                  "display_name": (config or {}).get("display_name"),
                                  "state": "JOB_STATE_PENDING"}
        return self._job(name)

    def get(self, *, name, config=None):
        after = self.server.complete_after
        if after is not None and self.server.jobs[name]["state"] == "JOB_STATE_PENDING":
            self.server.reads[name] = self.server.reads.get(name, 0) + 1
            if self.server.reads[name] >= after:
                self.server.complete(name)
        return self._job(name)

    def cancel(self, *, name, config=None):
        self.server.jobs[name]["state"] = "JOB_STATE_CANCELLING"

    def list(self, *, config=None):
        """A pager, as the SDK returns: each page is fetched when reached."""
        size = (config or {}).get("page_size") or 50
        names = list(self.server.jobs)

        def pages():
            for start in range(0, len(names), size):
                self.server.pages_listed += 1
                yield from (self._job(name) for name in names[start:start + size])

        return pages()


class FakeClient:
    """A Gemini client: models, files and batches over one fake server."""

    def __init__(self, server: FakeServer | None = None, behaviour=None) -> None:
        self.server = server or FakeServer()
        self.models = FakeModels(behaviour)
        self.files = FakeFiles(self.server)
        self.batches = FakeBatches(self.server)


class RecordingEvent(threading.Event):
    """A stop event whose waits return at once and are recorded."""

    def __init__(self) -> None:
        super().__init__()
        self.waits: list[float] = []

    def wait(self, timeout=None):
        if timeout is not None:
            self.waits.append(round(timeout, 6))
        return self.is_set()


# =========================================================================
# Pure checks (no server)
# =========================================================================

def _identity(**changes) -> RunIdentity:
    settings = JudgeSettings(model="gemini-2.5-flash", thinking_budget=0)
    fields = dict(settings=settings, prompt_sha256="p" * 64, catalog_sha256="c" * 64,
                  embedding_space_key="space", index_sha256="i" * 64)
    settings_changes = {k: v for k, v in changes.items()
                        if k in JudgeSettings.__dataclass_fields__}
    if settings_changes:
        fields["settings"] = JudgeSettings(**{**settings.__dict__, **settings_changes})
    fields.update({k: v for k, v in changes.items() if k not in settings_changes})
    return RunIdentity(**fields)


@pytest.mark.parametrize("change", [
    {"model": "gemini-2.5-flash-lite"},
    {"thinking_budget": 512},
    {"thinking_budget": None, "thinking_level": "low",
     "model": "gemini-3.1-flash-lite"},
    {"temperature": 0.2},
    {"max_output_tokens": 8192},
    {"top_k": 12},
    {"mode": "batch"},
    {"variant": "rerun"},
    {"prompt_sha256": "q" * 64},
    {"catalog_sha256": "d" * 64},
    {"embedding_space_key": "other-space"},
    {"index_sha256": "j" * 64},
    {"classifier_version": "wz-batch-1"},
    {"wz_version": "WZ 2030"},
    {"candidates": CandidateConfig(mode="hybrid")},
    {"candidates": CandidateConfig(detailed=5)},
    {"profile": "short"},
])
def test_config_key_changes_with_every_component(change):
    base = _identity()
    assert base.config_key() == _identity().config_key()
    assert _identity(**change).config_key() != base.config_key()


def test_the_default_candidate_config_keeps_every_existing_run_key():
    """Runs made before hybrid retrieval existed must resume, not restart."""
    identity = RunIdentity.of(SETTINGS, RESOURCES)
    assert "candidate_config" not in identity.components()
    assert identity.run_fields()["candidate_config"] is None


def test_the_standard_profile_keeps_every_existing_run_key():
    """Runs made before judge profiles existed must resume, not restart."""
    identity = RunIdentity.of(SETTINGS, RESOURCES)
    assert "judge_profile" not in identity.components()
    assert identity.run_fields()["judge_profile"] is None
    short = JudgeSettings(model="gemini-2.5-flash-lite", thinking_budget=0,
                          profile="short")
    fields = RunIdentity.of(short, replace(RESOURCES, profile="short")).run_fields()
    assert fields["judge_profile"] == "short"


def test_a_profile_needs_its_own_prompt():
    """Settings of one profile over another profile's prompt are refused."""
    short = JudgeSettings(model="gemini-2.5-flash-lite", thinking_budget=0,
                          profile="short")
    with pytest.raises(ValueError, match="load_resources"):
        RunIdentity.of(short, RESOURCES)


def test_a_stored_run_rebuilds_its_profile():
    """Collected batch jobs read their answers with the run's profile."""
    short = JudgeSettings(model="gemini-2.5-flash-lite", thinking_budget=0,
                          mode="batch", profile="short")
    row = {**RunIdentity.of(short, replace(RESOURCES, profile="short")).run_fields(),
           "execution_mode": "batch"}
    assert JudgeSettings.from_run(row) == short
    row["judge_profile"] = None
    assert JudgeSettings.from_run(row).profile == "standard"


def test_unknown_profiles_are_refused():
    with pytest.raises(ValueError, match="judge profile"):
        JudgeSettings(model="gemini-2.5-flash", thinking_budget=0,
                      profile="long").check()
    with pytest.raises(ValueError, match="judge profile"):
        batch.load_resources(profile="long")


def test_load_resources_reads_the_profiles_prompt():
    short = batch.load_resources(profile="short")
    assert short.profile == "short"
    assert short.template == (APP_DIR / "prompts" / "wz_classify_short.txt"
                              ).read_text(encoding="utf-8")
    assert short.prompt_sha256 != batch.load_resources().prompt_sha256


def _short_reply(secondary: list[dict]) -> dict:
    """A short-profile answer: primary CODES[0], then *secondary*."""
    return rest_response(json.dumps({
        "wer": "Ein Elektrobetrieb für Privatkunden.",
        "primary_code": CODES[0], "primary_evidence": "Elektromeister",
        "primary_confidence": "hoch", "secondary_codes": secondary,
        "language_mismatch": False}, ensure_ascii=False))


def test_the_short_profile_drops_secondaries_the_model_rates_niedrig():
    """The lab's floor: keep ``mittel`` and ``hoch``, drop ``niedrig``."""
    from enrichment.wz_classifier.index import Candidate

    candidates = [Candidate(code, "", 1.0 - rank / 10) for rank, code in enumerate(CODES[:4])]
    doc = batch.PreparedDoc(website="a.de", content_hash="h", text="t",
                            language="de", candidates=candidates)
    secondary = [{"zitat": "x", "code": CODES[1], "confidence": "niedrig"},
                 {"zitat": "y", "code": CODES[2], "confidence": "mittel"},
                 {"zitat": "z", "code": CODES[3], "confidence": "hoch"}]
    short = JudgeSettings(model="gemini-2.5-flash-lite", thinking_budget=0,
                          profile="short")
    result, _, _ = batch.read_reply(doc, sdk_response(_short_reply(secondary)), short)
    assert [c["code"] for c in result["codes"]] == [CODES[0], CODES[2], CODES[3]]
    standard = JudgeSettings(model="gemini-2.5-flash-lite", thinking_budget=0)
    result, _, _ = batch.read_reply(doc, sdk_response(_short_reply(secondary)), standard)
    assert [c["code"] for c in result["codes"]] == [CODES[0], *CODES[1:4]]


def test_each_classifier_change_is_a_new_run():
    """Runs of an older classifier are never resumed.

    wz-batch-2 normalised the documents' whitespace; wz-batch-3 allows three
    secondary codes, a schema change the key would not see otherwise.
    """
    assert batch.CLASSIFIER_VERSION == "wz-batch-3"
    assert _identity().classifier_version == "wz-batch-3"
    keys = {_identity(classifier_version=version).config_key()
            for version in ("wz-batch-1", "wz-batch-2", "wz-batch-3")}
    assert len(keys) == 3


def test_estimate_advises_a_lower_output_limit_without_thinking():
    assert "--max-output-tokens 2048" in batch.output_limit_hint(LITE_BATCH)[0]
    assert batch.output_limit_hint(replace(LITE_BATCH,
                                           max_output_tokens=2048)) == []
    thinking = JudgeSettings(model="gemini-2.5-flash", thinking_budget=-1,
                             max_output_tokens=8192, mode="batch")
    assert batch.output_limit_hint(thinking) == []


def test_prompt_and_catalog_hash_as_read_ignore_crlf(tmp_path):
    """A CRLF checkout (git autocrlf) must not start a new run."""
    lf, crlf = tmp_path / "lf.txt", tmp_path / "crlf.txt"
    lf.write_bytes("Zeile ä\nZeile ö\n".encode("utf-8"))
    crlf.write_bytes("Zeile ä\r\nZeile ö\r\n".encode("utf-8"))
    assert (batch.text_sha256(lf.read_text(encoding="utf-8"))
            == batch.text_sha256(crlf.read_text(encoding="utf-8")))


def test_settings_insist_on_an_explicit_documented_thinking_setting():
    with pytest.raises(ValueError, match="exactly one"):
        JudgeSettings(model="gemini-2.5-flash").check()
    with pytest.raises(ValueError, match="thinking-level"):
        JudgeSettings(model="gemini-3.1-flash-lite", thinking_budget=0).check()
    with pytest.raises(ValueError, match="does not take thinking level"):
        JudgeSettings(model="gemini-2.5-flash", thinking_level="low").check()
    with pytest.raises(ValueError, match="no price"):
        JudgeSettings(model="gemini-9-ultra", thinking_budget=0).check()
    with pytest.raises(ValueError, match="takes no temperature"):
        JudgeSettings(model="gemini-3.1-flash-lite", thinking_level="low",
                      temperature=0.0).check()
    warnings = JudgeSettings(model="gemini-3.1-flash-lite",
                             thinking_level="minimal", temperature=1.0).check()
    assert not any("temperature" in warning for warning in warnings)
    assert JudgeSettings(model="gemini-2.5-flash", thinking_budget=0).check() == []


def test_gemini_3_is_sent_no_temperature_and_2_5_still_is():
    """Google deprecated the sampling parameters for Gemini 3."""
    candidates = [Candidate(CODES[0], "", 0.9), Candidate(CODES[1], "", 0.5)]
    lite = JudgeSettings(model="gemini-3.1-flash-lite", thinking_level="minimal",
                         temperature=1.0).generate_config(candidates)
    assert lite.temperature is None and lite.top_p is None and lite.top_k is None
    assert lite.thinking_config.thinking_level.value.lower() == "minimal"
    flash = JudgeSettings(model="gemini-2.5-flash",
                          thinking_budget=0).generate_config(candidates)
    assert flash.temperature == 0.0


@pytest.mark.parametrize("model, level, budget, expected", [
    ("gemini-3.1-flash-lite", "minimal", None, 1.0),
    ("gemini-2.5-flash", None, 0, 0.0),
])
def test_the_temperature_defaults_to_what_the_model_takes(model, level, budget,
                                                          expected):
    parser = argparse.ArgumentParser()
    args = argparse.Namespace(
        judge_model=model, thinking_budget=budget, thinking_level=level,
        temperature=None, max_output_tokens=4096, top_k=10, mode="batch",
        variant="", retrieval="vector", lexical_weight=0.2, detailed_candidates=0,
        judge_profile="standard")
    assert batch.settings_from_args(parser, args).temperature == expected


def test_cost_counts_thinking_as_output_and_cached_at_the_cache_rate():
    usage = batch.TokenUsage(prompt=1_000_000, output=100_000, thinking=100_000,
                             cached=200_000)
    interactive = SETTINGS.cost_usd(usage)
    assert interactive == pytest.approx(0.8 * 0.30 + 0.2 * 0.03 + 0.2 * 2.50)
    assert BATCH_SETTINGS.cost_usd(usage) == pytest.approx(
        0.8 * 0.15 + 0.2 * 0.03 + 0.2 * 1.25)
    assert SETTINGS.worst_case_usd(10_000) == pytest.approx(
        (10_000 * 0.30 + 4096 * 2.50) / 1e6)


WEBSITE_PARTS = {f"v{i}.de": ("verbaende",) for i in range(40)}
WEBSITE_PARTS.update({f"o{i}.de": ("osm_contact",) for i in range(160)})
WEBSITE_PARTS.update({f"b{i}.de": ("verbaende", "osm_contact") for i in range(5)})
PARTS = ("verbaende", "osm_contact")


def test_sampling_is_deterministic_and_seed_dependent():
    first = batch.draw_sample(WEBSITE_PARTS, PARTS, 30, seed=11)
    again = batch.draw_sample(dict(reversed(list(WEBSITE_PARTS.items()))), PARTS, 30,
                              seed=11)
    assert first.websites == again.websites
    other = batch.draw_sample(WEBSITE_PARTS, PARTS, 30, seed=12)
    assert other.websites != first.websites
    assert len(set(first.websites)) == 30


def test_sampling_is_stratified_by_the_given_weights():
    weights = batch.parse_part_weights("verbaende=0.5,osm_contact=0.5", PARTS)
    sample = batch.draw_sample(WEBSITE_PARTS, PARTS, 40, seed=3, weights=weights)
    assert dict(sample.allocation) == {"verbaende": 20, "osm_contact": 20}
    assert all(part in WEBSITE_PARTS[w] for w, part in sample.drawn_part.items())
    default = batch.draw_sample(WEBSITE_PARTS, PARTS, 41, seed=3)
    # proportional to the parts' sizes: 45 and 165 of 210 memberships
    assert dict(default.allocation) == {"verbaende": 9, "osm_contact": 32}


def test_a_larger_sample_contains_the_smaller_one():
    weights = batch.parse_part_weights("verbaende=0.5,osm_contact=0.5", PARTS)
    small = batch.draw_sample(WEBSITE_PARTS, PARTS, 10, seed=5, weights=weights)
    large = batch.draw_sample(WEBSITE_PARTS, PARTS, 60, seed=5, weights=weights)
    assert set(small.websites) <= set(large.websites)


def test_a_part_that_runs_out_passes_its_share_on():
    weights = batch.parse_part_weights("verbaende=0.9,osm_contact=0.1", PARTS)
    sample = batch.draw_sample(WEBSITE_PARTS, PARTS, 100, seed=1, weights=weights)
    assert len(sample.websites) == 100
    assert sample.allocation["verbaende"] <= 45


@pytest.mark.parametrize("size", [1, 3, 5, 7, 9])
def test_equal_weights_split_odd_sizes_the_same_way_every_time(size):
    """Ties go to the scope's first part, whatever order a dict holds.

    The canary drew 5 sites as verbaende 3 / osm_contact 2, and the report
    redrew them from the run's notes (JSON with sorted keys) as 2 / 3.
    """
    in_scope_order = {"verbaende": 0.5, "osm_contact": 0.5}
    sorted_keys = json.loads(json.dumps(in_scope_order, sort_keys=True))
    assert list(sorted_keys) == ["osm_contact", "verbaende"]
    draws = [batch.draw_sample(WEBSITE_PARTS, PARTS, size, seed=7, weights=weights)
             for weights in (in_scope_order, sorted_keys, dict(in_scope_order))]
    assert len({draw.websites for draw in draws}) == 1
    assert all(dict(draw.allocation) == dict(draws[0].allocation) for draw in draws)
    assert draws[0].allocation["verbaende"] == size - size // 2
    assert batch.allocate(size, sorted_keys, {"verbaende": 40, "osm_contact": 160},
                          order=PARTS) == {"verbaende": size - size // 2,
                                           "osm_contact": size // 2}


def test_part_weights_are_validated():
    for text in ("verbaende", "nope=1", "verbaende=-1", "verbaende=x",
                 "verbaende=0,osm_contact=0"):
        with pytest.raises(ValueError):
            batch.parse_part_weights(text, PARTS)


def test_crawl_workers_are_capped_at_eight():
    assert batch.crawl_workers_for(16) == 8
    assert batch.crawl_workers_for(6) == 6
    assert batch.crawl_workers_for(0) == 1


def test_retry_policy_backs_off_exponentially():
    policy = RetryPolicy(base_delay=2.0, max_delay=60.0, jitter=0.0)
    assert [policy.delay(i) for i in range(6)] == [2, 4, 8, 16, 32, 60]


def test_error_classification_by_billing():
    import httpx
    from google.genai import errors

    quota = errors.ClientError(429, {"error": {
        "code": 429, "status": "RESOURCE_EXHAUSTED", "message": "q"}})
    assert batch.classify_error(quota) == batch.RATE_LIMITED
    assert batch.classify_error(httpx.ConnectError("refused")) == batch.NOT_SENT
    assert batch.classify_error(httpx.ConnectTimeout("slow")) == batch.NOT_SENT
    assert batch.classify_error(errors.ClientError(403, {"error": {
        "code": 403, "status": "PERMISSION_DENIED", "message": "no"}})) == batch.FATAL
    assert batch.classify_error(httpx.ReadTimeout("late")) == batch.FAILED
    assert batch.classify_error(errors.ServerError(503, {"error": {
        "code": 503, "status": "UNAVAILABLE", "message": "x"}})) == batch.SERVER_BUSY
    bad_key = errors.ClientError(400, {"error": {
        "code": 400, "status": "INVALID_ARGUMENT",
        "message": "API key not valid. Please pass a valid API key.",
        "details": [{"reason": "API_KEY_INVALID"}]}})
    assert batch.classify_error(bad_key) == batch.FATAL
    assert batch.classify_error(errors.ClientError(400, {"error": {
        "code": 400, "status": "INVALID_ARGUMENT",
        "message": "Request contains an invalid argument."}})) == batch.FAILED
    assert batch.billed_on_failure(httpx.ReadTimeout("late"))
    assert not batch.billed_on_failure(errors.ServerError(503, {"error": {}}))
    assert batch.refused_by_server(bad_key)
    assert not batch.refused_by_server(errors.ServerError(503, {"error": {}}))
    assert not batch.refused_by_server(httpx.ReadTimeout("late"))


def test_retry_busy_repeats_the_same_write(monkeypatch):
    monkeypatch.setattr(batch, "BUSY_RETRY_SECONDS", 0.0)
    calls = []

    def write(batch_rows):
        calls.append(list(batch_rows))
        if len(calls) < 3:
            raise WZBusyError("locked")
        return len(batch_rows)

    assert batch.retry_busy(write, [1, 2]) == 2
    assert calls == [[1, 2]] * 3


def test_run_refuses_without_yes_or_budget(capsys):
    base = ["run", "--judge-model", "gemini-2.5-flash", "--thinking-budget", "0",
            "--config", "does-not-exist.json"]
    with pytest.raises(SystemExit) as no_yes:
        batch.main(base + ["--budget-usd", "5"])
    assert no_yes.value.code == 2
    with pytest.raises(SystemExit) as no_budget:
        batch.main(base + ["--yes"])
    assert no_budget.value.code == 2
    with pytest.raises(SystemExit) as no_thinking:
        batch.main(["run", "--yes", "--budget-usd", "5", "--judge-model",
                    "gemini-2.5-flash", "--config", "does-not-exist.json"])
    assert no_thinking.value.code == 2
    assert "--yes" in capsys.readouterr().err


# =========================================================================
# PostgreSQL fixtures
# =========================================================================

@pytest.fixture(scope="module")
def source_database(pg_module_database):
    return pg_module_database()


@pytest.fixture(scope="module")
def target_database(pg_module_database):
    return pg_module_database()


def _fresh(params: dict, wz: bool = True) -> Database:
    """A manager on a reset schema: companies, site_crawl_cache, WZ tables."""
    manager = Database({**params, "client_encoding": "UTF8"})
    assert manager.connect(quiet=True)
    cur = manager.conn.cursor()
    cur.execute("DROP SCHEMA public CASCADE")
    cur.execute("CREATE SCHEMA public")
    cur.execute("""
        CREATE TABLE companies (
            id SERIAL PRIMARY KEY, name TEXT, website TEXT, source TEXT,
            ceo_name TEXT, junk_website BOOLEAN DEFAULT FALSE,
            -- what update_company_unified_enrichment writes (contacts runs)
            ceo_gender TEXT, email TEXT, address TEXT, plz TEXT, city TEXT,
            country TEXT)
    """)
    manager.conn.commit()
    cur.close()
    create(manager.conn, "SITE_CRAWL_DDL")
    if wz:
        create(manager.conn, "WZ_DDL", "WZ_KEY_FP_DDL")
    return manager


@pytest.fixture()
def db(source_database):
    manager = _fresh(source_database)
    yield manager
    manager.disconnect()


@pytest.fixture()
def wz(db):
    """The WZ store on the test's connection."""
    return WzStore(db)


def add_site(db, website: str, code: str, *, source: str = "osm",
             ceo: str = "Max Muster", name: str | None = None, extra: str = "",
             status: str = "ok", text: str | None = None,
             impressum: str = "") -> None:
    """A company and its crawled document, marked with the code it is about."""
    cur = db.conn.cursor()
    cur.execute("INSERT INTO companies (name, website, source, ceo_name) "
                "VALUES (%s, %s, %s, %s)",
                (name or f"Müller & Söhne {website}", website, source, ceo))
    db.conn.commit()
    cur.close()
    if status != "ok":
        doc = CompactSiteDoc(website=website, status=status,
                             content_hash=content_hash(""))
    else:
        body = text if text is not None else (
            f"Elektroinstallation und Beratung in Köln. WZCODE={code} SITE={website} "
            f"{extra}")
        doc = CompactSiteDoc(website=website, assembled_text=body, status="ok",
                             impressum=impressum,
                             content_hash=content_hash(body), language="de",
                             signal_score=len(body.split()))
    db.site_crawl.upsert_site_crawl({**doc.to_row(), "compact_doc": to_json(doc)})


def sample_of(websites, scope: str = "eligible") -> Sample:
    """A sample of exactly these websites."""
    websites = tuple(websites)
    return Sample(websites=websites, drawn_part={w: "osm_contact" for w in websites},
                  allocation={"osm_contact": len(websites)}, size=len(websites),
                  seed=1, weights=None, scope=scope)


def classify(db, websites, client, *, settings: JudgeSettings = SETTINGS,
             budget: float = 5.0, workers: int = 2, stop_event=None, progress=None,
             policy: RetryPolicy = FAST, embedder=None, resources=RESOURCES):
    """``run_batch`` for the classify stage over exactly *websites*."""
    options = BatchOptions(stage="classify", workers=workers, budget_usd=budget,
                           job_size=10_000)
    return batch.run_batch(db, options, settings, resources=resources, client=client,
                           embedder=embedder, stop_event=stop_event,
                           progress=progress, policy=policy, host="test-pc",
                           sample=sample_of(websites))


def run_row(db, run_id: int) -> dict:
    return next(run for run in WzStore(db).list_wz_runs() if run["id"] == run_id)


def results_of(db, run_id: int) -> dict[str, dict]:
    return {row["website"]: row for row in WzStore(db).get_wz_results(run_id=run_id)}


# =========================================================================
# Interactive classification
# =========================================================================

def test_classify_stores_verdicts_and_a_resume_does_nothing(db):
    sites = [f"s{i}.de" for i in range(5)]
    for i, site in enumerate(sites):
        add_site(db, site, CODES[i], extra="ZWEITCODE" if i == 0 else "")
    # Two websites serving one document: judged once, reused once.
    add_site(db, "twin-a.de", CODES[7], text="Identischer Text. WZCODE=" + CODES[7])
    add_site(db, "twin-b.de", CODES[7], text="Identischer Text. WZCODE=" + CODES[7])
    websites = sites + ["twin-a.de", "twin-b.de"]
    client = FakeClient()
    first = classify(db, websites, client)
    summary = first.classify
    assert (summary.status, summary.judged, summary.reused) == ("completed", 6, 1)
    stored = results_of(db, first.run_id)
    assert set(stored) == set(websites)
    for i, site in enumerate(sites):
        assert stored[site]["codes"][0]["code"] == CODES[i]
        assert stored[site]["codes"][0]["retriever_rank"] == 1
    assert len(stored["s0.de"]["codes"]) == 2
    assert stored["twin-b.de"]["codes"] == stored["twin-a.de"]["codes"]
    run = run_row(db, first.run_id)
    assert (run["sites_coded"], run["sites_reused"], run["status"]) == (
        6, 1, "completed")
    assert run["prompt_tokens"] == 6 * 5000 and run["cost_usd"] > 0
    assert json.loads(run["notes"].splitlines()[-1])["mode"] == "interactive"

    prompts, embedded = len(client.models.prompts), len(client.models.embedded)
    before = {site: row["classified_at"]
              for site, row in results_of(db, first.run_id).items()}
    second = classify(db, websites, client)
    assert second.run_id == first.run_id and not second.created
    assert (second.classify.judged, second.classify.stored) == (0, 0)
    assert len(client.models.prompts) == prompts
    assert len(client.models.embedded) == embedded
    after = {site: row["classified_at"]
             for site, row in results_of(db, first.run_id).items()}
    assert after == before
    assert run_row(db, first.run_id)["status"] == "completed"


def test_budget_cap_with_several_workers_never_overshoots(db):
    sites = [f"b{i}.de" for i in range(30)]
    for i, site in enumerate(sites):
        add_site(db, site, CODES[i % len(CODES)])
    client = FakeClient()
    client.models.delay = 0.01
    budget = 0.06
    result = classify(db, sites, client, budget=budget, workers=4)
    summary = result.classify
    run = run_row(db, result.run_id)
    assert summary.status == "stopped" and "budget" in summary.reason
    assert 0 < summary.judged < len(sites)
    assert run["cost_usd"] <= budget + 1e-9
    assert summary.usage.cost_usd <= budget
    worst = max(SETTINGS.worst_case_usd(len(p.encode("utf-8"))
                                        + batch.PROMPT_OVERHEAD_TOKENS)
                for p in client.models.prompts)
    # Reserving at the worst case never stops earlier than budget / worst.
    assert summary.judged >= int(budget // worst)
    assert client.models.max_active <= 4
    assert summary.stored == summary.judged == len(results_of(db, result.run_id))


def test_budget_cap_with_mixed_costs(db):
    sites = [f"m{i}.de" for i in range(24)]
    for i, site in enumerate(sites):
        add_site(db, site, CODES[i % len(CODES)])

    def behaviour(prompt, number):
        if number % 2:
            bound = len(prompt.encode("utf-8")) + batch.PROMPT_OVERHEAD_TOKENS
            return rest_response(verdict_for(prompt), prompt=bound, output=4000,
                                 thinking=96)
        return rest_response(verdict_for(prompt), prompt=800, output=60)

    client = FakeClient(behaviour=behaviour)
    client.models.delay = 0.005
    budget = 0.08
    result = classify(db, sites, client, budget=budget, workers=3)
    assert result.classify.status == "stopped"
    assert result.classify.usage.cost_usd <= budget
    assert run_row(db, result.run_id)["cost_usd"] <= budget + 1e-9
    assert run_row(db, result.run_id)["thinking_tokens"] > 0


def test_an_interrupt_after_k_results_keeps_k_stored(db):
    sites = [f"k{i}.de" for i in range(12)]
    for i, site in enumerate(sites):
        add_site(db, site, CODES[i % len(CODES)])
    stop = threading.Event()
    judged = []

    def progress(event):
        if event["stage"] == "classify" and not event["reused"]:
            judged.append(event["website"])
            if len(judged) == 4:
                stop.set()

    client = FakeClient()
    result = classify(db, sites, client, workers=1, stop_event=stop, progress=progress)
    assert result.classify.status == "stopped"
    assert len(results_of(db, result.run_id)) == len(client.models.prompts) == 4
    assert run_row(db, result.run_id)["status"] == "stopped"
    resumed = classify(db, sites, client)
    assert resumed.classify.judged == 8
    assert len(client.models.prompts) == 12
    assert len(results_of(db, result.run_id)) == 12


def test_an_interrupt_with_several_workers_loses_no_paid_answer(db):
    sites = [f"w{i}.de" for i in range(20)]
    for i, site in enumerate(sites):
        add_site(db, site, CODES[i % len(CODES)])
    stop = threading.Event()
    client = FakeClient()
    client.models.delay = 0.02

    def progress(event):
        if event["judged"] >= 3:
            stop.set()

    result = classify(db, sites, client, workers=4, stop_event=stop, progress=progress)
    assert result.classify.status == "stopped"
    assert len(results_of(db, result.run_id)) == len(client.models.prompts)
    assert len(client.models.prompts) < len(sites)


def test_rate_limit_is_retried_with_backoff_and_not_counted_as_failed(db):
    from google.genai import errors

    add_site(db, "rl.de", CODES[2])
    attempts = []

    def behaviour(prompt, number):
        attempts.append(number)
        if len(attempts) <= 2:
            raise errors.ClientError(429, {"error": {"code": 429, "message": "slow",
                                                     "status": "RESOURCE_EXHAUSTED"}})
        return rest_response(verdict_for(prompt))

    stop = RecordingEvent()
    policy = RetryPolicy(retries=4, base_delay=0.5, max_delay=8.0, jitter=0.0)
    result = classify(db, ["rl.de"], FakeClient(behaviour=behaviour), stop_event=stop,
                      policy=policy)
    assert stop.waits == [0.5, 1.0]
    assert len(attempts) == 3
    assert results_of(db, result.run_id)["rl.de"]["outcome"] == "coded"
    run = run_row(db, result.run_id)
    assert (run["sites_failed"], run["sites_coded"]) == (0, 1)


def test_a_read_error_becomes_an_error_result_and_a_connect_error_is_retried(db, wz):
    import httpx

    add_site(db, "read.de", CODES[1])
    add_site(db, "conn.de", CODES[3])
    connect_failures = []

    def behaviour(prompt, number):
        if "SITE=read.de" in prompt:
            raise httpx.ReadTimeout("no answer")
        if not connect_failures:
            connect_failures.append(1)
            raise httpx.ConnectError("refused")
        return rest_response(verdict_for(prompt))

    result = classify(db, ["read.de", "conn.de"], FakeClient(behaviour=behaviour),
                      workers=1)
    stored = results_of(db, result.run_id)
    assert stored["read.de"]["outcome"] == "error"
    assert "ReadTimeout" in stored["read.de"]["error"]
    assert stored["read.de"]["attempts"] == 1
    assert stored["conn.de"]["outcome"] == "coded"
    assert result.classify.uncertain_usd > 0
    assert run_row(db, result.run_id)["sites_failed"] == 1
    # The read error stays in the queue for a later run, not a hot loop.
    queue = wz.get_wz_docs_to_classify(["read.de"], result.run_id)
    assert [doc["website"] for doc in queue] == ["read.de"]


def test_max_tokens_without_text_is_an_error_not_a_crash(db):
    add_site(db, "cut.de", CODES[4])
    client = FakeClient(behaviour=lambda prompt, n: rest_response(
        None, prompt=6000, output=0, thinking=4096, finish="MAX_TOKENS"))
    result = classify(db, ["cut.de"], client)
    row = results_of(db, result.run_id)["cut.de"]
    assert row["outcome"] == "error" and "MAX_TOKENS" in row["error"]
    assert (row["prompt_tokens"], row["thinking_tokens"]) == (6000, 4096)
    run = run_row(db, result.run_id)
    assert run["cost_usd"] == pytest.approx(
        (6000 * 0.30 + 4096 * 2.50) / 1e6, abs=1e-5)


def test_a_refused_key_stops_the_run_without_error_rows(db):
    from google.genai import errors

    add_site(db, "k1.de", CODES[0])
    add_site(db, "k2.de", CODES[1])

    def behaviour(prompt, number):
        raise errors.ClientError(403, {"error": {"code": 403, "message": "bad key",
                                                 "status": "PERMISSION_DENIED"}})

    result = classify(db, ["k1.de", "k2.de"], FakeClient(behaviour=behaviour),
                      workers=1)
    assert result.classify.status == "failed"
    assert results_of(db, result.run_id) == {}
    assert run_row(db, result.run_id)["status"] == "failed"


def test_an_invalid_key_400_stops_the_run_and_burns_nothing(db, wz):
    from google.genai import errors

    sites = [f"ik{i}.de" for i in range(3)]
    for i, site in enumerate(sites):
        add_site(db, site, CODES[i])

    def behaviour(prompt, number):
        raise errors.ClientError(400, {"error": {
            "code": 400, "status": "INVALID_ARGUMENT",
            "message": "API key not valid. Please pass a valid API key.",
            "details": [{"reason": "API_KEY_INVALID"}]}})

    client = FakeClient(behaviour=behaviour)
    result = classify(db, sites, client, workers=1)
    assert result.classify.status == "failed"
    assert len(client.models.prompts) == 1
    assert results_of(db, result.run_id) == {}
    assert len(wz.get_wz_docs_to_classify(sites, result.run_id)) == 3


def test_a_5xx_is_retried_and_never_burns_an_attempt(db, wz):
    from google.genai import errors

    sites = [f"sb{i}.de" for i in range(5)]
    for i, site in enumerate(sites):
        add_site(db, site, CODES[i])
    overloaded = errors.ServerError(503, {"error": {
        "code": 503, "status": "UNAVAILABLE", "message": "overloaded"}})
    calls = []

    def behaviour(prompt, number):
        calls.append(site_of(prompt))
        if site_of(prompt) == "sb0.de" and calls.count("sb0.de") == 1:
            raise overloaded  # one blip: retried, then answered
        if site_of(prompt) != "sb0.de":
            raise overloaded  # the API stays down
        return rest_response(verdict_for(prompt))

    result = classify(db, sites, FakeClient(behaviour=behaviour), workers=1,
                      policy=RetryPolicy(retries=2, base_delay=0.0, jitter=0.0))
    summary = result.classify
    assert summary.status == "stopped" and "5xx" in summary.reason
    assert summary.deferred == batch.MAX_BUSY_IN_A_ROW
    stored = results_of(db, result.run_id)
    assert list(stored) == ["sb0.de"] and stored["sb0.de"]["outcome"] == "coded"
    assert run_row(db, result.run_id)["sites_failed"] == 0
    queue = {doc["website"] for doc in wz.get_wz_docs_to_classify(sites,
                                                                  result.run_id)}
    assert queue == set(sites) - {"sb0.de"}


def test_answers_in_flight_are_stored_when_the_run_breaks(db, wz, monkeypatch):
    """A non-Ctrl+C error mid-run: the calls still in flight are booked."""
    sites = [f"br{i}.de" for i in range(6)]
    for i, site in enumerate(sites):
        add_site(db, site, CODES[i])

    second_started = threading.Event()

    def behaviour(prompt, number):
        if number == 0:
            # Without this the first call can finish before the second is
            # submitted; the pool then queues the second behind it and the
            # error cancels it unsent, so only one call is ever in flight.
            assert second_started.wait(5)
        if number == 1:
            second_started.set()
            time.sleep(0.4)  # still in flight when the loop breaks
        return rest_response(verdict_for(prompt))

    original_prepare = batch.DocumentSource.prepare
    calls = []

    def prepare(self, websites):
        calls.append(websites)
        if len(calls) == 3:
            raise RuntimeError("database went away")
        return original_prepare(self, websites)

    monkeypatch.setattr(batch.DocumentSource, "prepare", prepare)
    identity = RunIdentity.of(SETTINGS, RESOURCES)
    run_id, _ = wz.get_or_create_wz_run(identity.config_key(), identity.run_fields())
    client = FakeClient(behaviour=behaviour)
    classifier = batch.InteractiveClassifier(
        db, run_id, SETTINGS, RESOURCES, client,
        GeminiEmbedder("", RESOURCES.embedding_config, client=client),
        budget_usd=5.0, workers=2, policy=FAST, queue_chunk=2)
    with pytest.raises(RuntimeError, match="database went away"):
        classifier.run(sites)
    assert len(client.models.prompts) == 2
    assert len(results_of(db, run_id)) == 2


def test_a_hybrid_run_offers_what_only_the_lexical_side_found(db, wz, monkeypatch):
    """The fusion reaches the prompt, the short tail too, and the run keeps it."""
    lexical_only = CODES[11]
    monkeypatch.setattr(batch, "default_lexical_index", lambda: LexicalIndex(
        {code: ("Sonderanfertigung Sonderwort" if code == lexical_only
                else "Bergbau Tagebau") for code in CODES}))
    add_site(db, "hy.de", CODES[0], extra="Sonderwort Sonderanfertigung")
    settings = replace(SETTINGS, top_k=3,
                             candidates=CandidateConfig(mode="hybrid",
                                                        lexical_weight=1.0,
                                                        detailed=1))
    client = FakeClient()
    result = classify(db, ["hy.de"], client, settings=settings)
    (prompt,) = client.models.prompts
    offered = CANDIDATE_LINE.findall(prompt)
    # At weight 1 the lexical find (vector rank 12) outranks the vector's first.
    assert offered[:2] == [lexical_only, CODES[0]] and len(offered) == 3
    blocks = prompt.split("## ")
    assert "Umfasst" in blocks[1] and all("Umfasst" not in b for b in blocks[2:4])
    run = run_row(db, result.run_id)
    assert JudgeSettings.from_run(run) == settings
    assert json.loads(run["candidate_config"])["mode"] == "hybrid"
    stored = wz.get_wz_retrieval(["hy.de"], RESOURCES.embedding_config.space_key(),
                                 RESOURCES.index_sha256)["hy.de"]
    assert len(stored) == len(CODES)  # the fake index holds 12, fewer than 50


def _contacts_job_row(website: str) -> dict:
    return {"website": website, "request_key": f"k-{website}", "is_primary": True,
            "content_hash": "h", "language": "de", "score_margin": None,
            "candidates": []}


def test_jobs_carry_their_task_and_model_and_old_jobs_read_as_judge(db, wz):
    run_id, _ = wz.get_or_create_wz_run("task-config", RunIdentity.of(
        BATCH_SETTINGS, RESOURCES).run_fields())
    judge = wz.create_wz_batch_job(run_id, "wz-judge", [_contacts_job_row("j.de")],
                                   model="gemini-2.5-flash")
    contacts = wz.create_wz_batch_job(
        run_id, "wz-contacts", [_contacts_job_row("c.de")], task="contacts",
        model="gemini-2.5-flash-lite", prompt_sha256="p" * 64)
    legacy = wz.create_wz_batch_job(run_id, "wz-legacy", [_contacts_job_row("l.de")])
    cur = db.conn.cursor()
    cur.execute("UPDATE wz_batch_jobs SET task = NULL, model = NULL WHERE id = %s",
                (legacy,))
    db.conn.commit()
    cur.close()
    jobs = {job["id"]: job for job in wz.get_wz_batch_jobs(run_id=run_id)}
    assert (jobs[contacts]["task"], jobs[contacts]["model"]) == (
        "contacts", "gemini-2.5-flash-lite")
    assert (jobs[legacy]["task"], jobs[legacy]["model"]) == ("judge",
                                                             BATCH_SETTINGS.model)
    judge_jobs = wz.get_wz_batch_jobs(run_id=run_id, task="judge")
    assert [j["id"] for j in judge_jobs] == [judge, legacy]
    # An open contacts request never keeps a site from being classified.
    assert set(wz.get_wz_open_batch_websites(run_id)) == {"j.de", "l.de"}
    assert set(wz.get_wz_open_batch_websites(run_id, task="contacts")) == {"c.de"}
    # The queue cap counts a job for the model it runs.
    lite = batch_jobs.in_flight_jobs(db, "gemini-2.5-flash-lite")
    assert [j["id"] for j in lite] == [contacts]
    with pytest.raises(ValueError, match="task"):
        wz.create_wz_batch_job(run_id, "wz-bad", [_contacts_job_row("b.de")],
                               task="other")


def test_contacts_counters_add_to_columns_an_older_table_left_empty(db, wz):
    run_id, _ = wz.get_or_create_wz_run("usage-config", RunIdentity.of(
        SETTINGS, RESOURCES).run_fields())
    wz.add_wz_run_usage(run_id, {"contacts_prompt_tokens": 1240,
                                 "contacts_output_tokens": 110,
                                 "contacts_cost_usd": 0.000084})
    wz.add_wz_run_usage(run_id, {"contacts_cost_usd": 0.000084})
    run = run_row(db, run_id)
    assert (run["contacts_prompt_tokens"], run["contacts_output_tokens"]) == (1240, 110)
    assert run["contacts_cost_usd"] == pytest.approx(0.00017, abs=1e-5)
    assert run["cost_usd"] == 0


def _verdict_snapshot(db, run_id: int) -> dict:
    """Everything of a run's verdicts but their contacts."""
    cur = db.conn.cursor()
    cur.execute("""
        SELECT r.website, r.outcome, r.content_hash, r.attempts, r.pending_hash,
               r.pending_attempts, r.classified_at, r.evidence,
               array_agg(k.code ORDER BY k.rank)
        FROM wz_site_results r LEFT JOIN wz_site_codes k
             ON k.website = r.website AND k.run_id = r.run_id
        WHERE r.run_id = %s GROUP BY r.website, r.outcome, r.content_hash,
              r.attempts, r.pending_hash, r.pending_attempts, r.classified_at,
              r.evidence""", (run_id,))
    rows = {row[0]: row[1:] for row in cur.fetchall()}
    cur.execute("SELECT status, sites_coded, sites_refused, sites_failed, cost_usd, "
                "prompt_tokens, output_tokens FROM wz_runs WHERE id = %s", (run_id,))
    rows["_run"] = cur.fetchone()
    cur.close()
    return rows


def _contacts_result(db, run_id: int, website: str, outcome: str = "read",
                     **fields) -> dict:
    content_hash = results_of(db, run_id)[website]["content_hash"]
    contacts = {"status": "ok" if outcome == "read" else "error",
                "content_hash": content_hash, **fields}
    return {"website": website, "content_hash": content_hash, "outcome": outcome,
            "contacts": contacts}


def test_contacts_are_stored_alone_and_leave_the_queue(db, wz):
    sites = ["q1.de", "q2.de"]
    for i, site in enumerate(sites):
        add_site(db, site, CODES[i], impressum=f"Inhaber: Max {i}")
    run_id = classify(db, sites, FakeClient()).run_id
    assert wz.get_wz_contacts_queue_websites(sites, run_id) == sites
    before = _verdict_snapshot(db, run_id)
    written = wz.store_wz_contacts(run_id, [
        _contacts_result(db, run_id, "q1.de", ceo_name="Max Null")])
    assert written == {"q1.de"}
    assert _verdict_snapshot(db, run_id) == before  # the verdict is untouched
    assert wz.get_wz_contacts_queue_websites(sites, run_id) == ["q2.de"]
    (row,) = wz.get_wz_contacts_queue(["q2.de"], run_id)
    assert row["content_hash"] and "Inhaber" in row["compact_doc"]
    assert dict(wz.get_wz_run_contacts(run_id))["q1.de"]["ceo_name"] == "Max Null"


def test_failed_reads_count_attempts_and_never_replace_a_read(db, wz):
    add_site(db, "fa.de", CODES[0], impressum="Inhaber: Max")
    add_site(db, "ok.de", CODES[1], impressum="Inhaber: Moritz")
    run_id = classify(db, ["fa.de", "ok.de"], FakeClient()).run_id
    for _ in range(wz.WZ_CONTACTS_MAX_ATTEMPTS):
        assert wz.get_wz_contacts_queue_websites(["fa.de"], run_id) == ["fa.de"]
        wz.store_wz_contacts(run_id, [
            _contacts_result(db, run_id, "fa.de", "error", error="boom")])
    stored = results_of(db, run_id)["fa.de"]["contacts"]
    assert stored["attempts"] == wz.WZ_CONTACTS_MAX_ATTEMPTS
    assert wz.get_wz_contacts_queue_websites(["fa.de"], run_id) == []
    assert wz.get_wz_run_contacts(run_id) == []  # errors are never applied
    wz.store_wz_contacts(run_id, [_contacts_result(db, run_id, "ok.de",
                                                   ceo_name="Moritz")])
    assert wz.store_wz_contacts(run_id, [
        _contacts_result(db, run_id, "ok.de", "error", error="late")]) == set()
    assert results_of(db, run_id)["ok.de"]["contacts"]["ceo_name"] == "Moritz"


def test_a_contacts_batch_store_claims_once_and_counts_apart_from_wz(db, wz):
    add_site(db, "cb.de", CODES[0], impressum="Inhaber: Max")
    run_id = classify(db, ["cb.de"], FakeClient()).run_id
    wz_cost = run_row(db, run_id)["cost_usd"]
    job_id = wz.create_wz_batch_job(run_id, "wz-c-1", [_contacts_job_row("cb.de")],
                                    task="contacts", model="gemini-2.5-flash-lite")
    item = {"website": "cb.de", "outcome": "read",
            "result": _contacts_result(db, run_id, "cb.de", ceo_name="Max"),
            "usage": {"contacts_prompt_tokens": 1240, "contacts_output_tokens": 110,
                      "contacts_cost_usd": 0.000084}}
    assert wz.store_wz_contacts_batch_results(job_id, run_id, [item]) == {"cb.de"}
    assert wz.store_wz_contacts_batch_results(job_id, run_id, [item]) == set()
    run = run_row(db, run_id)
    assert run["cost_usd"] == wz_cost  # the WZ cost does not move
    assert run["contacts_prompt_tokens"] == 1240
    # NUMERIC(12,5): one line's cost rounds; real stores add 50 lines at once.
    assert run["contacts_cost_usd"] == pytest.approx(0.000084, abs=1e-5)
    (job,) = wz.get_wz_batch_jobs(run_id=run_id, task="contacts")
    assert job["actual_usd"] == pytest.approx(0.00008, abs=1e-5)
    assert job["open_requests"] == 0


CONTACTS = ContactsSettings.build(
    "gemini-2.5-flash-lite", "interactive",
    (APP_DIR / "prompts" / "wz_contacts.txt").read_text(encoding="utf-8"))
OWNER = re.compile(r"Inhaber(?:in)?: ([^,\n]+)")


def contacts_reply(prompt: str) -> dict:
    """The contacts answer: the owner named in the Impressum, if any."""
    match = OWNER.search(prompt)
    name = match.group(1).strip() if match else "unavailable"
    return rest_response(json.dumps({"impressum": {
        "ceo_name": name, "ceo_gender": "Herr" if match else None,
        "found": bool(match), "confidence": 0.95 if match else 0.0,
        "email": "info@firma.de" if match else None, "address": None,
        "plz": None, "city": None, "country": None}}), prompt=1240, output=110)


def both(prompt: str, number: int) -> dict:
    """A WZ verdict for a judge prompt, contacts for a contacts prompt."""
    if "IMPRESSUM-AUSZUG" in prompt:
        return contacts_reply(prompt)
    return rest_response(verdict_for(prompt))


def contacts_stage(db, websites, client, *, budget: float = 1.0,
                   settings: JudgeSettings = SETTINGS, stage: str = "contacts",
                   contacts: ContactsSettings = CONTACTS, workers: int = 2):
    options = BatchOptions(stage=stage, budget_usd=budget, workers=workers,
                           contacts=stage == "all", contacts_mode=contacts.mode,
                           job_size=10_000)
    return batch.run_batch(db, options, settings, resources=RESOURCES, client=client,
                           policy=FAST, host="test-pc", sample=sample_of(websites),
                           contacts_settings=contacts)


def _contacts_prompts(client) -> list[str]:
    return [p for p in client.models.prompts if "IMPRESSUM-AUSZUG" in p]


def test_the_contacts_stage_reads_classified_sites_and_leaves_wz_untouched(db):
    add_site(db, "cs1.de", CODES[0], impressum="Inhaber: Max Muster, Köln")
    add_site(db, "cs2.de", CODES[1], impressum="")  # no Impressum: no call
    add_site(db, "cs3.de", CODES[2], status="dead")  # no verdict to read for
    sites = ["cs1.de", "cs2.de", "cs3.de"]
    client = FakeClient(behaviour=both)
    run_id = classify(db, sites, client).run_id
    before = _verdict_snapshot(db, run_id)
    result = contacts_stage(db, sites, client)
    assert result.run_id == run_id and result.contacts.status == "completed"
    assert (result.contacts.read, result.contacts.empty, result.contacts.calls) \
        == (1, 1, 1)
    assert _verdict_snapshot(db, run_id) == before
    (prompt,) = _contacts_prompts(client)
    assert "Max Muster" in prompt and "KANDIDATEN" not in prompt
    stored = {site: row["contacts"] for site, row in results_of(db, run_id).items()}
    assert stored["cs1.de"]["ceo_name"] == "Max Muster"
    assert stored["cs1.de"]["model"] == "gemini-2.5-flash-lite"
    assert stored["cs1.de"]["prompt_sha256"] == CONTACTS.prompt_sha256
    assert stored["cs2.de"]["empty"] is True
    run = run_row(db, run_id)
    assert (run["contacts_prompt_tokens"], run["contacts_output_tokens"]) == (1240, 110)
    assert run["contacts_cost_usd"] > 0 and run["status"] == before["_run"][0]
    again = contacts_stage(db, sites, client).contacts
    assert again.calls == 0 and len(_contacts_prompts(client)) == 1


def test_the_contacts_request_carries_its_own_model_and_schema():
    config = CONTACTS.config_for(None)
    assert list(config.response_schema["properties"]) == ["impressum"]
    assert config.max_output_tokens == 512 and config.temperature == 0.0
    assert config.thinking_config.thinking_budget == 0
    assert CONTACTS.model == "gemini-2.5-flash-lite"
    level = ContactsSettings.build("gemini-3.1-flash-lite", "batch", "x {impressum}")
    assert level.config_for(None).temperature is None
    assert level.generation.thinking_level == "minimal"


def test_identical_impressums_are_asked_once_and_stored_per_site(db):
    chain = "Inhaber: Erika Kette, Filiale"
    for i in range(3):
        add_site(db, f"ch{i}.de", CODES[i], impressum=chain)
    sites = [f"ch{i}.de" for i in range(3)]
    client = FakeClient(behaviour=both)
    run_id = classify(db, sites, client).run_id
    summary = contacts_stage(db, sites, client).contacts
    assert (summary.calls, summary.read, summary.reused) == (1, 3, 2)
    stored = results_of(db, run_id)
    assert {stored[s]["contacts"]["ceo_name"] for s in sites} == {"Erika Kette"}
    assert stored["ch2.de"]["contacts"]["content_hash"] == stored["ch2.de"][
        "content_hash"]


def test_a_failing_read_is_retried_up_to_the_cap_and_spends_no_wz_attempt(db, wz):
    add_site(db, "bad.de", CODES[0], impressum="Inhaber: Max Muster")

    def garbage(prompt, number):
        if "IMPRESSUM-AUSZUG" in prompt:
            return rest_response("<html>kein json</html>")
        return rest_response(verdict_for(prompt))

    client = FakeClient(behaviour=garbage)
    run_id = classify(db, ["bad.de"], client).run_id
    attempts = results_of(db, run_id)["bad.de"]["attempts"]
    for _ in range(wz.WZ_CONTACTS_MAX_ATTEMPTS + 1):
        contacts_stage(db, ["bad.de"], client)
    assert len(_contacts_prompts(client)) == wz.WZ_CONTACTS_MAX_ATTEMPTS
    row = results_of(db, run_id)["bad.de"]
    assert row["contacts"]["status"] == "error"
    assert "unreadable answer" in row["contacts"]["error"]
    assert row["attempts"] == attempts and row["outcome"] == "coded"


def test_the_contacts_budget_is_never_overshot(db):
    for i in range(4):
        add_site(db, f"bd{i}.de", CODES[i], impressum=f"Inhaber: Person {i}")
    sites = [f"bd{i}.de" for i in range(4)]
    client = FakeClient(behaviour=both)
    classify(db, sites, client)
    summary = contacts_stage(db, sites, client, budget=0.0005).contacts
    assert summary.status == "stopped" and "budget" in summary.reason
    assert summary.cost_usd <= 0.0005


def test_stage_all_reads_contacts_after_classifying(db):
    add_site(db, "al.de", CODES[0], impressum="Inhaberin: Anna Alles")
    client = FakeClient(behaviour=both)
    result = contacts_stage(db, ["al.de"], client, stage="all", budget=2.0)
    assert result.classify.status == "completed"
    assert result.contacts.read == 1
    contacts = results_of(db, result.run_id)["al.de"]["contacts"]
    assert contacts["ceo_name"] == "Anna Alles"


def test_contacts_without_a_run_are_refused_and_create_nothing(db, wz):
    add_site(db, "nr.de", CODES[0], impressum="Inhaber: Max")
    with pytest.raises(ValueError, match="classify first"):
        contacts_stage(db, ["nr.de"], FakeClient(behaviour=both))
    assert wz.list_wz_runs() == []


def test_publish_applies_the_stage_contacts_to_empty_fields_only(db, wz, monkeypatch):
    from enrichment.wz_classifier import contacts as contacts_module

    monkeypatch.setattr(contacts_module, "APPLY_BATCH", 2)  # three sites, two pages
    sites = ["pa1.de", "pa2.de", "pa3.de"]
    add_site(db, "pa1.de", CODES[0], ceo="", impressum="Inhaber: Neu Name")
    add_site(db, "pa2.de", CODES[1], ceo="Alt Chef", impressum="Inhaber: Anders")
    add_site(db, "pa3.de", CODES[2], ceo="", impressum="Inhaberin: Dritte Frau")
    client = FakeClient(behaviour=both)
    run_id = classify(db, sites, client).run_id
    contacts_stage(db, sites, client)
    wz.set_wz_run_published(run_id, True)
    assert [w for w, _ in wz.get_wz_run_contacts(run_id, after="pa1.de", limit=1)] == [
        "pa2.de"]
    summary = contacts_module.apply_run_contacts(db, run_id)
    assert (summary.websites, summary.with_ceo) == (3, 3)
    cur = db.conn.cursor()
    cur.execute("SELECT website, ceo_name, email FROM companies "
                "WHERE website = ANY(%s)", (sites,))
    rows = {row[0]: row[1:] for row in cur.fetchall()}
    cur.close()
    assert rows["pa1.de"] == ("Neu Name", "info@firma.de")
    assert rows["pa2.de"][0] == "Alt Chef"
    assert rows["pa3.de"][0] == "Dritte Frau"  # on the second page


def test_a_failing_contacts_batch_writes_nothing(db):
    add_site(db, "fb1.de", CODES[0], ceo="")
    items = [("fb1.de", {"ceo_name": "Erste Person"}),
             ("fb2.de", {"ceo_name": "x" * 10_000, "plz": object()})]
    with pytest.raises(Exception):
        db.enrichment.update_companies_unified_enrichment(items)
    cur = db.conn.cursor()
    cur.execute("SELECT ceo_name FROM companies WHERE website = 'fb1.de'")
    assert cur.fetchone()[0] in ("", None)
    cur.close()
    assert db.enrichment.update_companies_unified_enrichment(items[:1]) == 1
    assert db.enrichment.update_companies_unified_enrichment([("fb1.de", {})]) == 0


CONTACTS_BATCH = ContactsSettings.build("gemini-2.5-flash-lite", "batch",
                                        CONTACTS.template)


class BothServer(FakeServer):
    """Answers judge lines with verdicts and contacts lines with contacts."""

    def complete(self, job_name: str, **kwargs) -> None:
        kwargs.setdefault("respond", lambda prompt: (
            contacts_reply(prompt) if "IMPRESSUM-AUSZUG" in prompt
            else rest_response(verdict_for(prompt))))
        super().complete(job_name, **kwargs)


def contacts_batch_stage(db, websites, client, *, until_done: bool = False,
                         budget: float = 1.0):
    options = BatchOptions(stage="contacts", budget_usd=budget,
                           contacts_mode="batch", until_done=until_done,
                           poll_interval=7, job_size=10_000)
    return batch.run_batch(db, options, SETTINGS, resources=RESOURCES,
                           client=client, policy=FAST, host="test-pc",
                           sample=sample_of(websites),
                           stop_event=RecordingEvent(),
                           contacts_settings=CONTACTS_BATCH)


def _classified(db, sites, impressums, server=None):
    for i, (site, impressum) in enumerate(zip(sites, impressums)):
        add_site(db, site, CODES[i], impressum=impressum)
    client = FakeClient(server or BothServer(), behaviour=both)
    run_id = classify(db, sites, client).run_id
    return client, run_id


def test_contacts_jobs_run_the_contacts_model_and_store_only_contacts(db, wz):
    sites = ["bj1.de", "bj2.de"]
    client, run_id = _classified(db, sites, ["Inhaber: Max Muster", ""])
    before = _verdict_snapshot(db, run_id)
    submitted = contacts_batch_stage(db, sites, client).contacts
    assert submitted.answered == 1 and [j.lines for j in submitted.jobs] == [1]
    (job_name,) = client.server.jobs
    assert client.server.jobs[job_name]["model"] == "gemini-2.5-flash-lite"
    (line,) = client.server.input_lines(job_name)
    config = line["request"]["generationConfig"]
    assert list(config["responseSchema"]["properties"]) == ["impressum"]
    assert config["maxOutputTokens"] == 512
    (job,) = wz.get_wz_batch_jobs(run_id=run_id, task="contacts")
    assert job["display_name"].startswith(f"wz-r{run_id}-c")
    assert job["prompt_sha256"] == CONTACTS.prompt_sha256
    client.server.complete(job_name)
    polled = poll(db, client)
    assert (polled.contacts_read, polled.resolved) == (1, 1)
    assert poll(db, client).contacts_read == 0  # nothing counted twice
    assert _verdict_snapshot(db, run_id) == before
    stored = results_of(db, run_id)["bj1.de"]["contacts"]
    assert (stored["ceo_name"], stored["mode"]) == ("Max Muster", "batch")
    run = run_row(db, run_id)
    (job,) = wz.get_wz_batch_jobs(run_id=run_id, task="contacts")
    assert run["contacts_cost_usd"] == pytest.approx(job["actual_usd"], abs=1e-5)
    assert run["contacts_prompt_tokens"] == 1240


def test_identical_impressums_share_one_contacts_line(db):
    sites = [f"bl{i}.de" for i in range(3)]
    client, run_id = _classified(db, sites, ["Inhaber: Erika Kette"] * 3)
    contacts_batch_stage(db, sites, client)
    (job_name,) = client.server.jobs
    assert len(client.server.input_lines(job_name)) == 1
    client.server.complete(job_name)
    assert poll(db, client).contacts_read == 3
    stored = results_of(db, run_id)
    assert {stored[s]["contacts"]["ceo_name"] for s in sites} == {"Erika Kette"}
    assert run_row(db, run_id)["contacts_prompt_tokens"] == 1240  # paid once


def test_a_cancelled_contacts_job_releases_without_an_attempt(db, wz):
    client, run_id = _classified(db, ["cc.de"], ["Inhaber: Max"])
    contacts_batch_stage(db, ["cc.de"], client)
    (job,) = wz.get_wz_batch_jobs(run_id=run_id, task="contacts")
    client.server.jobs[job["job_name"]]["state"] = "JOB_STATE_CANCELLED"
    assert poll(db, client).released == 1
    assert results_of(db, run_id)["cc.de"]["contacts"] is None
    assert wz.get_wz_contacts_queue_websites(["cc.de"], run_id) == ["cc.de"]


def test_a_missing_contacts_line_is_a_failed_read_not_a_wz_attempt(db):
    client, run_id = _classified(db, ["ml.de", "ok.de"], ["Inhaber: A", "Inhaber: B"])
    attempts = results_of(db, run_id)["ml.de"]["attempts"]
    contacts_batch_stage(db, ["ml.de", "ok.de"], client)
    (job_name,) = client.server.jobs
    keys = _keys_by_site_contacts(client.server, job_name)
    client.server.complete(job_name, drop=frozenset({keys["ml.de"]}))
    polled = poll(db, client)
    assert (polled.contacts_read, polled.contacts_failed) == (1, 1)
    row = results_of(db, run_id)["ml.de"]
    assert row["contacts"]["status"] == "error" and row["contacts"]["attempts"] == 1
    assert row["attempts"] == attempts and row["outcome"] == "coded"


def _keys_by_site_contacts(server, job_name: str) -> dict[str, str]:
    """Contacts prompts carry no site marker: map by the owner's name."""
    names = {"Inhaber: A": "ml.de", "Inhaber: B": "ok.de"}
    keys = {}
    for line in server.input_lines(job_name):
        text = line["request"]["contents"][0]["parts"][0]["text"]
        for marker, site in names.items():
            if marker in text:
                keys[site] = line["key"]
    return keys


def test_contacts_5xx_lines_go_back_and_are_counted_per_task(db, wz):
    client, run_id = _classified(db, ["fx.de"], ["Inhaber: Fünf"])
    contacts_batch_stage(db, ["fx.de"], client)
    (job_name,) = client.server.jobs
    (line,) = client.server.input_lines(job_name)
    client.server.complete(job_name, errors=frozenset({line["key"]}))
    polled = poll(db, client)
    assert (polled.released, polled.server_released) == (1, 1)
    assert wz.count_wz_server_releases(run_id, ["fx.de"], task="contacts") == {
        "fx.de": 1}
    assert wz.count_wz_server_releases(run_id, ["fx.de"]) == {}
    assert results_of(db, run_id)["fx.de"]["contacts"] is None


def test_a_contacts_job_with_many_unreadable_lines_is_held(db, wz):
    sites = [f"uh{i}.de" for i in range(6)]
    client, run_id = _classified(db, sites, [f"Inhaber: P{i}" for i in range(6)])
    contacts_batch_stage(db, sites, client)
    (job_name,) = client.server.jobs
    client.server.complete(job_name, respond=lambda prompt: rest_response("<html>"))
    polled = poll(db, client)
    assert (polled.held, polled.contacts_failed) == (1, 0)
    (job,) = wz.get_wz_batch_jobs(run_id=run_id, task="contacts")
    assert job["resolved_at"] is None and "held" in job["error"]
    forced = batch_jobs.recollect_job(db, str(job["id"]), force=True)
    assert (forced.contacts_failed, forced.resolved) == (6, 1)
    assert run_row(db, run_id)["status"] == "completed"  # the WZ status stays


def test_contacts_until_done_reads_every_site_and_leaves_the_status(db, wz):
    sites = [f"ud{i}.de" for i in range(3)]
    client, run_id = _classified(db, sites, [f"Inhaber: U{i}" for i in range(3)],
                                 server=BothServer(complete_after=1))
    status = run_row(db, run_id)["status"]
    loop = contacts_batch_stage(db, sites, client, until_done=True).contacts
    assert loop.status == "completed" and loop.contacts_read == 3
    assert run_row(db, run_id)["status"] == status
    assert wz.get_wz_contacts_queue_websites(sites, run_id) == []


def test_abandoning_a_contacts_job_leaves_the_run_alone(db, wz):
    client, run_id = _classified(db, ["ab.de"], ["Inhaber: Max"])
    status = run_row(db, run_id)["status"]
    contacts_batch_stage(db, ["ab.de"], client)
    (job,) = wz.get_wz_batch_jobs(run_id=run_id, task="contacts")
    message = batch_jobs.abandon_job(db, str(job["id"]), force=True)
    assert "1 requests are back" in message and "finished" not in message
    assert run_row(db, run_id)["status"] == status
    assert wz.get_wz_contacts_queue_websites(["ab.de"], run_id) == ["ab.de"]


def test_estimate_counts_the_contacts_reads_and_their_price(db):
    from enrichment.wz_classifier.contacts_stage import contacts_estimate

    sites = [f"es{i}.de" for i in range(3)]
    client, run_id = _classified(db, sites, ["Inhaber: E"] * 3)
    run = run_row(db, run_id)
    figures = contacts_estimate(db, run, sites, 2, CONTACTS_BATCH)
    assert (figures["pending"], figures["calls"]) == (3, 5)
    assert figures["per_call_usd"] == pytest.approx(0.0000845, abs=2e-6)
    assert figures["worst_usd"] > figures["expected_usd"] > 0
    contacts_stage(db, sites, client)
    assert contacts_estimate(db, run, sites, 0, CONTACTS_BATCH)["pending"] == 0


def test_the_report_shows_the_contacts_section(db):
    client, run_id = _classified(db, ["rp.de"], ["Inhaber: Max Muster"])
    plain = report.format_report(report.build_report(db, run_id,
                                                     sample_of(["rp.de"])))
    assert "contacts (Impressum" not in plain
    contacts_stage(db, ["rp.de"], client)
    text = report.format_report(report.build_report(db, run_id,
                                                    sample_of(["rp.de"])))
    assert "contacts (Impressum, separate call)" in text
    assert "CEO accepted 1" in text and "gemini-2.5-flash-lite" in text


def test_contacts_and_their_counters_travel_with_an_export(db, wz, target_database,
                                                          tmp_path):
    client, run_id = _classified(db, ["ex.de"], ["Inhaber: Max Muster"])
    contacts_stage(db, ["ex.de"], client)
    path = tmp_path / "contacts.sql"
    export.export_run(db, run_id, path)
    target = _fresh(target_database, wz=False)
    try:
        _apply_with_psycopg2(target_database, path)
        key = run_row(db, run_id)["config_key"]
        moved = next(r for r in WzStore(target).list_wz_runs() if r["config_key"] == key)
        assert moved["contacts_prompt_tokens"] == 1240
        assert WzStore(target).get_wz_run_contacts(moved["id"]) == wz.get_wz_run_contacts(
            run_id)
    finally:
        target.disconnect()


def test_stores_happen_on_the_main_thread(db, monkeypatch):
    sites = [f"t{i}.de" for i in range(10)]
    for i, site in enumerate(sites):
        add_site(db, site, CODES[i % len(CODES)], status="ok")
        cur = db.conn.cursor()
        cur.execute("DELETE FROM site_crawl_cache WHERE website = %s", (site,))
        db.conn.commit()
        cur.close()
    threads = []
    original = db.site_crawl.upsert_site_crawl

    def recorder(*args, **kwargs):
        threads.append(threading.current_thread())
        return original(*args, **kwargs)

    db.site_crawl.upsert_site_crawl = recorder
    stored = []
    for name in ("store_wz_results", "add_wz_run_usage"):
        unbound = getattr(WzStore, name)

        def store_recorder(store, *args, _unbound=unbound, **kwargs):
            stored.append(threading.current_thread())
            return _unbound(store, *args, **kwargs)

        monkeypatch.setattr(WzStore, name, store_recorder)
    crawled = []

    def fake_crawl(website, config):
        crawled.append(threading.current_thread())
        text = f"Neu gecrawlt. WZCODE={CODES[1]} SITE={website}"
        return CompactSiteDoc(website=website, assembled_text=text, status="ok",
                              content_hash=content_hash(text), language="de")

    options = BatchOptions(stage="all", workers=4, crawl_workers=16, budget_usd=5.0)
    result = batch.run_batch(db, options, SETTINGS, resources=RESOURCES,
                             client=FakeClient(), crawl_fn=fake_crawl, policy=FAST,
                             sample=sample_of(sites))
    assert result.crawl.crawled == 10 and result.classify.judged == 10
    assert threads and all(t is threading.main_thread() for t in threads)
    assert stored and all(t is threading.main_thread() for t in stored)
    assert all(t is not threading.main_thread() for t in crawled)


def test_the_crawl_never_runs_more_than_eight_fetches_at_once(db):
    sites = [f"c{i}.de" for i in range(40)]
    lock = threading.Lock()
    state = {"active": 0, "max": 0}

    def slow_crawl(website, config):
        with lock:
            state["active"] += 1
            state["max"] = max(state["max"], state["active"])
        time.sleep(0.02)
        with lock:
            state["active"] -= 1
        return CompactSiteDoc(website=website, status="dead",
                              content_hash=content_hash(""))

    summary = batch.crawl_stage(db, sites, workers=16, crawl_fn=slow_crawl)
    assert summary.crawled == 40 and summary.statuses["dead"] == 40
    assert 1 < state["max"] <= 8


def _network_dead(website: str) -> CompactSiteDoc:
    return CompactSiteDoc(website=website, status="dead",
                          fetch_method="http:connection",
                          content_hash=content_hash(""))


def _alive(website: str) -> CompactSiteDoc:
    text = f"Bäckerei. WZCODE={CODES[0]} SITE={website}"
    return CompactSiteDoc(website=website, assembled_text=text, status="ok",
                          content_hash=content_hash(text), language="de")


def test_the_crawl_stops_when_the_network_drops_and_records_nothing_dead(db, wz):
    sites = [f"nw{i:02d}.de" for i in range(60)]
    outage_from = 10

    def crawl(website, config):
        return (_alive(website) if int(website[2:4]) < outage_from
                else _network_dead(website))

    summary = batch.crawl_stage(db, sites, workers=1, crawl_fn=crawl)
    assert summary.stopped and "network" in summary.reason
    assert summary.stored == outage_from
    assert summary.not_recorded >= int(batch.CRAWL_WINDOW * batch.CRAWL_TRIP_SHARE)
    overview = wz.get_wz_site_overview(sites)
    assert {w for w, row in overview.items() if row["crawl_status"]} == set(
        sites[:outage_from])
    # The connection is back: a later run crawls the sites it never recorded.
    later = batch.crawl_stage(db, sites, workers=1, crawl_fn=lambda w, c: _alive(w))
    assert later.cached == outage_from and later.stored == len(sites) - outage_from


def test_a_short_network_drop_records_nothing_dead(db, wz):
    """5 sites in a row fail, then the connection is back: crawled again."""
    sites = [f"sd{i:02d}.de" for i in range(30)]
    dropped = {f"sd{i:02d}.de" for i in range(10, 15)}
    seen: list[str] = []

    def crawl(website, config):
        first_time = website not in seen
        seen.append(website)
        return (_network_dead(website) if website in dropped and first_time
                else _alive(website))

    summary = batch.crawl_stage(db, sites, workers=1, crawl_fn=crawl)
    assert not summary.stopped and summary.requeued == 5
    assert summary.stored == 30 and "dead" not in summary.statuses
    assert summary.crawled == 30
    overview = wz.get_wz_site_overview(sites)
    assert all(overview[site]["crawl_status"] == "ok" for site in dropped)


def test_a_site_that_fails_again_after_a_drop_is_recorded_dead(db):
    sites = [f"sa{i:02d}.de" for i in range(20)]
    dropped = {f"sa{i:02d}.de" for i in range(5, 9)}

    def crawl(website, config):
        return (_network_dead(website) if website in dropped or website == "sa05.de"
                else _alive(website))

    summary = batch.crawl_stage(db, sites, workers=1, crawl_fn=crawl)
    # Requeued once; failing again with the connection working, they are dead.
    assert summary.requeued == 4 and summary.statuses["dead"] == 4
    assert summary.stored == 20 and summary.not_recorded == 0


def test_a_drop_at_the_end_of_the_crawl_leaves_those_sites_uncrawled(db):
    sites = [f"se{i:02d}.de" for i in range(20)]

    def crawl(website, config):
        return _network_dead(website) if int(website[2:4]) >= 16 else _alive(website)

    summary = batch.crawl_stage(db, sites, workers=1, crawl_fn=crawl)
    assert not summary.stopped
    assert (summary.stored, summary.not_recorded) == (16, 4)
    assert len(db.site_crawl.filter_uncrawled_websites(sites)) == 4


def test_genuinely_dead_sites_between_live_ones_are_recorded(db):
    sites = [f"gd{i:02d}.de" for i in range(30)]

    def crawl(website, config):
        return _network_dead(website) if int(website[2:4]) % 3 == 0 else _alive(website)

    summary = batch.crawl_stage(db, sites, workers=1, crawl_fn=crawl)
    assert not summary.stopped and summary.not_recorded == 0
    assert summary.stored == 30 and summary.statuses["dead"] == 10


# =========================================================================
# Report and CSV
# =========================================================================

def test_report_csv_opens_in_german_excel(db, tmp_path):
    add_site(db, "umlaut.de", CODES[5], name="Bäckerei Größe & Söhne")
    add_site(db, "formel.de", CODES[6])
    add_site(db, "tot.de", CODES[0], status="dead")
    evidence = {"umlaut.de": "Frische Brötchen aus Köln-Mülheim, täglich",
                "formel.de": "=HYPERLINK(\"http://evil\")"}

    def behaviour(prompt, number):
        return rest_response(verdict_for(prompt, evidence=evidence[site_of(prompt)]))

    websites = ["umlaut.de", "formel.de", "tot.de"]
    result = classify(db, websites, FakeClient(behaviour=behaviour))
    built = report.build_report(db, result.run_id, sample_of(websites))
    text = report.format_report(built)
    assert "coded" in text and "per scope part" in text
    # The projection prices the judge's tokens, not the run's embedding bill.
    run = report.find_run(db, result.run_id)
    judged = run["sites_coded"] + run["sites_refused"]
    per_doc = report._projected_usd_per_doc(run, judged)
    judge = JudgeSettings.from_run(run).cost_usd(batch.TokenUsage(
        prompt=run["prompt_tokens"], output=run["output_tokens"],
        thinking=run["thinking_tokens"], cached=run.get("cached_tokens") or 0))
    assert per_doc == pytest.approx(judge / judged + batch.PILOT_EMBED_USD_PER_DOC)
    assert per_doc == report._projected_usd_per_doc(
        {**run, "cost_usd": run["cost_usd"] + 5.0}, judged)
    assert f"${per_doc * 7_900:,.2f} (${per_doc:.5f} per document" in text
    path = tmp_path / "pilot.csv"
    assert report.write_csv(built, path) == 3
    raw = path.read_bytes()
    assert raw.startswith(b"\xef\xbb\xbf")
    rows = list(csv.reader(raw.decode("utf-8-sig").splitlines(), delimiter=";"))
    assert tuple(rows[0]) == report.CSV_COLUMNS
    by_site = {row[0]: dict(zip(rows[0], row)) for row in rows[1:]}
    assert by_site["umlaut.de"]["companies"] == "Bäckerei Größe & Söhne"
    assert by_site["umlaut.de"]["evidence"] == evidence["umlaut.de"]
    assert by_site["umlaut.de"]["primary_title"] == report.title_of(CODES[5])
    assert "," in by_site["umlaut.de"]["confidence"]
    assert by_site["formel.de"]["evidence"].startswith("'=")
    assert by_site["tot.de"]["crawl_status"] == "dead"
    assert by_site["tot.de"]["outcome"] == ""


def test_report_redraws_the_runs_sample_from_its_notes(db):
    for i in range(6):
        add_site(db, f"n{i}.de", CODES[i])
    client = FakeClient()
    options = BatchOptions(stage="classify", sample=4, seed=99, budget_usd=5.0)
    result = batch.run_batch(db, options, SETTINGS, resources=RESOURCES,
                             client=client, policy=FAST)
    built = report.build_report(db, result.run_id)
    assert [row["website"] for row in built["rows"]] == list(result.sample.websites)
    assert "notes" in built["covers"] and "digest verified" in built["covers"]
    assert built["warning"] is None
    note = report.last_sample_spec(run_row(db, result.run_id)["notes"])
    assert (note["count"], note["digest"]) == (4, result.sample.digest())


def test_an_odd_sample_at_equal_weights_reports_the_sites_it_drew(db):
    """The canary: 5 sites at 50/50 drew verbaende 3 / osm 2, the report 2 / 3."""
    for i in range(6):
        add_site(db, f"vb{i}.de", CODES[i], source="verbaende Leads")
        add_site(db, f"om{i}.de", CODES[i + 6])
    # The weights are given osm first; the notes store them sorted.
    options = BatchOptions(stage="classify", sample=5, seed=20261003,
                           part_weights="osm_contact=0.5,verbaende=0.5",
                           budget_usd=5.0)
    result = batch.run_batch(db, options, SETTINGS, resources=RESOURCES,
                             client=FakeClient(), policy=FAST, host="test-pc")
    assert dict(result.sample.allocation) == {"verbaende": 3, "osm_contact": 2}
    built = report.build_report(db, result.run_id)
    assert built["warning"] is None and "digest verified" in built["covers"]
    assert [row["website"] for row in built["rows"]] == list(result.sample.websites)
    assert built["outside"] == 0


def _drop_digests(db, run_id: int) -> None:
    """Rewrite a run's notes as the code before sample digests wrote them."""
    notes = run_row(db, run_id)["notes"]
    legacy = "\n".join(
        json.dumps({key: value for key, value in json.loads(line).items()
                    if key not in ("digest", "count")}, sort_keys=True)
        for line in notes.splitlines())
    cur = db.conn.cursor()
    cur.execute("UPDATE wz_runs SET notes = %s WHERE id = %s", (legacy, run_id))
    db.conn.commit()
    cur.close()


def test_report_warns_when_a_redraw_is_not_the_runs_sample(db):
    for i in range(6):
        add_site(db, f"dg{i}.de", CODES[i])
    options = BatchOptions(stage="classify", sample=3, seed=7, budget_usd=5.0)
    result = batch.run_batch(db, options, SETTINGS, resources=RESOURCES,
                             client=FakeClient(), policy=FAST, host="test-pc")
    drawn = set(result.sample.websites)
    # Companies join the scope after the run, and some rank into a redraw.
    for i in range(6, 40):
        add_site(db, f"dg{i}.de", CODES[i % 12])
    spec = report.last_sample_spec(run_row(db, result.run_id)["notes"])
    assert set(report.redraw_sample(db, spec).websites) != drawn
    built = report.build_report(db, result.run_id)
    assert "digests differ" in built["warning"] and built["sample"] is None
    assert {row["website"] for row in built["rows"]} == drawn
    assert "WARNING: the sample drawn again" in report.format_report(built)


def test_report_checks_notes_without_a_digest_against_what_the_run_did(db):
    for i in range(6):
        add_site(db, f"lg{i}.de", CODES[i])
    options = BatchOptions(stage="classify", sample=3, seed=7, budget_usd=5.0)
    result = batch.run_batch(db, options, SETTINGS, resources=RESOURCES,
                             client=FakeClient(), policy=FAST, host="test-pc")
    _drop_digests(db, result.run_id)
    built = report.build_report(db, result.run_id)
    assert built["warning"] is None and "digest" not in built["covers"]
    assert [row["website"] for row in built["rows"]] == list(result.sample.websites)
    for i in range(6, 40):
        add_site(db, f"lg{i}.de", CODES[i % 12])
    built = report.build_report(db, result.run_id)
    assert "predate sample digests" in built["warning"]
    assert {row["website"] for row in built["rows"]} == set(result.sample.websites)


def test_a_batch_runs_report_covers_websites_still_in_flight(db):
    """Websites submitted but not answered yet are part of what the run did."""
    sites = [f"fl{i}.de" for i in range(3)]
    for i, site in enumerate(sites):
        add_site(db, site, CODES[i])
    result = submit(db, sites, FakeClient())
    assert report.run_websites(db, result.run_id, {}) == set(sites)


def test_compare_and_show(db):
    for i in range(3):
        add_site(db, f"cmp{i}.de", CODES[i])
    websites = [f"cmp{i}.de" for i in range(3)]
    first = classify(db, websites, FakeClient())
    flip = FakeClient(behaviour=lambda prompt, n: rest_response(json.dumps({
        "primary_code": CANDIDATE_LINE.findall(prompt)[1] if "cmp0" in prompt
        else re.search(r"WZCODE=(\S+)", prompt).group(1),
        "primary_confidence": "mittel", "primary_evidence": "Text", "reasoning": "R",
        "secondary_codes": [], "language_mismatch": False})))
    second = classify(db, websites, flip, settings=replace(SETTINGS, variant="b"))
    comparison = report.compare_runs(db, first.run_id, second.run_id)
    assert (comparison["compared"], comparison["identical"]) == (3, 2)
    assert "2/3" in report.format_compare(comparison)
    shown = report.format_show(db, "cmp1.de")
    assert CODES[1] in shown and "evidence" in shown and SETTINGS.model in shown


# =========================================================================
# Export
# =========================================================================

def _snapshot(db, config_key: str) -> dict:
    """A run's rows as comparable values, independent of the run id."""
    run = next(r for r in WzStore(db).list_wz_runs() if r["config_key"] == config_key)
    run_values = {k: v for k, v in run.items() if k not in ("id", "current_sites")}
    results = {}
    for row in WzStore(db).get_wz_results(run_id=run["id"]):
        if row["outcome"] == "error":
            continue
        results[row["website"]] = {k: v for k, v in row.items()
                                   if k not in ("run_id", "is_current")}
    cur = db.conn.cursor()
    cur.execute("SELECT website FROM wz_site_current WHERE run_id = %s ORDER BY 1",
                (run["id"],))
    current = [r[0] for r in cur.fetchall()]
    cur.execute("SELECT website, final_url, compact_doc, content_hash, signal_score, "
                "fetch_method, status, fetched_at FROM site_crawl_cache ORDER BY 1")
    crawls = cur.fetchall()
    db.conn.rollback()
    cur.close()
    return {"run": run_values, "results": results, "current": current,
            "crawls": crawls}


def _apply_with_psql(params: dict, path: Path) -> None:
    psql = shutil.which("psql")
    env = {**os.environ, "PGPASSWORD": params.get("password") or ""}
    done = subprocess.run(
        [psql, "-X", "-q", "-v", "ON_ERROR_STOP=1", "-h", params["host"], "-p",
         str(params["port"]), "-U", params["user"], "-d", params["dbname"], "-f",
         str(path)], env=env, capture_output=True, text=True, timeout=120)
    assert done.returncode == 0, done.stderr


def _apply_with_psycopg2(params: dict, path: Path) -> None:
    conn = psycopg2.connect(**params)
    conn.autocommit = True
    try:
        conn.cursor().execute(path.read_text(encoding="utf-8"))
    finally:
        conn.close()


@pytest.mark.parametrize("apply", ["psql", "psycopg2"])
def test_export_round_trip_to_another_database(db, wz, target_database, tmp_path, apply):
    if apply == "psql" and shutil.which("psql") is None:
        pytest.skip("psql is not on PATH")
    tricky = "O'Brien \\ 100% :name \"quoted\" Ä ö ü ß\nzweite Zeile"
    add_site(db, "ex1.de", CODES[0], extra="ZWEITCODE")
    add_site(db, "ex2.de", CODES[1])
    add_site(db, "ex3.de", CODES[2])

    def behaviour(prompt, number):
        if "SITE=ex3.de" in prompt:
            return rest_response(json.dumps({
                "primary_code": "KEINER", "primary_confidence": "niedrig",
                "primary_evidence": "", "reasoning": tricky, "secondary_codes": [],
                "language_mismatch": False}))
        return rest_response(verdict_for(prompt, evidence=tricky))

    result = classify(db, ["ex1.de", "ex2.de", "ex3.de"],
                      FakeClient(behaviour=behaviour))
    wz.set_wz_run_published(result.run_id, True)
    key = run_row(db, result.run_id)["config_key"]
    path = tmp_path / "run.sql"
    counts = export.export_run(db, result.run_id, path, with_crawl_cache=True)
    assert counts == {"results": 3, "codes": 3, "crawls": 3}
    assert not path.read_bytes().startswith(b"\xef\xbb\xbf")

    target = _fresh(target_database, wz=False)  # the script creates the WZ tables
    try:
        # Make run ids differ between the two databases.
        create(target.conn, "WZ_DDL")
        WzStore(target).get_or_create_wz_run("other-config", {
            "classifier_version": "x", "wz_version": WZ_VERSION,
            "judge_model": "gemini-2.5-flash-lite", "top_k": 5,
            "prompt_sha256": "p", "embedding_space_key": "s", "index_sha256": "i"})
        applier = _apply_with_psql if apply == "psql" else _apply_with_psycopg2
        applier(target_database, path)
        expected = _snapshot(db, key)
        assert _snapshot(target, key) == expected
        target_run = next(r for r in WzStore(target).list_wz_runs() if r["config_key"] == key)
        assert target_run["id"] != result.run_id
        assert WzStore(target).get_wz_results(websites=["ex1.de"])[0]["evidence"] == tricky
        applier(target_database, path)  # idempotent
        assert _snapshot(target, key) == expected
    finally:
        target.disconnect()


def test_applying_an_export_again_keeps_a_run_the_target_unpublished(
        db, wz, target_database, tmp_path):
    for i in range(2):
        add_site(db, f"up{i}.de", CODES[i])
    result = classify(db, ["up0.de", "up1.de"], FakeClient())
    wz.set_wz_run_published(result.run_id, True)
    key = run_row(db, result.run_id)["config_key"]
    path = tmp_path / "run.sql"
    export.export_run(db, result.run_id, path)
    target = _fresh(target_database, wz=False)
    try:
        _apply_with_psycopg2(target_database, path)
        target_run = next(r for r in WzStore(target).list_wz_runs() if r["config_key"] == key)
        assert target_run["published"] and target_run["current_sites"] == 2
        WzStore(target).set_wz_run_published(target_run["id"], False)
        _apply_with_psycopg2(target_database, path)
        again = next(r for r in WzStore(target).list_wz_runs() if r["config_key"] == key)
        assert not again["published"] and again["current_sites"] == 0
        assert len(WzStore(target).get_wz_results(run_id=again["id"])) == 2
    finally:
        target.disconnect()
    assert "published flag is" in path.read_text(encoding="utf-8")


def test_export_creates_the_schema_on_an_empty_database(db, target_database, tmp_path):
    add_site(db, "only.de", CODES[3])
    result = classify(db, ["only.de"], FakeClient())
    path = tmp_path / "run.sql"
    export.export_run(db, result.run_id, path)
    target = _fresh(target_database, wz=False)
    try:
        assert not WzStore(target).wz_tables_exist()
        _apply_with_psycopg2(target_database, path)
        assert WzStore(target).wz_tables_exist()
        assert [r["website"] for r in WzStore(target).get_wz_results(websites=["only.de"])] \
            == ["only.de"]
    finally:
        target.disconnect()


# =========================================================================
# Gemini Batch API mode
# =========================================================================

@pytest.fixture(autouse=True)
def results_in_tmp(tmp_path, monkeypatch):
    """Downloaded batch results go to a temporary folder, not the app dir."""
    folder = tmp_path / "wz_batch_results"
    monkeypatch.setattr(batch_jobs, "default_results_dir", lambda: folder)
    return folder


def submit(db, websites, client, *, budget: float = 50.0, job_size: int = 10_000,
           settings: JudgeSettings = BATCH_SETTINGS,
           max_enqueued_tokens: int | None = batch.DEFAULT_MAX_ENQUEUED_TOKENS,
           until_done: bool = False, stop_event=None, interval: float = 5.0):
    options = BatchOptions(stage="classify", budget_usd=budget, job_size=job_size,
                           max_enqueued_tokens=max_enqueued_tokens,
                           until_done=until_done, poll_interval=interval)
    return batch.run_batch(db, options, settings, resources=RESOURCES, client=client,
                           policy=FAST, host="test-pc", sample=sample_of(websites),
                           stop_event=stop_event or RecordingEvent())


def poll(db, client):
    return batch_jobs.poll_jobs(db, client)


def _uploaded_lines(server: FakeServer) -> list[dict]:
    return [json.loads(line) for _, data in server.uploads
            for line in data.decode("utf-8").splitlines() if line.strip()]


def test_both_modes_send_the_document_without_its_whitespace_runs(db):
    """The pilot's looping answers copied tab runs; no request carries one."""
    body = (f"Elektroinstallation\t\t\t\tin Köln.  \n\n\n\n\t\t\n"
            f"WZCODE={CODES[0]} SITE=ws.de   ")
    add_site(db, "ws.de", CODES[0], text=body)
    interactive = FakeClient()
    classify(db, ["ws.de"], interactive)
    batch_client = FakeClient()
    submit(db, ["ws.de"], batch_client)
    (line,) = _uploaded_lines(batch_client.server)
    sent = [interactive.models.prompts[0],
            line["request"]["contents"][0]["parts"][0]["text"]]
    clean = f"Elektroinstallation in Köln.\n\nWZCODE={CODES[0]} SITE=ws.de"
    for prompt in sent:
        assert clean in prompt and "\t" not in prompt


def test_a_batch_line_is_the_interactive_request(db):
    """The JSONL request equals, byte for byte, what generate_content sends."""
    import httpx
    from google import genai
    from google.genai import types

    sites = ["eq1.de", "eq2.de"]
    add_site(db, "eq1.de", CODES[0], extra="ZWEITCODE")
    add_site(db, "eq2.de", CODES[1])
    captured: dict[str, dict] = {}

    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        prompt = body["contents"][0]["parts"][0]["text"]
        captured[site_of(prompt)] = body
        return httpx.Response(200, json=rest_response(verdict_for(prompt)))

    real = genai.Client(api_key="test-key", http_options=types.HttpOptions(
        httpx_client=httpx.Client(transport=httpx.MockTransport(handler))))
    fake = FakeClient()
    embedder = GeminiEmbedder("", RESOURCES.embedding_config, client=fake)
    classify(db, sites, real, embedder=embedder)
    assert set(captured) == set(sites)

    result = submit(db, sites, fake)
    lines = _uploaded_lines(fake.server)
    assert len(lines) == 2 and result.submit.ok
    for line in lines:
        site = site_of(line["request"]["contents"][0]["parts"][0]["text"])
        assert line["key"] == hashlib.sha1(site.encode("utf-8")).hexdigest()[:16]
        assert line["request"] == captured[site]
        config = line["request"]["generationConfig"]
        assert config["responseMimeType"] == "application/json"
        assert config["thinkingConfig"] == {"thinking_level": "MINIMAL"}
        # Gemini 3 takes no temperature: none is sent.
        assert "temperature" not in config and config["maxOutputTokens"] == 4096
        assert config["responseSchema"]["properties"]["primary_code"]["enum"][-1] \
            == "KEINER"


def test_batch_results_map_back_by_key_in_any_order(db, wz):
    sites = [f"key{i}.de" for i in range(7)]
    for i, site in enumerate(sites):
        add_site(db, site, CODES[i])
    client = FakeClient()
    result = submit(db, sites, client)
    assert run_row(db, result.run_id)["status"] == "running"
    (job_name,) = client.server.jobs
    client.server.complete(job_name, seed=3)
    summary = poll(db, client)
    assert (summary.coded, summary.resolved) == (7, 1)
    stored = results_of(db, result.run_id)
    for i, site in enumerate(sites):
        assert stored[site]["codes"][0]["code"] == CODES[i]
    run = run_row(db, result.run_id)
    assert (run["status"], run["sites_coded"]) == ("completed", 7)
    job = wz.get_wz_batch_jobs(run_id=result.run_id)[0]
    assert job["state"] == "JOB_STATE_SUCCEEDED" and job["resolved_at"] is not None
    # Batch price: half the list price for input and output (stored with
    # five decimals, rounded once per stored batch).
    assert job["actual_usd"] == pytest.approx(7 * (5000 * 0.15 + 300 * 1.25) / 1e6,
                                              abs=1e-5)
    assert (job["prompt_tokens"], job["output_tokens"]) == (7 * 5000, 7 * 300)
    # The run also carries the (interactive) embedding cost.
    assert run["cost_usd"] >= job["actual_usd"]


def _keys_by_site(server: FakeServer, job_name: str) -> dict[str, str]:
    return {site_of(line["request"]["contents"][0]["parts"][0]["text"]): line["key"]
            for line in server.input_lines(job_name)}


def test_batch_line_errors_go_back_to_the_queue(db, wz):
    # 12 lines: one missing line is 8 %, under the 10 % hold threshold.
    sites = [f"pe{i}.de" for i in range(12)]
    for i, site in enumerate(sites):
        add_site(db, site, CODES[i])
    client = FakeClient()
    result = submit(db, sites, client)
    (job_name,) = client.server.jobs
    keys = _keys_by_site(client.server, job_name)
    # A 4xx line error is about the request: an error result, attempts + 1.
    client.server.complete(job_name,
                           errors=frozenset({keys["pe1.de"], keys["pe3.de"]}),
                           drop=frozenset({keys["pe4.de"]}), error_code=400)
    summary = poll(db, client)
    assert (summary.coded, summary.errors, summary.held) == (9, 3, 0)
    stored = results_of(db, result.run_id)
    assert stored["pe1.de"]["outcome"] == "error"
    assert "INVALID_ARGUMENT" in stored["pe1.de"]["error"]
    assert "missing" in stored["pe4.de"]["error"]
    assert stored["pe1.de"]["attempts"] == 1
    queue = [d["website"] for d in wz.get_wz_docs_to_classify(sites, result.run_id)]
    assert sorted(queue) == ["pe1.de", "pe3.de", "pe4.de"]


def test_polling_twice_never_stores_or_counts_twice(db, wz, monkeypatch):
    sites = [f"id{i}.de" for i in range(6)]
    for i, site in enumerate(sites):
        add_site(db, site, CODES[i])
    client = FakeClient()
    result = submit(db, sites, client)
    (job_name,) = client.server.jobs
    client.server.complete(job_name)
    # Crash half way: the second store batch fails.
    monkeypatch.setattr(batch_jobs, "STORE_BATCH", 2)
    original = wz.store_wz_batch_results
    calls = []

    def flaky(*args, **kwargs):
        calls.append(1)
        if len(calls) == 2:
            raise RuntimeError("power cut")
        return original(*args, **kwargs)

    unpatched = WzStore.store_wz_batch_results
    monkeypatch.setattr(WzStore, "store_wz_batch_results",
                        lambda _store, *args, **kwargs: flaky(*args, **kwargs))
    with pytest.raises(RuntimeError):
        poll(db, client)
    assert len(results_of(db, result.run_id)) == 2
    monkeypatch.setattr(WzStore, "store_wz_batch_results", unpatched)
    poll(db, client)
    run = run_row(db, result.run_id)
    assert (run["sites_coded"], run["prompt_tokens"]) == (6, 6 * 5000)
    third = poll(db, client)
    assert (third.jobs, third.coded) == (0, 0)
    assert run_row(db, result.run_id)["sites_coded"] == 6
    assert len(results_of(db, result.run_id)) == 6


def test_a_large_queue_is_split_into_jobs(db, wz):
    sites = [f"sp{i}.de" for i in range(7)]
    for i, site in enumerate(sites):
        add_site(db, site, CODES[i])
    client = FakeClient()
    result = submit(db, sites, client, job_size=3)
    assert [job.lines for job in result.submit.jobs] == [3, 3, 1]
    assert len(client.server.jobs) == 3
    assert [job["request_count"] for job in wz.get_wz_batch_jobs()] == [3, 3, 1]
    assert len(wz.get_wz_open_batch_websites(result.run_id)) == 7


def test_a_job_whose_worst_case_exceeds_the_budget_is_not_submitted(db, wz):
    for i in range(4):
        add_site(db, f"bu{i}.de", CODES[i])
    client = FakeClient()
    result = submit(db, [f"bu{i}.de" for i in range(4)], client, budget=0.01)
    assert result.submit.refused and not result.submit.jobs
    assert client.server.uploads == [] and client.server.jobs == {}
    assert run_row(db, result.run_id)["status"] == "stopped"
    assert wz.get_wz_open_batch_websites(result.run_id) == {}
    assert len(wz.get_wz_docs_to_classify([f"bu{i}.de" for i in range(4)],
                                          result.run_id)) == 4


def test_job_state_survives_a_restart(db, source_database):
    sites = [f"rs{i}.de" for i in range(3)]
    for i, site in enumerate(sites):
        add_site(db, site, CODES[i])
    server = FakeServer()
    result = submit(db, sites, FakeClient(server))
    db.disconnect()  # the PC restarts
    restarted = Database({**source_database, "client_encoding": "UTF8"})
    assert restarted.connect(quiet=True)
    try:
        (job_name,) = server.jobs
        server.complete(job_name)
        summary = poll(restarted, FakeClient(server))
        assert summary.coded == 3
        assert run_row(restarted, result.run_id)["status"] == "completed"
    finally:
        restarted.disconnect()
        assert db.connect(quiet=True)


def test_an_expired_job_puts_its_documents_back_in_the_queue(db, wz):
    sites = [f"ex{i}.de" for i in range(3)]
    for i, site in enumerate(sites):
        add_site(db, site, CODES[i])
    client = FakeClient()
    result = submit(db, sites, client)
    (job_name,) = client.server.jobs
    client.server.jobs[job_name]["state"] = "JOB_STATE_EXPIRED"
    summary = poll(db, client)
    assert summary.errors == 3
    assert run_row(db, result.run_id)["status"] == "failed"
    assert all(row["outcome"] == "error" and row["attempts"] == 1
               for row in results_of(db, result.run_id).values())
    assert len(wz.get_wz_docs_to_classify(sites, result.run_id)) == 3
    again = submit(db, sites, client)
    assert again.run_id == result.run_id and len(again.submit.jobs) == 1
    assert again.submit.jobs[0].websites == 3


def test_a_cancelled_job_releases_its_documents_without_an_attempt(db, wz):
    sites = [f"ca{i}.de" for i in range(2)]
    for i, site in enumerate(sites):
        add_site(db, site, CODES[i])
    client = FakeClient()
    result = submit(db, sites, client)
    job = wz.get_wz_batch_jobs()[0]
    assert "cancel requested" in batch_jobs.cancel_job(db, client, str(job["id"]))
    client.server.jobs[job["job_name"]]["state"] = "JOB_STATE_CANCELLED"
    summary = poll(db, client)
    assert summary.released == 2
    assert results_of(db, result.run_id) == {}
    assert wz.get_wz_open_batch_websites(result.run_id) == {}
    assert run_row(db, result.run_id)["status"] == "stopped"


def test_an_orphaned_job_is_found_by_its_display_name_or_released(db, wz):
    for i in range(2):
        add_site(db, f"or{i}.de", CODES[i])
    run_id, _ = wz.get_or_create_wz_run("orphan-config", RunIdentity.of(
        BATCH_SETTINGS, RESOURCES).run_fields())
    rows = [{"website": f"or{i}.de", "request_key": f"k{i}", "is_primary": True,
             "content_hash": "h", "language": "de", "score_margin": 0.1,
             "candidates": [(CODES[0], 0.9), (CODES[1], 0.5)]} for i in range(2)]
    found = wz.create_wz_batch_job(run_id, "wz-found", rows[:1])
    wz.create_wz_batch_job(run_id, "wz-lost", rows[1:])
    wz.update_wz_batch_job(found, {"state": "uploaded", "input_file": "files/x"})
    cur = db.conn.cursor()
    cur.execute("UPDATE wz_batch_jobs SET created_at = NOW() - interval '2 hours'")
    db.conn.commit()
    cur.close()
    client = FakeClient()
    client.server.jobs["batches/remote-1"] = {"src": "files/x", "model": "m",
                                              "display_name": "wz-found",
                                              "state": "JOB_STATE_RUNNING"}
    summary = poll(db, client)
    jobs = {job["display_name"]: job for job in wz.get_wz_batch_jobs()}
    assert jobs["wz-found"]["job_name"] == "batches/remote-1"
    assert jobs["wz-lost"]["state"] == "abandoned" and jobs["wz-lost"]["resolved_at"]
    assert summary.released == 1


def test_a_truncated_listing_never_releases_an_orphan(db, wz, monkeypatch):
    """Not found among the first MAX_LISTED_JOBS proves nothing."""
    monkeypatch.setattr(batch_jobs, "MAX_LISTED_JOBS", 250)
    add_site(db, "tr.de", CODES[0])
    run_id, _ = wz.get_or_create_wz_run("truncated-config", RunIdentity.of(
        BATCH_SETTINGS, RESOURCES).run_fields())
    row = {"website": "tr.de", "request_key": "k0", "is_primary": True,
           "content_hash": "h", "language": "de", "score_margin": 0.1,
           "candidates": [(CODES[0], 0.9), (CODES[1], 0.5)]}
    job_id = wz.create_wz_batch_job(run_id, "wz-hidden", [row])
    wz.update_wz_batch_job(job_id, {"state": "uploaded", "input_file": "files/x"})
    cur = db.conn.cursor()
    cur.execute("UPDATE wz_batch_jobs SET created_at = NOW() - interval '2 hours'")
    db.conn.commit()
    cur.close()
    client = FakeClient()
    for i in range(1_000):
        client.server.jobs[f"batches/other-{i}"] = {
            "src": "files/y", "model": "m", "display_name": f"other-{i}",
            "state": "JOB_STATE_SUCCEEDED"}
    summary = poll(db, client)
    (job,) = wz.get_wz_batch_jobs(run_id=run_id)
    assert job["resolved_at"] is None and summary.released == 0
    assert client.server.pages_listed == 3  # stopped at 250, not all 10 pages
    assert wz.get_wz_open_batch_websites(run_id) == {"tr.de": "h"}
    # A complete listing that does not show it does prove it.
    for i in range(100, 1_000):
        del client.server.jobs[f"batches/other-{i}"]
    assert poll(db, client).released == 1
    assert wz.get_wz_open_batch_websites(run_id) == {}


def _create_then_lose_the_answer(client, error):
    """batches.create that creates the job, then fails like *error*."""
    real_create = client.batches.create

    def create(*, model, src, config=None):
        real_create(model=model, src=src, config=config)
        raise error

    return create


def test_a_job_whose_creation_answer_was_lost_is_never_released_on_a_guess(
        db, wz, monkeypatch):
    """create() timed out or got a 5xx after the job existed: no double pay."""
    import httpx
    from google.genai import errors
    from datetime import timedelta as _td

    sites = [f"lo{i}.de" for i in range(3)]
    for i, site in enumerate(sites):
        add_site(db, site, CODES[i])
    client = FakeClient()
    overloaded = errors.ServerError(503, {"error": {"code": 503, "message": "x",
                                                    "status": "UNAVAILABLE"}})
    monkeypatch.setattr(client.batches, "create",
                        _create_then_lose_the_answer(client, overloaded))
    result = submit(db, sites, client)
    (job,) = result.submit.jobs
    assert job.state == batch_jobs.UPLOADED and "503" in job.error
    assert len(wz.get_wz_open_batch_websites(result.run_id)) == 3
    assert run_row(db, result.run_id)["status"] == "running"

    def broken_list(*, config=None):
        raise httpx.ConnectError("DNS hiccup")

    real_list = client.batches.list
    monkeypatch.setattr(client.batches, "list", broken_list)
    later = batch_jobs.datetime.now(batch_jobs.timezone.utc) + _td(hours=2)
    summary = batch_jobs.poll_jobs(db, client, now=later)
    assert any("could not list" in message for message in summary.messages)
    assert len(wz.get_wz_open_batch_websites(result.run_id)) == 3
    # Only the listing heals; monkeypatch.undo() would also undo the autouse
    # results_in_tmp patch and write results into the app folder.
    monkeypatch.setattr(client.batches, "list", real_list)
    summary = batch_jobs.poll_jobs(db, client, now=later)
    (remote_name,) = client.server.jobs
    assert wz.get_wz_batch_jobs(run_id=result.run_id)[0]["job_name"] == remote_name
    client.server.complete(remote_name)
    assert poll(db, client).coded == 3
    assert len(client.server.jobs) == 1


def test_a_refused_creation_releases_its_documents_at_once(db, wz, monkeypatch):
    from google.genai import errors

    add_site(db, "rf.de", CODES[0])
    client = FakeClient()

    def refuse(*, model, src, config=None):
        raise errors.ClientError(400, {"error": {"code": 400, "status":
                                                 "INVALID_ARGUMENT",
                                                 "message": "bad src"}})

    monkeypatch.setattr(client.batches, "create", refuse)
    result = submit(db, ["rf.de"], client)
    assert result.submit.jobs[0].state == batch_jobs.SUBMIT_FAILED
    assert wz.get_wz_open_batch_websites(result.run_id) == {}
    assert run_row(db, result.run_id)["status"] == "failed"


def test_a_line_that_failed_with_a_5xx_goes_back_unattempted(db, wz):
    sites = [f"l5{i:02d}.de" for i in range(12)]
    for i, site in enumerate(sites):
        add_site(db, site, CODES[i])
    client = FakeClient()
    result = submit(db, sites, client)
    (job_name,) = client.server.jobs
    keys = _keys_by_site(client.server, job_name)
    client.server.complete(job_name, errors=frozenset({keys["l501.de"]}))
    summary = poll(db, client)
    assert (summary.coded, summary.released, summary.errors) == (11, 1, 0)
    stored = results_of(db, result.run_id)
    assert "l501.de" not in stored
    assert [doc["website"] for doc in
            wz.get_wz_docs_to_classify(["l501.de"], result.run_id)] == ["l501.de"]
    assert run_row(db, result.run_id)["sites_failed"] == 0


def test_a_document_the_backend_always_fails_becomes_an_error_at_the_third_5xx(db):
    """Released twice without an attempt; the third 5xx spends one."""
    add_site(db, "l3a.de", CODES[0])
    add_site(db, "l3b.de", CODES[1])
    client = FakeClient()
    counts = []
    for _ in range(batch_jobs.MAX_SERVER_RELEASES):
        result = submit(db, ["l3a.de", "l3b.de"], client)
        job_name = list(client.server.jobs)[-1]
        keys = _keys_by_site(client.server, job_name)
        client.server.complete(job_name, errors=frozenset({keys["l3a.de"]}))
        summary = poll(db, client)
        counts.append((summary.coded, summary.released, summary.server_released,
                       summary.errors))
    assert counts == [(1, 1, 1, 0), (0, 1, 1, 0), (0, 0, 0, 1)]
    stored = results_of(db, result.run_id)["l3a.de"]
    assert stored["outcome"] == "error" and stored["attempts"] == 1
    assert "INTERNAL" in stored["error"] and "3 times" in stored["error"]


class AlwaysFailingServer(FakeServer):
    """Google's batch backend fails every line with a 5xx."""

    def complete(self, job_name: str, **kwargs) -> None:
        keys = frozenset(line["key"] for line in self.input_lines(job_name))
        super().complete(job_name, errors=keys)


def test_until_done_stops_after_two_rounds_of_nothing_but_5xx(db):
    sites = [f"af{i}.de" for i in range(3)]
    for i, site in enumerate(sites):
        add_site(db, site, CODES[i])
    client = FakeClient(AlwaysFailingServer(complete_after=1))
    result = submit(db, sites, client, until_done=True, stop_event=RecordingEvent(),
                    interval=7)
    loop = result.until_done
    assert loop.status == "stopped", batch_jobs.format_until_done(loop)
    assert "5xx" in loop.reason
    assert len(loop.rounds) == batch_jobs.MAX_SERVER_ROUNDS
    assert loop.server_released == 3 * batch_jobs.MAX_SERVER_ROUNDS
    assert _untouched(db, result.run_id, sites)
    assert run_row(db, result.run_id)["status"] == "stopped"


def test_a_remote_hiccup_on_one_job_does_not_stop_the_poll(db, monkeypatch):
    sites = [f"hc{i}.de" for i in range(4)]
    for i, site in enumerate(sites):
        add_site(db, site, CODES[i])
    client = FakeClient()
    submit(db, sites, client, job_size=2)
    first, second = sorted(client.server.jobs)
    client.server.complete(first)
    client.server.complete(second)
    real_get = client.batches.get

    def flaky_get(*, name, config=None):
        if name == first:
            raise ConnectionError("reset by peer")
        return real_get(name=name)

    monkeypatch.setattr(client.batches, "get", flaky_get)
    summary = poll(db, client)
    assert (summary.coded, summary.pending, summary.resolved) == (2, 1, 1)
    assert any("could not read" in message for message in summary.messages)
    monkeypatch.setattr(client.batches, "get", real_get)
    assert poll(db, client).coded == 2


def _refused_key_error():
    from google.genai import errors

    return errors.ClientError(403, {"error": {
        "code": 403, "status": "PERMISSION_DENIED",
        "message": "API key was revoked"}})


def test_a_refused_key_during_a_poll_is_raised_not_waited_out(db, monkeypatch):
    add_site(db, "ak.de", CODES[0])
    client = FakeClient()
    submit(db, ["ak.de"], client)

    def refuse(*, name, config=None):
        raise _refused_key_error()

    monkeypatch.setattr(client.batches, "get", refuse)
    with pytest.raises(batch_jobs.BatchAccessError, match="PERMISSION_DENIED"):
        poll(db, client)


def test_until_done_fails_at_once_when_the_key_is_refused(db, wz, monkeypatch):
    sites = [f"ar{i}.de" for i in range(2)]
    for i, site in enumerate(sites):
        add_site(db, site, CODES[i])
    client = FakeClient()

    def refuse(*, name, config=None):
        raise _refused_key_error()

    monkeypatch.setattr(client.batches, "get", refuse)
    stop = RecordingEvent()
    result = submit(db, sites, client, until_done=True, stop_event=stop, interval=7)
    loop = result.until_done
    assert loop.polls == 0 and len(stop.waits) == 1
    assert "refused" in loop.reason and "PERMISSION_DENIED" in loop.reason
    # Its job is still at Google: the run stays open for a later 'batch poll'.
    assert len(wz.get_wz_open_batch_websites(result.run_id)) == 2
    assert "failed" in run_row(db, result.run_id)["notes"]


def test_the_command_line_end_to_end_without_the_api(db, source_database, tmp_path,
                                                     monkeypatch, capsys):
    """estimate, runs, report and export through main(); no Gemini key needed."""
    for i in range(3):
        add_site(db, f"cli{i}.de", CODES[i])
    result = classify(db, [f"cli{i}.de" for i in range(3)], FakeClient())
    config = tmp_path / "config.json"
    config.write_text(json.dumps({"database": {
        "postgres_host": source_database["host"],
        "postgres_port": source_database["port"],
        "postgres_database": source_database["dbname"],
        "postgres_user": source_database["user"]}}), encoding="utf-8")
    monkeypatch.setenv("PGPASSWORD", source_database.get("password") or "")
    common = ["--config", str(config)]
    assert batch.main(["estimate", *common, "--judge-model", "gemini-2.5-flash",
                       "--thinking-budget", "0", "--mode", "batch",
                       "--sample", "2", "--seed", "4"]) == 0
    assert "expected cost" in capsys.readouterr().out
    assert batch.main(["runs", *common]) == 0
    assert SETTINGS.model in capsys.readouterr().out
    csv_path = tmp_path / "out.csv"
    assert batch.main(["report", str(result.run_id), *common, "--csv",
                       str(csv_path)]) == 0
    assert csv_path.read_bytes().startswith(b"\xef\xbb\xbf")
    sql_path = tmp_path / "out.sql"
    assert batch.main(["export", str(result.run_id), *common, "--out",
                       str(sql_path)]) == 0
    assert "ON CONFLICT (config_key)" in sql_path.read_text(encoding="utf-8")
    assert batch.main(["show", "cli1.de", *common]) == 0
    assert CODES[1] in capsys.readouterr().out


# =========================================================================
# Review fixes: reading results safely
# =========================================================================

def _escaped_verdict(prompt: str, evidence: str) -> str:
    """The judge's JSON with every non-ASCII character escaped, as Google sends."""
    codes = CANDIDATE_LINE.findall(prompt)
    return json.dumps({"primary_code": codes[0], "primary_confidence": "hoch",
                       "primary_evidence": evidence, "reasoning": "Grund \x00 ok",
                       "secondary_codes": [], "language_mismatch": False})


def test_a_response_field_unknown_to_the_sdk_is_ignored(db):
    """One new field from Google must not turn every line into an error."""
    sites = [f"uf{i}.de" for i in range(3)]
    for i, site in enumerate(sites):
        add_site(db, site, CODES[i])
    client = FakeClient()
    result = submit(db, sites, client)
    (job_name,) = client.server.jobs

    def respond(prompt):
        body = rest_response(verdict_for(prompt), prompt=4000, output=250)
        body["usageMetadata"]["someNewCounter"] = 7
        body["usageMetadata"]["promptTokensDetails"] = [
            {"modality": "TEXT", "tokenCount": 4000, "brandNew": True}]
        body["candidates"][0]["someNewCandidateField"] = {"x": 1}
        body["candidates"][0]["content"]["parts"][0]["newPartFlag"] = True
        body["brandNewTopLevel"] = "yes"
        return body

    client.server.complete(job_name, respond=respond)
    summary = poll(db, client)
    assert (summary.coded, summary.errors, summary.held) == (3, 0, 0)
    stored = results_of(db, result.run_id)
    assert all(row["outcome"] == "coded" for row in stored.values())
    assert run_row(db, result.run_id)["prompt_tokens"] == 3 * 4000


def test_line_separators_inside_json_strings_do_not_split_lines(db):
    sites = [f"ls{i}.de" for i in range(3)]
    for i, site in enumerate(sites):
        add_site(db, site, CODES[i])
    client = FakeClient()
    result = submit(db, sites, client)
    (job_name,) = client.server.jobs
    evidence = "Zeile Absatz Ende\u0085Schluss"
    client.server.complete(job_name, respond=lambda prompt: rest_response(
        verdict_for(prompt, evidence=evidence)))
    assert " ".encode("utf-8") in client.server.files[
        client.server.jobs[job_name]["dest"]]
    summary = poll(db, client)
    assert (summary.coded, summary.errors) == (3, 0)
    assert results_of(db, result.run_id)["ls1.de"]["evidence"] == evidence
    parsed = batch_jobs.parse_result_lines(b'{"key": "a"}\r\n{"key": "b"}\n\n')
    assert list(parsed.lines) == ["a", "b"] and not parsed.unreadable


def test_results_are_saved_before_they_are_parsed(db, wz, monkeypatch, results_in_tmp):
    sites = [f"sv{i}.de" for i in range(3)]
    for i, site in enumerate(sites):
        add_site(db, site, CODES[i])
    client = FakeClient()
    result = submit(db, sites, client)
    (job_name,) = client.server.jobs
    client.server.complete(job_name)
    original_read_line = batch_jobs.read_line

    def crash(*args, **kwargs):
        raise RuntimeError("parser bug")

    monkeypatch.setattr(batch_jobs, "read_line", crash)
    with pytest.raises(RuntimeError):
        poll(db, client)
    job = wz.get_wz_batch_jobs(run_id=result.run_id)[0]
    saved = Path(job["results_path"])
    assert saved.parent == results_in_tmp
    raw = client.server.files[client.server.jobs[job_name]["dest"]]
    assert saved.read_bytes() == raw
    assert job["results_sha256"] == hashlib.sha256(raw).hexdigest()
    # The fix lands; the results are read from the saved copy, not downloaded.
    monkeypatch.setattr(batch_jobs, "read_line", original_read_line)

    def no_download(*, file, config=None):
        raise ConnectionError("offline")

    monkeypatch.setattr(client.files, "download", no_download)
    summary = poll(db, client)
    assert (summary.coded, summary.resolved) == (3, 1)


def test_saving_results_twice_leaves_no_partial_files(tmp_path):
    job = {"display_name": "wz-r1-abcd"}
    first = batch_jobs.save_results(job, b'{"key": "a"}\n', tmp_path)
    second = batch_jobs.save_results(job, b'{"key": "a"}\n', tmp_path)
    assert first == second
    assert [p.name for p in tmp_path.iterdir()] == ["wz-r1-abcd.jsonl"]


def test_a_replace_refused_by_windows_keeps_the_other_polls_identical_file(
        tmp_path, monkeypatch):
    job = {"display_name": "wz-r1-race"}
    payload = b'{"key": "a"}\n'
    batch_jobs.save_results(job, payload, tmp_path)  # the other poll's file
    seen = []

    def refused(source, target):
        seen.append(Path(source).name)
        raise PermissionError(13, "The process cannot access the file")

    monkeypatch.setattr(batch_jobs.os, "replace", refused)
    path, digest = batch_jobs.save_results(job, payload, tmp_path)
    assert Path(path).read_bytes() == payload
    assert seen[0].startswith("wz-r1-race.jsonl.") and seen[0].endswith(".part")
    assert [p.name for p in tmp_path.iterdir()] == ["wz-r1-race.jsonl"]
    with pytest.raises(PermissionError):
        batch_jobs.save_results(job, b'{"key": "different"}\n', tmp_path)


def test_a_job_with_many_unreadable_lines_is_held_until_recollected(db, wz):
    sites = [f"hd{i}.de" for i in range(10)]
    for i, site in enumerate(sites):
        add_site(db, site, CODES[i])
    client = FakeClient()
    result = submit(db, sites, client)
    (job_name,) = client.server.jobs
    unreadable = {f"hd{i}.de" for i in range(1, 7)}
    client.server.complete(job_name, respond=lambda prompt: rest_response(
        "<html>not json</html>" if site_of(prompt) in unreadable
        else verdict_for(prompt)))
    summary = poll(db, client)
    assert (summary.held, summary.resolved, summary.coded) == (1, 0, 0)
    assert results_of(db, result.run_id) == {}
    assert len(wz.get_wz_open_batch_websites(result.run_id)) == 10
    job = wz.get_wz_batch_jobs(run_id=result.run_id)[0]
    assert job["resolved_at"] is None and "held" in job["error"]
    assert run_row(db, result.run_id)["sites_failed"] == 0
    again = batch_jobs.recollect_job(db, str(job["id"]))
    assert again.held == 1 and results_of(db, result.run_id) == {}
    forced = batch_jobs.recollect_job(db, str(job["id"]), force=True)
    assert (forced.coded, forced.errors, forced.resolved) == (4, 6, 1)
    assert run_row(db, result.run_id)["status"] == "completed"
    with pytest.raises(ValueError, match="resolved already"):
        batch_jobs.recollect_job(db, str(job["id"]))


def test_a_few_unreadable_lines_in_a_small_round_do_not_hold_it(db, wz):
    """2 of 4 lines is above the share, but below MIN_HELD_LINES."""
    sites = [f"hs{i}.de" for i in range(4)]
    for i, site in enumerate(sites):
        add_site(db, site, CODES[i])
    client = FakeClient()
    result = submit(db, sites, client)
    (job_name,) = client.server.jobs
    unreadable = {"hs1.de", "hs2.de"}
    client.server.complete(job_name, respond=lambda prompt: rest_response(
        "<html>not json</html>" if site_of(prompt) in unreadable
        else verdict_for(prompt)))
    summary = poll(db, client)
    assert (summary.held, summary.resolved) == (0, 1)
    assert (summary.coded, summary.errors) == (2, 2)
    assert wz.get_wz_open_batch_websites(result.run_id) == {}


def test_answers_cut_at_max_tokens_never_hold_a_job(db):
    """Looping answers are the documents' failure, not a format change."""
    sites = [f"mt{i}.de" for i in range(10)]
    for i, site in enumerate(sites):
        add_site(db, site, CODES[i])
    client = FakeClient()
    result = submit(db, sites, client)
    (job_name,) = client.server.jobs
    looping = {f"mt{i}.de" for i in range(6)}
    client.server.complete(job_name, respond=lambda prompt: (
        rest_response('{"primary_code": "', output=2048, finish="MAX_TOKENS")
        if site_of(prompt) in looping else rest_response(verdict_for(prompt))))
    summary = poll(db, client)
    assert (summary.held, summary.resolved) == (0, 1)
    assert (summary.coded, summary.errors) == (4, 6)
    stored = results_of(db, result.run_id)
    assert all("MAX_TOKENS" in stored[site]["error"] for site in looping)


def test_abandon_releases_a_job_whose_results_never_download(db, wz, monkeypatch):
    sites = [f"ab{i}.de" for i in range(3)]
    for i, site in enumerate(sites):
        add_site(db, site, CODES[i])
    client = FakeClient()
    result = submit(db, sites, client)
    job = wz.get_wz_batch_jobs(run_id=result.run_id)[0]
    with pytest.raises(ValueError, match="still JOB_STATE_PENDING"):
        batch_jobs.abandon_job(db, str(job["id"]))
    client.server.complete(job["job_name"])

    def gone(*, file, config=None):
        raise FileNotFoundError("results expired")

    monkeypatch.setattr(client.files, "download", gone)
    summary = poll(db, client)
    assert (summary.pending, summary.resolved) == (1, 0)
    message = batch_jobs.abandon_job(db, str(job["id"]))
    assert "3 requests are back in the queue" in message
    assert wz.get_wz_open_batch_websites(result.run_id) == {}
    assert results_of(db, result.run_id) == {}
    assert len(wz.get_wz_docs_to_classify(sites, result.run_id)) == 3
    assert run_row(db, result.run_id)["status"] == "stopped"


def test_abandon_with_force_releases_a_running_job(db, wz):
    add_site(db, "fr.de", CODES[0])
    client = FakeClient()
    result = submit(db, ["fr.de"], client)
    job = wz.get_wz_batch_jobs(run_id=result.run_id)[0]
    assert "1 requests" in batch_jobs.abandon_job(db, job["job_name"], force=True)
    assert wz.get_wz_batch_jobs(run_id=result.run_id, unresolved_only=True) == []


def test_nul_and_lone_surrogates_are_stored_cleaned(db):
    """A NUL or a lone surrogate in the judge's text must not lose answers."""
    evidence = "Text mit \x00 Null und \ud800 Rest"
    cleaned = "Text mit  Null und � Rest"
    sites = [f"nu{i}.de" for i in range(3)]
    for i, site in enumerate(sites):
        add_site(db, site, CODES[i])
    client = FakeClient(behaviour=lambda prompt, n: rest_response(
        _escaped_verdict(prompt, evidence)))
    interactive = classify(db, sites, client, workers=1)
    stored = results_of(db, interactive.run_id)
    assert len(stored) == 3 and len(client.models.prompts) == 3
    assert stored["nu1.de"]["evidence"] == cleaned
    assert stored["nu1.de"]["reasoning"] is None  # no longer asked for

    batch_sites = [f"nb{i}.de" for i in range(3)]
    for i, site in enumerate(batch_sites):
        add_site(db, site, CODES[i])
    batch_client = FakeClient()
    result = submit(db, batch_sites, batch_client)
    (job_name,) = batch_client.server.jobs
    batch_client.server.complete(job_name, respond=lambda prompt: rest_response(
        _escaped_verdict(prompt, evidence)))
    summary = poll(db, batch_client)
    assert (summary.coded, summary.resolved) == (3, 1)
    assert results_of(db, result.run_id)["nb2.de"]["evidence"] == cleaned
    assert batch.clean_text(None) is None
    assert batch.error_result("x.de", "h", "kaputt \x00 \udfff")["error"] == \
        "kaputt  �"


def test_a_poll_resumed_after_a_crash_counts_each_line_once(db, wz, monkeypatch):
    """A crash between a duplicate group's primary and its copies."""
    add_site(db, "u1.de", CODES[0])
    add_site(db, "u2.de", CODES[1])
    body = "Identischer Text. WZCODE=" + CODES[7]
    for site in ("dupa.de", "dupb.de", "dupc.de"):
        add_site(db, site, CODES[7], text=body)
    sites = ["u1.de", "u2.de", "dupa.de", "dupb.de", "dupc.de"]
    client = FakeClient()
    result = submit(db, sites, client)
    (job_name,) = client.server.jobs
    assert len(client.server.input_lines(job_name)) == 3
    client.server.complete(job_name)
    monkeypatch.setattr(batch_jobs, "STORE_BATCH", 1)
    original = wz.store_wz_batch_results
    primaries = {row["website"] for row in wz.get_wz_batch_requests(
        wz.get_wz_batch_jobs()[0]["id"]) if row["is_primary"]}
    state = {"stored_primary": False, "fired": False}

    def flaky(job_id, run_id, items):
        website = items[0]["website"]
        if (website in ("dupa.de", "dupb.de", "dupc.de")
                and website not in primaries and state["stored_primary"]
                and not state["fired"]):
            state["fired"] = True
            raise RuntimeError("power cut")
        if website in primaries and website.startswith("dup"):
            state["stored_primary"] = True
        return original(job_id, run_id, items)

    unpatched = WzStore.store_wz_batch_results
    monkeypatch.setattr(WzStore, "store_wz_batch_results",
                        lambda _store, *args, **kwargs: flaky(*args, **kwargs))
    with pytest.raises(RuntimeError):
        poll(db, client)
    monkeypatch.setattr(WzStore, "store_wz_batch_results", unpatched)
    second = poll(db, client)
    run = run_row(db, result.run_id)
    job = wz.get_wz_batch_jobs(run_id=result.run_id)[0]
    assert (run["sites_coded"], run["sites_reused"]) == (3, 2)
    assert run["prompt_tokens"] == job["prompt_tokens"] == 3 * 5000
    assert second.cost_usd < job["actual_usd"]
    assert len(results_of(db, result.run_id)) == 5


# =========================================================================
# Storage additions
# =========================================================================

def test_scope_website_parts_and_site_overview(db, wz):
    add_site(db, "both.de", CODES[0], source="verbaende Leads", name="Verband e.V.")
    add_site(db, "both.de", CODES[0], source="osm", name="Ärztehaus GmbH")
    add_site(db, "osm.de", CODES[1])
    add_site(db, "outside.de", CODES[2], source="manual")
    parts = wz.get_wz_scope_website_parts("eligible")
    assert parts == {"both.de": ("verbaende", "osm_contact"),
                     "osm.de": ("osm_contact",)}
    overview = wz.get_wz_site_overview(["both.de", "never.de"])
    assert overview["both.de"]["crawl_status"] == "ok"
    assert len(overview["both.de"]["companies"]) == 2
    assert overview["never.de"]["crawl_status"] is None


def test_estimate_is_read_only_and_names_its_cost_source(db, wz):
    for i in range(4):
        add_site(db, f"es{i}.de", CODES[i])
    cur = db.conn.cursor()
    cur.execute("DROP TABLE wz_batch_requests, wz_batch_jobs, wz_retrieval_cache, "
                "wz_site_current, wz_site_codes, wz_site_results, wz_runs")
    db.conn.commit()
    cur.close()
    sample = batch.sample_for(db, "eligible", None, 1, None)
    figures = batch.estimate(db, sample, LITE_BATCH, RESOURCES)
    text = batch.format_estimate(figures)
    assert figures["to_classify"] == 4 and figures["run"] is None
    assert "PILOT DEFAULT" in text and "halved" in text
    assert "output limit   pass --max-output-tokens 2048" in text
    assert "with --max-output-tokens 2048)" in text
    assert not wz.wz_tables_exist()
    assert figures["expected_usd"] == pytest.approx(
        4 * (batch.PILOT_JUDGE_USD_PER_DOC[(LITE_BATCH.model, False)] / 2
             + batch.PILOT_EMBED_USD_PER_DOC))


# =========================================================================
# The key's batch queue: token cap, quota refusals, --until-done
# =========================================================================

@pytest.fixture()
def thousand_tokens_a_line(monkeypatch):
    """Every line counts 1,000 tokens and the cap is filled to the brim."""
    monkeypatch.setattr(batch_jobs, "enqueue_tokens", lambda size: 1_000)
    monkeypatch.setattr(batch_jobs, "ENQUEUED_HEADROOM", 1.0)


def _untouched(db, run_id: int, websites) -> bool:
    """No result, no attempt and no open request for any of *websites*."""
    stored = results_of(db, run_id)
    open_sites = WzStore(db).get_wz_open_batch_websites(run_id)
    queue = {doc["website"]: doc["attempts"]
             for doc in WzStore(db).get_wz_docs_to_classify(list(websites), run_id)}
    return all(site not in stored and site not in open_sites
               and queue.get(site) == 0 for site in websites)


def test_the_token_cap_splits_the_queue_and_the_rest_waits(db, wz,
                                                           thousand_tokens_a_line):
    sites = [f"cap{i}.de" for i in range(7)]
    for i, site in enumerate(sites):
        add_site(db, site, CODES[i])
    client = FakeClient()
    result = submit(db, sites, client, max_enqueued_tokens=3_500, job_size=2)
    summary = result.submit
    assert [job.lines for job in summary.jobs] == [2, 1]
    assert (summary.submitted_tokens, summary.waiting, summary.waiting_lines) \
        == (3_000, 4, 4)
    assert not summary.ok and summary.cap_tokens == 3_500
    jobs = wz.get_wz_batch_jobs(run_id=result.run_id)
    assert [job["estimated_tokens"] for job in jobs] == [2_000, 1_000]
    open_sites = wz.get_wz_open_batch_websites(result.run_id)
    assert len(open_sites) == 3
    assert _untouched(db, result.run_id, set(sites) - set(open_sites))
    run = run_row(db, result.run_id)
    assert run["status"] == "running"
    assert batch_jobs.last_submission(run["notes"])["waiting"] == 4
    assert "WAITING: 4 websites" in batch_jobs.format_submit(summary)


def test_jobs_in_flight_count_against_the_cap_until_they_finish(
        db, thousand_tokens_a_line):
    sites = [f"inf{i}.de" for i in range(7)]
    for i, site in enumerate(sites):
        add_site(db, site, CODES[i])
    client = FakeClient()
    first = submit(db, sites, client, max_enqueued_tokens=3_500).submit
    assert first.submitted_tokens == 3_000 and first.waiting == 4
    embedded = len(client.models.embedded)
    second = submit(db, sites, client, max_enqueued_tokens=3_500).submit
    # 500 tokens of room: nothing fits, so nothing is even prepared.
    assert (second.jobs, second.enqueued_tokens, second.waiting) == ([], 3_000, 4)
    assert len(client.models.embedded) == embedded
    (job_name,) = client.server.jobs
    client.server.complete(job_name)
    polled = poll(db, client)
    assert polled.coded == 3 and not polled.finished_runs
    assert any("4 websites still wait" in message for message in polled.messages)
    assert run_row(db, first.run_id)["status"] == "running"
    third = submit(db, sites, client, max_enqueued_tokens=3_500).submit
    assert (third.submitted_tokens, third.waiting) == (3_000, 1)
    for name in list(client.server.jobs)[1:]:
        client.server.complete(name)
    poll(db, client)
    fourth = submit(db, sites, client, max_enqueued_tokens=3_500).submit
    assert (fourth.submitted_tokens, fourth.waiting) == (1_000, 0)
    client.server.complete(list(client.server.jobs)[-1])
    assert poll(db, client).finished_runs == [(first.run_id, "completed")]
    lines = _uploaded_lines(client.server)
    assert len(lines) == len({line["key"] for line in lines}) == 7
    assert run_row(db, first.run_id)["sites_coded"] == 7


def test_a_line_larger_than_the_cap_goes_alone_when_nothing_is_queued(
        db, monkeypatch):
    monkeypatch.setattr(batch_jobs, "enqueue_tokens", lambda size: 50_000)
    for i in range(2):
        add_site(db, f"big{i}.de", CODES[i])
    client = FakeClient()
    summary = submit(db, ["big0.de", "big1.de"], client,
                     max_enqueued_tokens=20_000).submit
    assert [job.lines for job in summary.jobs] == [1]
    assert summary.waiting == 1


def test_a_quota_refusal_on_create_keeps_attempts_at_zero(db, wz, monkeypatch):
    sites = [f"qr{i}.de" for i in range(3)]
    for i, site in enumerate(sites):
        add_site(db, site, CODES[i])
    client = FakeClient()
    real_create = client.batches.create

    def refuse(*, model, src, config=None):
        raise quota_error()

    monkeypatch.setattr(client.batches, "create", refuse)
    result = submit(db, sites, client)
    summary = result.submit
    (job,) = summary.jobs
    assert job.state == batch_jobs.QUOTA_REFUSED
    assert "enqueued-token limit" in job.error and "3,000,000" in job.error
    assert summary.quota_refused and summary.waiting == 3 and not summary.ok
    run = run_row(db, result.run_id)
    assert run["status"] == "running" and run["sites_failed"] == 0
    assert _untouched(db, result.run_id, sites)
    row = wz.get_wz_batch_jobs(run_id=result.run_id)[0]
    assert row["state"] == "quota_refused" and row["resolved_at"] is not None
    assert client.server.deleted == [row["input_file"]]
    assert batch_jobs.enqueued_tokens(db, BATCH_SETTINGS.model) == 0
    monkeypatch.setattr(client.batches, "create", real_create)
    again = submit(db, sites, client).submit
    assert again.ok and [job.websites for job in again.jobs] == [3]


def test_a_quota_refusal_on_upload_is_a_quota_refusal_too(db, monkeypatch):
    add_site(db, "qu.de", CODES[0])
    client = FakeClient()

    def refuse(*, file, config=None):
        raise quota_error()

    monkeypatch.setattr(client.files, "upload", refuse)
    summary = submit(db, ["qu.de"], client).submit
    assert summary.jobs[0].state == batch_jobs.QUOTA_REFUSED
    assert _untouched(db, summary.run_id, ["qu.de"])
    assert run_row(db, summary.run_id)["status"] == "running"


def test_a_transient_upload_failure_is_retried_and_the_round_goes_on(
        db, monkeypatch):
    sites = [f"ut{i}.de" for i in range(3)]
    for i, site in enumerate(sites):
        add_site(db, site, CODES[i])
    client = FakeClient(FakeServer(complete_after=1))
    real_upload = client.files.upload
    tries = []

    def flaky(*, file, config=None):
        tries.append(file)
        if len(tries) <= 2:
            raise ConnectionError("connection reset by peer")
        return real_upload(file=file, config=config)

    monkeypatch.setattr(client.files, "upload", flaky)
    result = submit(db, sites, client, until_done=True, stop_event=RecordingEvent(),
                    interval=7)
    assert len(tries) == 3
    assert result.until_done.status == "completed", \
        batch_jobs.format_until_done(result.until_done)
    assert run_row(db, result.run_id)["sites_coded"] == 3


def test_an_upload_refused_with_a_4xx_is_not_retried(db, monkeypatch):
    from google.genai import errors

    add_site(db, "u4.de", CODES[0])
    client = FakeClient()
    tries = []

    def refuse(*, file, config=None):
        tries.append(file)
        raise errors.ClientError(400, {"error": {
            "code": 400, "status": "INVALID_ARGUMENT", "message": "bad file"}})

    monkeypatch.setattr(client.files, "upload", refuse)
    summary = submit(db, ["u4.de"], client).submit
    assert len(tries) == 1
    assert summary.jobs[0].state == batch_jobs.SUBMIT_FAILED
    assert _untouched(db, summary.run_id, ["u4.de"])


def test_until_done_submits_round_after_round_until_the_queue_is_empty(
        db, thousand_tokens_a_line):
    sites = [f"ud{i}.de" for i in range(7)]
    for i, site in enumerate(sites):
        add_site(db, site, CODES[i])
    client = FakeClient(FakeServer(complete_after=2))
    stop = RecordingEvent()
    result = submit(db, sites, client, max_enqueued_tokens=3_000, until_done=True,
                    stop_event=stop, interval=7)
    loop = result.until_done
    assert loop.status == "completed", batch_jobs.format_until_done(loop)
    assert [[job.lines for job in current.jobs] for current in loop.rounds] \
        == [[3], [3], [1], []]
    assert loop.coded == 7 and loop.polls >= 3 and set(stop.waits) == {7}
    run = run_row(db, result.run_id)
    assert (run["status"], run["sites_coded"], run["sites_failed"]) \
        == ("completed", 7, 0)
    lines = _uploaded_lines(client.server)
    assert len(lines) == len({line["key"] for line in lines}) == 7
    assert loop.reserved_usd == 0 and loop.spent_usd > 0
    assert "status    completed" in batch_jobs.format_until_done(loop)


def test_until_done_backs_off_when_google_refuses_and_still_finishes(
        db, thousand_tokens_a_line):
    sites = [f"bo{i}.de" for i in range(3)]
    for i, site in enumerate(sites):
        add_site(db, site, CODES[i])
    # Google takes one line at a time, although our estimate allows six:
    # refused at 6,000 and at 3,000 tokens, accepted at 1,500.
    client = FakeClient(FakeServer(queue_limit_lines=1, complete_after=1))
    stop = RecordingEvent()
    result = submit(db, sites, client, max_enqueued_tokens=6_000, until_done=True,
                    stop_event=stop, interval=7)
    loop = result.until_done
    assert loop.status == "completed", batch_jobs.format_until_done(loop)
    states = [job.state for current in loop.rounds for job in current.jobs]
    # Refused at 6,000 and 3,000, accepted at 1,500; the room then doubles
    # back to 3,000 and is refused once more before the last two go alone.
    assert states.count(batch_jobs.QUOTA_REFUSED) == 3
    run = run_row(db, result.run_id)
    assert (run["sites_coded"], run["sites_failed"]) == (3, 0)
    assert all(row["outcome"] == "coded"
               for row in results_of(db, result.run_id).values())
    assert len(client.server.deleted) == 3
    # The waits after a refusal grow, and start over once a job is taken;
    # the polls wait the interval.
    assert stop.waits == [14, 28, 7, 14, 7, 7]
    assert any("Google refused the job" in message for message in loop.messages)


def test_until_done_asks_for_the_full_room_again_after_a_squeeze(
        db, monkeypatch, thousand_tokens_a_line):
    """Another tool's jobs fill the key's queue for a while, then finish."""
    sites = [f"sq{i}.de" for i in range(8)]
    for i, site in enumerate(sites):
        add_site(db, site, CODES[i])
    server = FakeServer(complete_after=1)
    client = FakeClient(server)
    real_create = client.batches.create
    squeezed = [2]

    def create(*, model, src, config=None):
        if squeezed[0] and len(server.file_lines(src)) > 2:
            squeezed[0] -= 1
            raise quota_error()
        return real_create(model=model, src=src, config=config)

    monkeypatch.setattr(client.batches, "create", create)
    result = submit(db, sites, client, max_enqueued_tokens=4_000, until_done=True,
                    stop_event=RecordingEvent(), interval=7)
    loop = result.until_done
    assert loop.status == "completed", batch_jobs.format_until_done(loop)
    accepted = [job.lines for current in loop.rounds for job in current.jobs
                if job.state != batch_jobs.QUOTA_REFUSED]
    # Refused at the full room, accepted at half of it (2 lines); kept at
    # half for good, every later job would hold 2 lines. Doubled back, the
    # last job takes the full room again once the squeeze is over.
    assert accepted == [2, 2, 4]


def test_until_done_gives_up_after_max_quota_refusals(db, monkeypatch):
    add_site(db, "gu.de", CODES[0])
    client = FakeClient()

    def refuse(*, model, src, config=None):
        raise quota_error()

    monkeypatch.setattr(client.batches, "create", refuse)
    stop = RecordingEvent()
    result = submit(db, ["gu.de"], client, until_done=True, stop_event=stop,
                    interval=7)
    loop = result.until_done
    assert loop.status == "quota_exhausted"
    assert len(loop.rounds) == batch_jobs.MAX_QUOTA_REFUSALS
    assert _untouched(db, result.run_id, ["gu.de"])


def test_until_done_keeps_one_budget_over_all_rounds(db, monkeypatch,
                                                     thousand_tokens_a_line):
    monkeypatch.setattr(JudgeSettings, "worst_case_usd", lambda self, tokens: 0.01)
    sites = [f"bg{i}.de" for i in range(6)]
    for i, site in enumerate(sites):
        add_site(db, site, CODES[i])
    client = FakeClient(FakeServer(complete_after=2))
    # Room for both jobs of three lines at once, money for one: the second
    # goes only once the first is collected at its (much lower) actual cost.
    result = submit(db, sites, client, budget=0.045, job_size=3,
                    max_enqueued_tokens=6_000, until_done=True,
                    stop_event=RecordingEvent())
    loop = result.until_done
    assert loop.status == "completed", batch_jobs.format_until_done(loop)
    first = loop.rounds[0]
    assert [job.lines for job in first.jobs] == [3] and len(first.refused) == 1
    assert [job.lines for job in loop.rounds[1].jobs] == [3]
    run = run_row(db, result.run_id)
    assert run["sites_coded"] == 6 and run["cost_usd"] <= 0.045
    assert loop.spent_usd == pytest.approx(run["cost_usd"], abs=1e-4)


def test_until_done_stops_when_the_budget_cannot_cover_another_job(
        db, monkeypatch, thousand_tokens_a_line):
    monkeypatch.setattr(JudgeSettings, "worst_case_usd", lambda self, tokens: 0.01)
    sites = [f"bs{i}.de" for i in range(6)]
    for i, site in enumerate(sites):
        add_site(db, site, CODES[i])
    client = FakeClient(FakeServer(complete_after=1))
    result = submit(db, sites, client, budget=0.031, job_size=3,
                    max_enqueued_tokens=6_000, until_done=True,
                    stop_event=RecordingEvent())
    loop = result.until_done
    assert loop.status == "stopped" and "budget" in loop.reason
    run = run_row(db, result.run_id)
    assert (run["status"], run["sites_coded"]) == ("stopped", 3)
    coded = {site for site, row in results_of(db, result.run_id).items()
             if row["outcome"] == "coded"}
    assert len(coded) == 3 and _untouched(db, result.run_id, set(sites) - coded)


def test_a_restart_holds_the_open_jobs_of_earlier_invocations(
        db, monkeypatch, thousand_tokens_a_line):
    """Review E1: the same command after a crash must not spend its budget twice."""
    monkeypatch.setattr(JudgeSettings, "worst_case_usd", lambda self, tokens: 0.01)
    sites = [f"rs{i}.de" for i in range(6)]
    for i, site in enumerate(sites):
        add_site(db, site, CODES[i])
    client = FakeClient()
    first = submit(db, sites, client, budget=0.035, job_size=3,
                   max_enqueued_tokens=6_000).submit
    assert [job.lines for job in first.jobs] == [3]
    # The process dies here; its job is still open at Google. Same command:
    second = submit(db, sites, client, budget=0.035, job_size=3,
                    max_enqueued_tokens=6_000).submit
    assert second.open_reserved_usd == pytest.approx(0.03)
    assert second.jobs == []
    assert len(_uploaded_lines(client.server)) == 3


class _CtrlCWhileWaiting(RecordingEvent):
    """Ctrl+C arrives during the first wait for running jobs."""

    def wait(self, timeout=None):
        self.set()
        return super().wait(timeout)


def test_until_done_stops_cleanly_on_ctrl_c(db, thousand_tokens_a_line):
    sites = [f"cc{i}.de" for i in range(5)]
    for i, site in enumerate(sites):
        add_site(db, site, CODES[i])
    client = FakeClient()
    result = submit(db, sites, client, max_enqueued_tokens=3_000, until_done=True,
                    stop_event=_CtrlCWhileWaiting())
    loop = result.until_done
    # The job already submitted keeps running at Google: the run stays
    # running until a poll collects it, which then marks it stopped.
    assert (loop.status, loop.reason) == ("running", "interrupted")
    assert loop.reserved_usd > 0
    assert len(client.server.jobs) == 1
    (job_name,) = client.server.jobs
    client.server.complete(job_name)
    assert poll(db, client).finished_runs == [(result.run_id, "stopped")]
    assert _untouched(db, result.run_id, [s for s in sites
                                          if s not in results_of(db, result.run_id)])


def test_rounds_under_the_cap_in_the_estimate():
    assert batch.batch_rounds(10_000, 10_000, 3_000_000) == (450, 23, 23)
    assert batch.batch_rounds(10_000, 4_000, 400_000_000) == (10_000, 1, 3)
    assert batch.batch_rounds(0, 10_000, 3_000_000) == (0, 0, 0)
    assert batch.batch_rounds(500, 10_000, None) == (500, 1, 1)
    figures = {"max_enqueued_tokens": 3_000_000, "documents": 1_000,
               "round_docs": 450, "rounds": 3, "jobs": 3, "job_size": 10_000}
    text = "\n".join(batch.format_batch_rounds(
        figures, {"crawled_ok": 40_000, "uncrawled": 3_000}))
    assert "~450 documents per round" in text and "3 round(s)" in text
    assert "--until-done" in text
    assert "whole scope (~42,370 documents)" in text and "Tier 2" in text
    big = dict(figures, documents=42_000, rounds=94, jobs=94)
    assert "WARNING        94 rounds" in "\n".join(batch.format_batch_rounds(big))


def test_until_done_and_the_cap_are_checked_before_anything_runs(capsys):
    common = ["run", "--yes", "--budget-usd", "5", "--judge-model",
              "gemini-2.5-flash", "--thinking-budget", "0"]
    with pytest.raises(SystemExit) as exit_info:
        batch.main([*common, "--until-done"])
    assert exit_info.value.code == 2
    assert "--until-done needs --mode batch" in capsys.readouterr().err
    with pytest.raises(SystemExit) as exit_info:
        batch.main([*common, "--mode", "batch", "--max-enqueued-tokens", "500"])
    assert exit_info.value.code == 2


# =========================================================================
# One process per run (two connections, as two PCs)
# =========================================================================

@pytest.fixture()
def other_pc(source_database):
    """A second connection to the same database, as another PC's would be."""
    manager = Database({**source_database, "client_encoding": "UTF8",
                               "application_name": "other-pc"})
    assert manager.connect(quiet=True)
    yield manager
    manager.disconnect()


def test_a_second_run_of_the_same_configuration_is_refused(db, wz, other_pc):
    """Both would read the queue before either records a job: double pay."""
    sites = [f"lk{i}.de" for i in range(3)]
    for i, site in enumerate(sites):
        add_site(db, site, CODES[i])
    key = RunIdentity.of(BATCH_SETTINGS, RESOURCES).config_key()
    assert WzStore(other_pc).try_lock_wz_run(key)
    client = FakeClient()
    with pytest.raises(batch.RunBusy) as refused:
        submit(db, sites, client)
    message = str(refused.value)
    assert "another process is working on this run configuration" in message
    assert "other-pc" in message and f"pid {other_pc.conn.info.backend_pid}" in message
    # Refused before anything happened: no run, no upload, no note.
    assert client.server.uploads == [] and wz.list_wz_runs() == []
    # Another configuration (here: interactive) is another run, not blocked.
    classify(db, sites[:1], FakeClient())
    assert WzStore(other_pc).unlock_wz_run(key)
    first = submit(db, sites, client)
    assert first.submit.ok and len(client.server.jobs) == 1
    # run_batch let go of the lock when it returned, and a busy resume of
    # an existing run names it.
    assert WzStore(other_pc).try_lock_wz_run(key)
    with pytest.raises(batch.RunBusy, match=f"run {first.run_id} "):
        submit(db, sites, client)
    assert WzStore(other_pc).unlock_wz_run(key)


def test_two_pcs_submitting_at_once_send_each_document_once(source_database,
                                                            monkeypatch):
    """The race itself: the second submission starts while the first prepares."""
    first_db = _fresh(source_database)
    second_db = Database({**source_database, "client_encoding": "UTF8"})
    assert second_db.connect(quiet=True)
    try:
        sites = [f"race{i}.de" for i in range(4)]
        for i, site in enumerate(sites):
            add_site(first_db, site, CODES[i])
        server = FakeServer()
        outcome: dict[str, object] = {}
        prepare = batch.DocumentSource.prepare

        def slow_prepare(self, websites):
            # While the first PC prepares, the second one tries to start.
            if "second" not in outcome:
                outcome["second"] = "started"
                try:
                    outcome["second"] = submit(second_db, sites, FakeClient(server))
                except batch.RunBusy as exc:
                    outcome["second"] = exc
            return prepare(self, websites)

        monkeypatch.setattr(batch.DocumentSource, "prepare", slow_prepare)
        outcome["first"] = submit(first_db, sites, FakeClient(server))
        assert isinstance(outcome["second"], batch.RunBusy)
        assert outcome["first"].submit.ok
        lines = _uploaded_lines(server)
        assert len(lines) == len({line["key"] for line in lines}) == 4
    finally:
        second_db.disconnect()
        first_db.disconnect()


def test_a_poll_leaves_a_run_that_another_process_works_on_to_it(db, other_pc):
    sites = [f"lp{i}.de" for i in range(3)]
    for i, site in enumerate(sites):
        add_site(db, site, CODES[i])
    client = FakeClient()
    result = submit(db, sites, client)
    key = run_row(db, result.run_id)["config_key"]
    assert WzStore(other_pc).try_lock_wz_run(key)  # e.g. its --until-done between rounds
    (job_name,) = client.server.jobs
    client.server.complete(job_name)
    polled = poll(db, client)
    assert polled.coded == 3 and polled.finished_runs == []
    assert any("another process works on the run" in m for m in polled.messages)
    assert run_row(db, result.run_id)["status"] == "running"
    assert WzStore(other_pc).unlock_wz_run(key)
    # The holder finishes it; if it died first, the next run does.
    again = submit(db, sites, client)
    assert (again.submit.lines, run_row(db, result.run_id)["status"]) \
        == (0, "completed")


def _two_hours_on():
    from datetime import timedelta as _td

    return batch_jobs.datetime.now(batch_jobs.timezone.utc) + _td(hours=2)


@pytest.mark.parametrize("pause_in", ["upload", "create"])
def test_a_poll_never_releases_a_job_its_holder_is_still_creating(
        db, other_pc, monkeypatch, pause_in):
    """Review E8: the holder's PC sleeps for hours inside upload or create
    while another PC polls. Released, the job was created anyway: 6 lines at
    Google for 3 documents, and the paid answers never collected."""
    sites = [f"sl{i}.de" for i in range(3)]
    for i, site in enumerate(sites):
        add_site(db, site, CODES[i])
    server = FakeServer()
    client = FakeClient(server)
    polled = []

    def other_pc_polls():
        if not polled:
            polled.append(batch_jobs.poll_jobs(other_pc, FakeClient(server),
                                               now=_two_hours_on()))

    if pause_in == "upload":
        real_upload = client.files.upload

        def upload(*, file, config=None):
            other_pc_polls()
            return real_upload(file=file, config=config)

        monkeypatch.setattr(client.files, "upload", upload)
    else:
        real_create = client.batches.create

        def create(*, model, src, config=None):
            other_pc_polls()
            return real_create(model=model, src=src, config=config)

        monkeypatch.setattr(client.batches, "create", create)
    first = submit(db, sites, client)
    assert any("another process works on its run" in m
               for m in polled[0].messages)
    assert first.submit.ok and polled[0].released == 0
    assert submit(db, sites, client).submit.lines == 0  # nothing sent twice
    for name in list(server.jobs):
        server.complete(name)
    poll(db, client)
    keys = [line["key"] for name in server.jobs
            for line in server.input_lines(name)]
    assert len(server.jobs) == 1 and len(keys) == len(set(keys)) == 3
    assert run_row(db, first.run_id)["sites_coded"] == 3


def test_an_orphan_is_recovered_only_when_nobody_holds_its_run(db, wz, other_pc,
                                                             monkeypatch):
    import httpx

    sites = [f"or{i}.de" for i in range(2)]
    for i, site in enumerate(sites):
        add_site(db, site, CODES[i])
    client = FakeClient()

    def lost(*, model, src, config=None):
        raise httpx.ReadTimeout("no answer")  # Google never got it

    real_create = client.batches.create
    monkeypatch.setattr(client.batches, "create", lost)
    result = submit(db, sites, client)
    assert result.submit.jobs[0].state == batch_jobs.UPLOADED
    monkeypatch.setattr(client.batches, "create", real_create)
    key = run_row(db, result.run_id)["config_key"]
    assert WzStore(other_pc).try_lock_wz_run(key)
    held = batch_jobs.poll_jobs(db, client, now=_two_hours_on())
    assert held.released == 0
    assert len(wz.get_wz_open_batch_websites(result.run_id)) == 2
    assert WzStore(other_pc).unlock_wz_run(key)
    freed = batch_jobs.poll_jobs(db, client, now=_two_hours_on())
    assert freed.released == 2 and wz.get_wz_open_batch_websites(result.run_id) == {}


@pytest.mark.parametrize("released_in", ["upload", "create"])
def test_a_job_released_while_it_is_submitted_is_not_brought_back(
        db, wz, other_pc, monkeypatch, released_in):
    """'batch abandon' from another PC while the submitter uploads or creates."""
    sites = [f"rl{i}.de" for i in range(2)]
    for i, site in enumerate(sites):
        add_site(db, site, CODES[i])
    server = FakeServer()
    client = FakeClient(server)

    def abandon_it():
        (job,) = WzStore(other_pc).get_wz_batch_jobs(unresolved_only=True)
        batch_jobs.abandon_job(other_pc, str(job["id"]))

    if released_in == "upload":
        real_upload = client.files.upload

        def upload(*, file, config=None):
            uploaded = real_upload(file=file, config=config)
            abandon_it()
            return uploaded

        monkeypatch.setattr(client.files, "upload", upload)
    else:
        real_create = client.batches.create

        def create(*, model, src, config=None):
            abandon_it()
            return real_create(model=model, src=src, config=config)

        monkeypatch.setattr(client.batches, "create", create)
    summary = submit(db, sites, client).submit
    (job,) = summary.jobs
    assert job.state == batch_jobs.ABANDONED and "another process" in job.error
    row = wz.get_wz_batch_jobs(run_id=summary.run_id)[0]
    assert row["resolved_at"] is not None
    if released_in == "upload":
        assert server.jobs == {} and len(server.deleted) == 1
    else:
        (name,) = server.jobs
        assert server.jobs[name]["state"] == "JOB_STATE_CANCELLING"
        assert (row["job_name"], row["state"]) == (name, "JOB_STATE_CANCELLING")
    assert wz.get_wz_open_batch_websites(summary.run_id) == {}
    assert summary.waiting == 2 and results_of(db, summary.run_id) == {}


# =========================================================================
# The Gemini entries of the AI list (GeminiKeys)
# =========================================================================

class _FakeClock:
    """Epoch seconds that move only when someone sleeps."""

    def __init__(self) -> None:
        self.now = 1_800_000_000.0
        self.sleeps: list[float] = []

    def __call__(self) -> float:
        return self.now

    def sleep(self, seconds: float) -> None:
        self.sleeps.append(seconds)
        self.now += seconds


def _daily_quota():
    from google.genai import errors

    return errors.ClientError(429, {"error": {"code": 429, "details": [
        {"@type": "type.googleapis.com/google.rpc.QuotaFailure",
         "violations": [{"quotaId": "GenerateRequestsPerDayPerProjectPerModel"}]}]}})


def _minute_limit(delay: str = "7s"):
    from google.genai import errors

    return errors.ClientError(429, {"error": {"code": 429, "details": [
        {"@type": "type.googleapis.com/google.rpc.QuotaFailure",
         "violations": [{"quotaId": "GenerateRequestsPerMinutePerProjectPerModel"}]},
        {"@type": "type.googleapis.com/google.rpc.RetryInfo", "retryDelay": delay}]}})


ENTRY_A = make_entry(1, "gemini", "AIzaSyntheticWzKeyA1", "gemini-test-model", "Konto A")
ENTRY_B = make_entry(2, "gemini", "AIzaSyntheticWzKeyB2", "gemini-test-model", "Konto B")
ENTRY_C = make_entry(3, "gemini", "AIzaSyntheticWzKeyC3", "gemini-test-model", "Konto C")


def _keys(clients: dict, order=(ENTRY_A, ENTRY_B), clock: _FakeClock | None = None):
    """GeminiKeys over synthetic entries whose clients are fakes, on fake time."""
    clock = clock or _FakeClock()
    entries = [replace(entry, number=n) for n, entry in enumerate(order, 1)]
    return GeminiKeys(FailoverList(entries, clock=clock, jitter=lambda _s: 0.0),
                      clients={entry.id: clients[entry.id] for entry in order},
                      clock=clock, sleep=clock.sleep)


def _failing_create(client: FakeClient, *errors_first: Exception) -> list[str]:
    """Make ``create`` raise *errors_first* one by one; returns the calls."""
    calls: list[str] = []
    real_create = client.batches.create
    pending = list(errors_first)

    def create(*, model, src, config=None):
        calls.append(src)
        if pending:
            raise pending.pop(0)
        return real_create(model=model, src=src, config=config)

    client.batches.create = create
    return calls


def _counting_get(client: FakeClient) -> list[str]:
    reads: list[str] = []
    real_get = client.batches.get

    def get(*, name, config=None):
        reads.append(name)
        return real_get(name=name, config=config)

    client.batches.get = get
    return reads


def test_a_job_created_on_entry_2_is_collected_with_entry_2_after_a_reorder(db, wz):
    """After the reorder the creating entry is NOT first: only its key is asked."""
    sites = [f"k2{i}.de" for i in range(3)]
    for i, site in enumerate(sites):
        add_site(db, site, CODES[i])
    first, second, third = FakeClient(), FakeClient(), FakeClient()
    _failing_create(first, _daily_quota())
    clients = {ENTRY_A.id: first, ENTRY_B.id: second, ENTRY_C.id: third}
    result = submit(db, sites, _keys(clients, order=(ENTRY_A, ENTRY_B, ENTRY_C)))
    assert result.submit.ok and first.server.jobs == {} and third.server.jobs == {}
    (job,) = wz.get_wz_batch_jobs(run_id=result.run_id)
    assert job["key_fp"] == key_fingerprint(ENTRY_B.api_key)
    assert len(first.server.deleted) == 1 and first.server.files == {}  # its upload

    reads = [_counting_get(client) for client in (first, second, third)]
    (remote,) = second.server.jobs
    second.server.complete(remote)
    summary = batch_jobs.poll_jobs(
        db, _keys(clients, order=(ENTRY_C, ENTRY_A, ENTRY_B)))
    assert summary.coded == 3
    assert reads == [[], [remote], []]  # entries 1 and 2 of the new order never asked


def test_a_create_is_never_sent_twice_across_a_crash(db, wz):
    """A 503 on entry 1: no second create, not even on entry 2; the poll finds it."""
    from google.genai import errors
    from datetime import timedelta as _td

    add_site(db, "cr.de", CODES[0])
    first, second = FakeClient(), FakeClient()
    calls_a = _failing_create(first)
    calls_b = _failing_create(second)
    real = first.batches.create

    def create_then_lose_answer(*, model, src, config=None):
        real(model=model, src=src, config=config)
        raise errors.ServerError(503, {"error": {"code": 503, "status": "UNAVAILABLE"}})

    first.batches.create = create_then_lose_answer
    clients = {ENTRY_A.id: first, ENTRY_B.id: second}
    result = submit(db, ["cr.de"], _keys(clients))
    (job,) = result.submit.jobs
    assert job.state == batch_jobs.UPLOADED and "503" in job.error
    assert calls_b == [] and len(first.server.jobs) == 1
    assert wz.get_wz_batch_jobs(run_id=result.run_id)[0]["key_fp"] == key_fingerprint(
        ENTRY_A.api_key)

    # The app restarts: a new process, a new list in another order.
    later = batch_jobs.datetime.now(batch_jobs.timezone.utc) + _td(hours=2)
    batch_jobs.poll_jobs(db, _keys(clients, order=(ENTRY_B, ENTRY_A)), now=later)
    (remote,) = first.server.jobs
    assert wz.get_wz_batch_jobs(run_id=result.run_id)[0]["job_name"] == remote
    assert len(calls_a) == 1 and calls_b == [] and second.server.jobs == {}


def test_every_entry_at_its_daily_quota_halts_with_the_earliest_reset(db, wz):
    from shared.i18n import get_i18n
    from shared.llm.failover import next_gemini_reset

    add_site(db, "pd.de", CODES[0])
    first, second = FakeClient(), FakeClient()
    _failing_create(first, _daily_quota())
    _failing_create(second, _daily_quota())
    clock = _FakeClock()
    i18n = get_i18n()
    previous = i18n.current_language
    i18n.set_language("de")
    try:
        result = submit(db, ["pd.de"], _keys({ENTRY_A.id: first, ENTRY_B.id: second},
                                             clock=clock))
    finally:
        i18n.set_language(previous)
    halt = result.submit.halt
    assert isinstance(halt, batch.QuotaDayHalt) and halt.status == "quota_exhausted"
    assert halt.reset_at == next_gemini_reset(clock.now)
    at = datetime.fromtimestamp(halt.reset_at).strftime("%H:%M")
    assert halt.reason == (f"WZ-Analyse angehalten: Alle Gemini-Einträge haben ihr "
                           f"Tageslimit erreicht. Ab {at} Uhr erneut starten.")
    assert result.submit.jobs[0].state == batch_jobs.QUOTA_REFUSED
    assert _untouched(db, result.run_id, ["pd.de"])
    assert clock.sleeps == []


def test_a_minute_limit_waits_the_servers_retry_delay(db, wz):
    add_site(db, "rd.de", CODES[0])
    only = FakeClient()
    calls = _failing_create(only, _minute_limit("7s"))
    clock = _FakeClock()
    keys = _keys({ENTRY_A.id: only}, order=(ENTRY_A,), clock=clock)
    result = submit(db, ["rd.de"], keys)
    assert result.submit.ok and len(calls) == 2
    assert sum(clock.sleeps) == pytest.approx(7.0, abs=0.01)
    assert len(only.server.uploads) == 1  # the same upload, asked again


def test_embeddings_halt_on_the_daily_quota_and_stop_ends_their_wait():
    first, second = FakeClient(), FakeClient()

    def refuse(**_kwargs):
        raise _daily_quota()

    first.models.embed_content = second.models.embed_content = refuse
    keys = _keys({ENTRY_A.id: first, ENTRY_B.id: second})
    embedder = GeminiEmbedder("", RESOURCES.embedding_config, client=first)
    source = batch.DocumentSource(SimpleNamespace(), 1, SETTINGS, RESOURCES, embedder,
                                  batch.Ledger(1.0), keys=keys)
    with pytest.raises(batch.QuotaDayHalt):
        source._embed(["Text"], batch.ChunkPlan())

    stop = threading.Event()
    clock = _FakeClock()
    only = FakeClient()
    asked: list[int] = []

    def limited(**_kwargs):
        asked.append(1)
        raise _minute_limit("30s")

    only.models.embed_content = limited
    clock.sleep = lambda _seconds: stop.set()  # Stop during the wait
    keys = GeminiKeys(FailoverList([ENTRY_A], clock=clock, jitter=lambda _s: 0.0),
                      clients={ENTRY_A.id: only}, clock=clock, sleep=clock.sleep)
    source = batch.DocumentSource(SimpleNamespace(), 1, SETTINGS, RESOURCES, embedder,
                                  batch.Ledger(1.0), stop_event=stop, keys=keys)
    with pytest.raises(batch.Halt) as halted:
        source._embed(["Text"], batch.ChunkPlan())
    assert (halted.value.status, halted.value.reason) == ("stopped", "interrupted")
    assert asked == [1]


def test_without_a_gemini_entry_the_wz_analysis_does_not_start():
    from shared.app_config import AppConfig

    settings = AppConfig.model_validate({"llm": {"entries": [
        {"provider": "openai", "api_key": "sk-synthetic-0001", "model": "gpt-6-luna"}]}})
    with pytest.raises(NoGeminiEntry, match="WZ"):
        GeminiKeys.from_settings(settings)


def test_an_old_job_without_a_key_is_found_with_the_entry_that_has_it(db, wz):
    from google.genai import errors

    add_site(db, "ol.de", CODES[0])
    first, second = FakeClient(), FakeClient()
    clients = {ENTRY_A.id: first, ENTRY_B.id: second}
    result = submit(db, ["ol.de"], _keys(clients))
    (job,) = wz.get_wz_batch_jobs(run_id=result.run_id)
    wz.update_wz_batch_job(job["id"], {"key_fp": None})  # recorded before 0002

    def not_here(*, name, config=None):
        raise errors.ClientError(404, {"error": {"code": 404, "status": "NOT_FOUND"}})

    second.batches.get = not_here
    batch_jobs.poll_jobs(db, _keys(clients, order=(ENTRY_B, ENTRY_A)))
    assert wz.get_wz_batch_jobs(run_id=result.run_id)[0]["key_fp"] == key_fingerprint(
        ENTRY_A.api_key)


# =========================================================================
# The cost table
# =========================================================================

def test_gemini_2_5_flash_only_reads_old_runs(db, wz):
    old = JudgeSettings(model="gemini-2.5-flash", thinking_budget=0)
    assert old.price == batch.JUDGE_MODELS["gemini-2.5-flash"].standard  # old runs price
    add_site(db, "old.de", CODES[0])
    with pytest.raises(ValueError, match="gemini-3.5-flash-lite"):
        classify(db, ["old.de"], FakeClient(), settings=old)
    # A run that exists already is resumed: its jobs are read and priced.
    identity = RunIdentity.of(old, RESOURCES)
    wz.get_or_create_wz_run(identity.config_key(), identity.run_fields())
    assert batch.ensure_run(db, identity, "resume", "test-pc")[1] is False


def test_gemini_3_5_flash_lite_has_the_gemini_3_controls():
    spec = batch.JUDGE_MODELS["gemini-3.5-flash-lite"]
    assert (spec.thinking_budget, spec.sampling) == (False, False)
    assert spec.thinking_levels == batch.THINKING_LEVELS
    assert spec.replaced_by is None
    with pytest.raises(ValueError):
        JudgeSettings(model="gemini-3.5-flash-lite", thinking_budget=0).check()
    assert "2026-12-08" in batch.PRICE_SOURCE


def test_a_job_whose_key_left_the_list_says_to_add_it_and_restart(db, wz):
    """The WZ service reads its settings once: adding the key back needs a restart."""
    add_site(db, "gone.de", CODES[0])
    first, second = FakeClient(), FakeClient()
    result = submit(db, ["gone.de"], _keys({ENTRY_A.id: first, ENTRY_B.id: second}))
    assert result.submit.ok
    summary = batch_jobs.poll_jobs(db, _keys({ENTRY_B.id: second}, order=(ENTRY_B,)))
    (message,) = [m for m in summary.messages if "not in the AI list" in m]
    assert "add it again under Settings > AI" in message
    assert "restart the WZ analysis" in message
    assert summary.pending == 1

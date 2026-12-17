"""The night batch (Gemini Batch API) on the ordered entry list.

``batches.create`` is sent once, never retried: a 4xx answer means nothing
was created, a 5xx or a transport failure leaves the outcome unknown, so the
chunk is parked under its display name and the next Collect looks the job up
instead of paying for it twice. Every job remembers the fingerprint of the
key that created it and is collected with that entry. A Stop during a retry
wait sends nothing more. Keys, jobs and files are synthetic; nothing is sent.
"""

from __future__ import annotations

import json
from types import SimpleNamespace

import httpx
import pytest
from google.genai import errors as genai_errors

from shared.llm.failover import key_fingerprint, make_entry
from workers import batch_enrichment_worker as bew
from workers.unified_enrichment_worker import UnifiedEnrichmentConfig

ENTRY_1 = make_entry(1, "gemini", "AIzaSyntheticBatch01", "gemini-test-model", "Konto 1")
ENTRY_2 = make_entry(2, "gemini", "AIzaSyntheticBatch02", "gemini-test-model", "Konto 2")


class FakeBatchAPI:
    """One key's project: uploads, jobs, and the errors ``create`` raises first."""

    def __init__(self, key: str, create_errors: list[Exception] | None = None,
                 listed: list[str] | None = None, owned: set[str] | None = None) -> None:
        self.key = key
        # Jobs of this project; None: every job (a 404 for the others).
        self.owned = owned
        self.create_errors = list(create_errors or [])
        self.created: list[dict] = []
        self.polled: list[str] = []
        self.listed = list(listed or [])
        self.files = SimpleNamespace(upload=self._upload)
        self.batches = SimpleNamespace(create=self._create, get=self._get, list=self._list)

    def _upload(self, **kwargs: object) -> SimpleNamespace:
        return SimpleNamespace(name=f"files/{len(self.created)}")

    def _create(self, **kwargs: object) -> SimpleNamespace:
        self.created.append(kwargs)
        if self.create_errors:
            raise self.create_errors.pop(0)
        return SimpleNamespace(name=f"batches/{len(self.created)}")

    def _get(self, name: str) -> SimpleNamespace:
        self.polled.append(name)
        if self.owned is not None and name not in self.owned:
            raise genai_errors.ClientError(404, {"error": {"code": 404, "status": "NOT_FOUND"}})
        return SimpleNamespace(name=name, state="JOB_STATE_RUNNING")

    def _list(self, **_kwargs: object):
        return iter(SimpleNamespace(name=f"batches/found-{n}", display_name=display)
                    for n, display in enumerate(self.listed))


@pytest.fixture
def projects(monkeypatch, tmp_path):
    """One fake Batch API per key; sessions live in tmp_path."""
    apis: dict[str, FakeBatchAPI] = {}

    def client(api_key: str) -> FakeBatchAPI:
        return apis.setdefault(api_key, FakeBatchAPI(api_key))

    monkeypatch.setattr(bew, "batch_client", client)
    monkeypatch.setattr(bew, "sessions_dir", lambda: tmp_path)
    return apis


def _worker(cls=bew.BatchSubmitWorker, entries=(ENTRY_1, ENTRY_2)) -> SimpleNamespace:
    reprobed: list[int] = []
    llm = SimpleNamespace(entries=SimpleNamespace(
        entries=list(entries), reprobe=lambda: reprobed.append(1) or 0),
        privacy_filter=lambda: False)
    worker = cls(UnifiedEnrichmentConfig(llm=llm), None)
    seen = SimpleNamespace(worker=worker, log=[], reprobed=reprobed)
    worker.log_line.connect(seen.log.append)
    return seen


def _session(tmp_path, chunks: int = 1) -> dict:
    files = []
    for n in range(chunks):
        path = tmp_path / f"chunk_r1_{n}.jsonl"
        path.write_text(bew.build_jsonl_line(f"hp-{n}", "Prompt") + "\n", encoding="utf-8")
        files.append(str(path))
    return {"file": str(tmp_path / "session_1.json"), "phase": "round1_submitted",
            "jobs": [], "pending_files": files, "model": "gemini-test-model",
            "companies": {}}


def _submit(seen: SimpleNamespace, session: dict) -> bool:
    client = seen.worker._make_client()
    return seen.worker._submit_pending_files(client, session, {})


# --------------------------------------------------------------------------- #
# Submit: batches.create once
# --------------------------------------------------------------------------- #

def test_a_created_job_remembers_the_key_that_created_it(projects, tmp_path):
    seen, session = _worker(), _session(tmp_path)
    assert _submit(seen, session) is True
    fingerprint = key_fingerprint(ENTRY_1.api_key)
    assert session["jobs"] == [{"name": "batches/1", "key_fp": fingerprint}]
    assert session["pending_files"] == []
    assert ENTRY_1.api_key not in json.dumps(session)
    assert list(projects) == [ENTRY_1.api_key]


@pytest.mark.parametrize("error", [
    genai_errors.ServerError(503, {"error": {"code": 503, "status": "UNAVAILABLE"}}),
    genai_errors.ServerError(500, {"error": {"code": 500, "status": "INTERNAL"}}),
    httpx.ReadTimeout("synthetic"),
    httpx.RemoteProtocolError("synthetic"),
])
def test_an_unknown_create_outcome_is_parked_not_sent_again(projects, tmp_path, error):
    seen, session = _worker(), _session(tmp_path, chunks=2)
    projects[ENTRY_1.api_key] = FakeBatchAPI(ENTRY_1.api_key, [error])
    chunk = session["pending_files"][0]
    assert _submit(seen, session) is False
    api = projects[ENTRY_1.api_key]
    assert len(api.created) == 1
    display_name = api.created[0]["config"]["display_name"]
    assert session["create_unknown"] == {
        display_name: {"file": chunk, "key_fp": key_fingerprint(ENTRY_1.api_key)}}
    assert chunk not in session["pending_files"]
    assert session["jobs"] == []
    saved = json.loads(open(session["file"], encoding="utf-8").read())
    assert display_name in saved["create_unknown"]


@pytest.mark.parametrize("code", [400, 403, 429])
def test_a_4xx_create_created_nothing_and_the_chunk_stays(projects, tmp_path, code):
    seen, session = _worker(), _session(tmp_path)
    error = genai_errors.ClientError(code, {"error": {"code": code, "status": "X"}})
    projects[ENTRY_1.api_key] = FakeBatchAPI(ENTRY_1.api_key, [error])
    chunk = session["pending_files"][0]
    assert _submit(seen, session) is False
    assert len(projects[ENTRY_1.api_key].created) == 1
    assert session["pending_files"] == [chunk]
    assert not session.get("create_unknown")


def test_an_app_exit_during_create_leaves_the_job_to_be_looked_up(projects, tmp_path):
    """The session on disk names the job before the create is sent."""
    seen, session = _worker(), _session(tmp_path)
    on_disk: list[dict] = []

    class Killed(BaseException):
        pass

    def create(**kwargs: object) -> None:
        on_disk.append(json.loads(open(session["file"], encoding="utf-8").read()))
        raise Killed  # the app is closed while the request is in flight

    api = projects.setdefault(ENTRY_1.api_key, FakeBatchAPI(ENTRY_1.api_key))
    api.batches.create = create
    with pytest.raises(Killed):
        _submit(seen, session)
    [saved] = on_disk
    [display_name] = saved["create_unknown"]
    assert saved["pending_files"] == []

    restarted = _worker(bew.BatchCollectWorker)
    reloaded = bew.load_open_session()
    projects[ENTRY_1.api_key] = FakeBatchAPI(ENTRY_1.api_key, listed=[display_name])
    restarted.worker._resolve_unknown_creates(reloaded)
    restarted.worker._submit_pending_files(restarted.worker._make_client(), reloaded, {})
    assert projects[ENTRY_1.api_key].created == []
    assert reloaded["jobs"][0]["name"] == "batches/found-0"


def test_a_refused_create_puts_the_chunk_back_in_its_place(projects, tmp_path):
    seen, session = _worker(), _session(tmp_path, chunks=2)
    error = genai_errors.ClientError(400, {"error": {"code": 400, "status": "X"}})
    projects[ENTRY_1.api_key] = FakeBatchAPI(ENTRY_1.api_key, [error])
    chunks = list(session["pending_files"])
    _submit(seen, session)
    assert session["pending_files"] == chunks
    assert bew.load_open_session()["create_unknown"] == {}


def test_display_names_are_unique_per_create(projects, tmp_path):
    seen, session = _worker(), _session(tmp_path, chunks=2)
    _submit(seen, session)
    names = [call["config"]["display_name"] for call in projects[ENTRY_1.api_key].created]
    assert len(set(names)) == 2


@pytest.mark.parametrize("cls", [bew.BatchSubmitWorker, bew.BatchCollectWorker])
def test_submit_and_collect_try_rejected_entries_again(projects, cls):
    seen = _worker(cls)
    seen.worker._make_client()
    assert seen.reprobed == [1]


def test_without_any_entry_nothing_is_submitted_and_text_11_says_why(projects):
    from shared.i18n import tr
    from shared.i18n_keys import K

    seen = _worker(entries=())
    assert seen.worker._make_client() is None
    assert tr(K.common.ai_no_entries) in seen.log
    assert projects == {}


def test_without_a_gemini_entry_nothing_is_submitted_and_text_13_says_why(projects):
    from shared.i18n import tr
    from shared.i18n_keys import K

    luna = make_entry(1, "openai", "sk-synthetic-0001", "gpt-6-luna", "Luna")
    seen = _worker(entries=(luna,))
    assert seen.worker._make_client() is None
    assert tr(K.common.ai_needs_gemini_entry,
              task=tr(K.common.ai_task_batch_enrichment)) in seen.log
    assert projects == {}


# --------------------------------------------------------------------------- #
# Collect: the unknown creates, the creating key
# --------------------------------------------------------------------------- #

def _parked(tmp_path, entry=ENTRY_1) -> dict:
    session = _session(tmp_path)
    chunk = session["pending_files"].pop()
    session["create_unknown"] = {"chunk-a1b2": {"file": chunk,
                                                "key_fp": key_fingerprint(entry.api_key)}}
    return session


def test_collect_finds_a_job_whose_create_answer_was_lost(projects, tmp_path):
    seen, session = _worker(bew.BatchCollectWorker), _parked(tmp_path)
    projects[ENTRY_1.api_key] = FakeBatchAPI(ENTRY_1.api_key, listed=["other", "chunk-a1b2"])
    seen.worker._resolve_unknown_creates(session)
    assert session["jobs"] == [{"name": "batches/found-1",
                                "key_fp": key_fingerprint(ENTRY_1.api_key)}]
    assert session["create_unknown"] == {} and session["pending_files"] == []
    assert projects[ENTRY_1.api_key].created == []


def test_collect_submits_the_chunk_again_when_the_job_provably_does_not_exist(
    projects, tmp_path
):
    seen, session = _worker(bew.BatchCollectWorker), _parked(tmp_path)
    chunk = session["create_unknown"]["chunk-a1b2"]["file"]
    projects[ENTRY_1.api_key] = FakeBatchAPI(ENTRY_1.api_key, listed=["other"])
    seen.worker._resolve_unknown_creates(session)
    assert session["pending_files"] == [chunk]
    assert session["create_unknown"] == {} and session["jobs"] == []


def test_a_truncated_or_failed_listing_leaves_the_create_unknown(projects, tmp_path, monkeypatch):
    seen, session = _worker(bew.BatchCollectWorker), _parked(tmp_path)
    monkeypatch.setattr(bew, "find_batch_job", lambda *_a, **_kw: (None, False))
    seen.worker._resolve_unknown_creates(session)
    assert list(session["create_unknown"]) == ["chunk-a1b2"]

    def broken(*_args: object, **_kwargs: object) -> None:
        raise genai_errors.ServerError(503, {"error": {"code": 503}})

    monkeypatch.setattr(bew, "find_batch_job", broken)
    seen.worker._resolve_unknown_creates(session)
    assert list(session["create_unknown"]) == ["chunk-a1b2"]
    assert session["pending_files"] == []


def test_a_job_is_polled_with_the_entry_that_created_it(projects):
    """Entry 2 created the job; the list was reordered since, entry 1 must not poll it."""
    seen = _worker(bew.BatchCollectWorker, entries=(ENTRY_1, ENTRY_2))
    job = {"name": "batches/7", "key_fp": key_fingerprint(ENTRY_2.api_key)}
    seen.worker._client_for_job(job).batches.get(name=job["name"])
    assert projects[ENTRY_2.api_key].polled == ["batches/7"]
    assert ENTRY_1.api_key not in projects


def test_a_job_whose_key_left_the_list_is_not_polled_with_another(projects):
    seen = _worker(bew.BatchCollectWorker, entries=(ENTRY_1,))
    job = {"name": "batches/7", "key_fp": key_fingerprint(ENTRY_2.api_key)}
    assert seen.worker._client_for_job(job) is None
    assert projects == {}


def _old_session(tmp_path) -> dict:
    """A session written before key fingerprints: its job carries a name only."""
    session = {"file": str(tmp_path / "session_20261201_200000.json"),
               "phase": "round1_submitted", "jobs": [{"name": "batches/old"}],
               "pending_files": [], "model": "gemini-test-model", "companies": {}}
    bew.save_session(session)
    return session


def test_an_old_job_is_found_with_the_entry_whose_project_has_it(projects, tmp_path):
    """Regression: Submit used to use api_keys[0], which need not be entry 1."""
    _old_session(tmp_path)
    projects[ENTRY_1.api_key] = FakeBatchAPI(ENTRY_1.api_key, owned=set())
    projects[ENTRY_2.api_key] = FakeBatchAPI(ENTRY_2.api_key, owned={"batches/old"})
    seen = _worker(bew.BatchCollectWorker)
    stats: dict = {}
    seen.worker._prompts = {"x": "y"}
    seen.worker._load_prompts = lambda: True
    seen.worker._run_collect(stats)
    assert "error" not in stats and stats["state"].startswith("1 running")
    assert projects[ENTRY_2.api_key].polled == ["batches/old"]
    saved = bew.load_open_session()
    assert saved["jobs"] == [{"name": "batches/old", "key_fp": key_fingerprint(ENTRY_2.api_key)}]
    projects[ENTRY_1.api_key].polled.clear()
    seen.worker._run_collect({})
    assert projects[ENTRY_1.api_key].polled == []


def test_an_old_job_no_entry_can_see_waits_and_is_named(projects, tmp_path):
    _old_session(tmp_path)
    for entry in (ENTRY_1, ENTRY_2):
        projects[entry.api_key] = FakeBatchAPI(entry.api_key, owned=set())
    seen = _worker(bew.BatchCollectWorker)
    seen.worker._load_prompts = lambda: True
    stats: dict = {}
    seen.worker._run_collect(stats)
    assert "error" not in stats
    assert any("batches/old" in line for line in seen.log)
    assert "key_fp" not in bew.load_open_session()["jobs"][0]


class RateLimitedBatchAPI(FakeBatchAPI):
    """A project that has the job but answers ``batches.get`` with a 429 first."""

    def __init__(self, key: str, owned: set[str]) -> None:
        super().__init__(key, owned=owned)
        self.limited = 1

    def _get(self, name: str) -> SimpleNamespace:
        if self.limited:
            self.limited -= 1
            self.polled.append(name)
            raise genai_errors.ClientError(429, {"error": {
                "code": 429, "status": "RESOURCE_EXHAUSTED", "details": [
                    {"@type": "type.googleapis.com/google.rpc.QuotaFailure",
                     "violations": [{"quotaId": "PerMinute"}]}]}})
        return super()._get(name)


def test_a_rate_limit_in_the_old_job_lookup_waits_for_the_next_collect(projects, tmp_path):
    """A 429 is no proof that this entry's project lacks the job."""
    _old_session(tmp_path)
    projects[ENTRY_1.api_key] = RateLimitedBatchAPI(ENTRY_1.api_key, owned={"batches/old"})
    projects[ENTRY_2.api_key] = FakeBatchAPI(ENTRY_2.api_key, owned=set())
    seen = _worker(bew.BatchCollectWorker)
    seen.worker._load_prompts = lambda: True
    stats: dict = {}
    seen.worker._run_collect(stats)
    assert "error" not in stats and stats["state"].startswith("1 running")
    assert projects[ENTRY_2.api_key].polled == []  # the lookup did not move on
    assert not any("removed" in line for line in seen.log)
    assert any("batches/old" in line and "rate limit" in line for line in seen.log)
    assert "key_fp" not in bew.load_open_session()["jobs"][0]
    seen.worker._run_collect({})  # next Collect: the same entry again
    assert bew.load_open_session()["jobs"][0]["key_fp"] == key_fingerprint(ENTRY_1.api_key)
    assert projects[ENTRY_2.api_key].polled == []


@pytest.mark.parametrize("code", [400, 500])
def test_only_not_found_or_permission_moves_the_lookup_on(projects, tmp_path, code):
    class Failing(FakeBatchAPI):
        def _get(self, name: str) -> SimpleNamespace:
            raise genai_errors.APIError(code, {"error": {"code": code}})

    _old_session(tmp_path)
    projects[ENTRY_1.api_key] = Failing(ENTRY_1.api_key)
    projects[ENTRY_2.api_key] = FakeBatchAPI(ENTRY_2.api_key, owned={"batches/old"})
    seen = _worker(bew.BatchCollectWorker)
    seen.worker._api_call = lambda _what, fn, *args, **kwargs: fn(*args, **kwargs)
    with pytest.raises(genai_errors.APIError):
        seen.worker._poll_job({"name": "batches/old"})
    assert projects[ENTRY_2.api_key].polled == []


# --------------------------------------------------------------------------- #
# The retry of the other Batch API calls
# --------------------------------------------------------------------------- #

def test_stop_during_a_retry_wait_sends_nothing_more(monkeypatch):
    running = {"value": True}
    calls: list[int] = []

    def down() -> None:
        calls.append(1)
        raise genai_errors.ServerError(503, {"error": {"code": 503, "status": "UNAVAILABLE"}})

    monkeypatch.setattr(bew.time, "sleep", lambda _s: running.update(value=False))
    with pytest.raises(genai_errors.ServerError):
        bew.api_call_with_retry(down, is_running=lambda: running["value"], delays=(5, 5))
    assert calls == [1]


def test_a_message_that_looks_like_a_5xx_is_not_retried(monkeypatch):
    """The kind comes from the error type and code, never from the text."""
    monkeypatch.setattr(bew.time, "sleep", lambda _s: None)
    calls: list[int] = []

    def fails() -> None:
        calls.append(1)
        raise RuntimeError("503 UNAVAILABLE in a message")

    with pytest.raises(RuntimeError):
        bew.api_call_with_retry(fails, delays=(0, 0))
    assert calls == [1]


def test_the_chunk_of_an_unknown_create_survives_the_cleanup(projects, tmp_path):
    parked = tmp_path / "requests_r1_1.jsonl"
    stale = tmp_path / "requests_r1_2.jsonl"
    for path in (parked, stale):
        path.write_text("{}\n", encoding="utf-8")
    session = {"pending_files": [], "create_unknown": {"x": {"file": str(parked),
                                                              "key_fp": "f"}}}
    assert bew.cleanup_stale_chunks(session)[0] == 1
    assert parked.exists() and not stale.exists()

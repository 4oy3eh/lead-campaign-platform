"""The privacy filter in the night batch (Gemini Batch API).

With ``llm.privacy_filter`` on, every request line is filtered before it is
written to a JSONL chunk: the homepage request (``hp-``) under ``FULL_HTML``,
the Impressum and form request (``ic-``, ``ic2-``) under ``MINIMISE``, the
firm's own name as ``keep``. The chunk files on disk, and so what is
uploaded, never hold the removed values. With the switch on and the filter
unavailable nothing is scraped or submitted, and the run stops with its
stop text. With the switch off nothing changes.

Answers are never restored: the placeholder maps are not kept between
submit and collect. A value of an answer that still holds a placeholder is
dropped instead, a form with one is dropped whole. The pages are the
synthetic fixture of ``test/fixtures/pii_de/html_pages.py``; keys and jobs
are fake, nothing is sent.
"""

from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace

import pytest

from shared.i18n import get_i18n, tr
from shared.i18n_keys import K
from shared.llm import pii
from test.fixtures.pii_de.html_pages import CONTACT, FIRM, IMPRESSUM, TEAM
from test.test_batch_enrichment_llm import ENTRY_1, FakeBatchAPI
from workers import batch_enrichment_worker as bew
from workers.unified_enrichment_worker import UnifiedEnrichmentConfig

HOME = "https://zimmerei-lindenhof.example"
PAGES = {HOME: TEAM, f"{HOME}/impressum": IMPRESSUM, f"{HOME}/kontakt": CONTACT}


def _values(doc, kinds: str) -> list[str]:
    """The marked values of *doc* of the given kinds (``PETIK``)."""
    return [span.value for span in doc.parse()[1] if span.kind in kinds]


class UploadingAPI(FakeBatchAPI):
    """Keeps the text of every file uploaded, read at the moment of upload."""

    def __init__(self, key: str) -> None:
        super().__init__(key)
        self.uploaded: list[str] = []

    def _upload(self, **kwargs: object) -> SimpleNamespace:
        self.uploaded.append(Path(str(kwargs["file"])).read_text(encoding="utf-8"))
        return super()._upload(**kwargs)


@pytest.fixture
def batch(monkeypatch, tmp_path):
    """One fake Batch API, sessions in tmp_path, the fixture pages as the web."""
    from shared import http_fetcher

    api = UploadingAPI(ENTRY_1.api_key)
    monkeypatch.setattr(bew, "batch_client", lambda _key: api)
    monkeypatch.setattr(bew, "sessions_dir", lambda: tmp_path)
    monkeypatch.setattr(http_fetcher, "fetch_with_redirect_info", lambda url, timeout=15:
                        SimpleNamespace(html=PAGES[url].parse()[0], final_url=url))
    monkeypatch.setattr(http_fetcher, "fetch_raw_html", lambda url, timeout=15:
                        PAGES[url].parse()[0] if url in PAGES else None)
    return SimpleNamespace(api=api, dir=tmp_path)


class FakeDB:
    """The one repository call of the submit, and no dedicated connection."""

    def __init__(self) -> None:
        self.enrichment = SimpleNamespace(get_companies_for_unified_enrichment=lambda **_kw: [
            {"id": 7, "name": FIRM, "website": HOME, "plz": "97070"}])


def _worker(cls, switch: bool) -> SimpleNamespace:
    llm = SimpleNamespace(entries=SimpleNamespace(entries=[ENTRY_1], reprobe=lambda: 0),
                          privacy_filter=lambda: switch)
    worker = cls(UnifiedEnrichmentConfig(llm=llm, parallel_workers=1), FakeDB())
    seen = SimpleNamespace(worker=worker, log=[], stats=[])
    worker.log_line.connect(seen.log.append)
    worker.finished_stats.connect(seen.stats.append)
    return seen


def _submitted(batch, switch: bool) -> dict[str, str]:
    """Run a submit; the uploaded request lines' prompts by kind (``hp``, ``ic``)."""
    seen = _worker(bew.BatchSubmitWorker, switch)
    seen.worker.run()
    assert "error" not in seen.stats[-1], seen.log
    [chunk] = batch.api.uploaded
    prompts = {}
    for line in chunk.splitlines():
        request = json.loads(line)
        prompts[request["key"].split("-")[0]] = \
            request["request"]["contents"][0]["parts"][0]["text"]
    return prompts


# --------------------------------------------------------------------------- #
# Submit
# --------------------------------------------------------------------------- #

def test_the_homepage_request_holds_no_personal_data_but_the_firm(batch):
    prompts = _submitted(batch, switch=True)
    assert [value for value in _values(TEAM, "PETI") if value in prompts["hp"]] == []
    assert FIRM in prompts["hp"] and "Holzrahmenhäuser" in prompts["hp"]
    assert "{html}" not in prompts["hp"] and HOME in prompts["hp"]


def test_the_impressum_and_form_request_keeps_names_and_emails_only(batch):
    prompt = _submitted(batch, switch=True)["ic"]
    for doc in (IMPRESSUM, CONTACT):
        assert [value for value in _values(doc, "TI") if value in prompt] == []
    assert "Jürgen Weiß" in prompt  # the contact text outside the form is not sent
    assert "anfrage@zimmerei-lindenhof.example" in prompt
    assert 'name="nachname"' in prompt and f"{HOME}/kontakt" in prompt


def test_the_prompt_templates_examples_are_not_filtered(batch):
    template = (Path(__file__).parent.parent / "prompts" /
                "impressum_contact_analyzer.txt").read_text(encoding="utf-8")
    prompt = _submitted(batch, switch=True)["ic"]
    head = template.split("{impressum_text}")[0]
    assert prompt.startswith(head)


def test_no_chunk_file_on_disk_holds_a_removed_value(batch):
    _submitted(batch, switch=True)
    removed = _values(TEAM, "PETI") + _values(IMPRESSUM, "TI") + _values(CONTACT, "TI")
    for path in batch.dir.glob("*.jsonl"):
        text = path.read_text(encoding="utf-8")
        assert [value for value in removed if value in text] == []


def test_with_the_switch_off_the_requests_are_as_today(batch):
    prompts = _submitted(batch, switch=False)
    assert "Matthias Gräßle" in prompts["hp"] and "0931 4471230" in prompts["ic"]
    assert "[PERSON_" not in prompts["hp"] and "[TELEFON_" not in prompts["ic"]


@pytest.fixture
def model_missing(monkeypatch):
    """The privacy filter's model is not installed."""
    monkeypatch.setattr(pii, "MODEL", "de_core_news_not_installed")
    monkeypatch.setattr(pii, "_process_engine", None)


def test_model_missing_stops_the_submit_before_anything_is_scraped(batch, model_missing,
                                                                   monkeypatch):
    from shared import http_fetcher

    monkeypatch.setattr(http_fetcher, "fetch_with_redirect_info",
                        lambda *_a, **_kw: pytest.fail("nothing is scraped"))
    seen = _worker(bew.BatchSubmitWorker, switch=True)
    seen.worker.run()
    text = tr(K.enrichment.batch_stopped_privacy_filter)
    assert seen.stats[-1]["error"] == text and text in seen.log
    assert batch.api.uploaded == [] and list(batch.dir.iterdir()) == []


def test_model_missing_with_the_switch_off_submits_as_today(batch, model_missing):
    assert "Matthias Gräßle" in _submitted(batch, switch=False)["hp"]


def test_the_stop_text_word_for_word():
    i18n = get_i18n()
    previous = i18n.current_language
    i18n.set_language("de")
    try:
        assert tr(K.enrichment.batch_stopped_privacy_filter) == (
            "Batch-Anreicherung gestoppt: Der Datenschutzfilter ist nicht verfügbar, "
            "deshalb wird nichts an die KI gesendet.")
    finally:
        i18n.set_language(previous)


# --------------------------------------------------------------------------- #
# Collect
# --------------------------------------------------------------------------- #

def _open_session(batch) -> dict:
    """An open round-1 session with one pending chunk, saved in tmp_path."""
    chunk = batch.dir / "chunk_r1_0.jsonl"
    chunk.write_text(bew.build_jsonl_line("hp-1", "Prompt") + "\n", encoding="utf-8")
    session = {"version": 2, "file": str(batch.dir / "session_1.json"),
               "phase": "round1_submitted", "round": 1, "jobs": [],
               "pending_files": [str(chunk)], "model": "gemini-test-model", "companies": {}}
    bew.save_session(session)
    return session


def test_model_missing_stops_the_collect_and_keeps_the_session(batch, model_missing):
    session = _open_session(batch)
    seen = _worker(bew.BatchCollectWorker, switch=True)
    seen.worker.run()
    text = tr(K.enrichment.batch_stopped_privacy_filter)
    assert seen.stats[-1]["error"] == text and text in seen.log
    assert batch.api.uploaded == []
    assert bew.load_open_session()["pending_files"] == session["pending_files"]


def test_round_two_requests_are_filtered_too(batch):
    seen = _worker(bew.BatchCollectWorker, switch=True)
    assert seen.worker._filter_ready({})
    assert seen.worker._load_prompts()
    session = {"file": str(batch.dir / "session_1.json"), "round": 1, "jobs": [],
               "pending_files": [], "model": "gemini-test-model",
               "companies": {HOME: {"name": FIRM, "requests": {}}}}
    entry = {"name": FIRM, "impressum_url": f"{HOME}/impressum",
             "contact_form_url": f"{HOME}/kontakt", "requests": {}}
    session["companies"][HOME] = entry
    seen.worker._submit_round2(batch.api, session, [(HOME, entry)], {})
    [chunk] = batch.api.uploaded
    assert chunk.startswith('{"key": "ic2-1"')
    for doc in (IMPRESSUM, CONTACT):
        assert [value for value in _values(doc, "TI") if value in chunk] == []
    assert "Jürgen Weiß" in chunk


def _result(key: str, answer: dict) -> str:
    return json.dumps({"key": key, "response": {"candidates": [
        {"content": {"parts": [{"text": json.dumps(answer, ensure_ascii=False)}]}}]}})


def test_a_homepage_answer_value_with_a_placeholder_is_dropped():
    key, data, error = bew.parse_result_line(_result("hp-1", {
        "impressum_url": f"{HOME}/impressum",
        "contact_form_url": f"{HOME}/kontakt-[PERSON_1]",
        "industry_category": "Handwerk", "industry_subcategory": "Zimmerei"}))
    assert (key, error) == ("hp-1", None)
    assert data == {"impressum_url": f"{HOME}/impressum", "industry_category": "Handwerk",
                    "industry_subcategory": "Zimmerei"}


def test_an_impressum_value_with_a_placeholder_is_dropped_the_rest_stays():
    _key, data, _error = bew.parse_result_line(_result("ic-2", {
        "impressum": {"found": True, "ceo_name": "Jürgen Weiß", "email": "info@z.example",
                      "address": "Lindenstraße 12, Tel. [TELEFON_1]"},
        "contact_form": {"found": True, "form_action": "/kontakt/senden",
                         "fields": {"email_1": {"name": "email_1", "type": "email"}}}}))
    assert data["impressum"] == {"found": True, "ceo_name": "Jürgen Weiß",
                                 "email": "info@z.example"}
    assert data["contact_form"]["fields"] == {"email_1": {"name": "email_1", "type": "email"}}


@pytest.mark.parametrize("key", ["ic-2", "ic2-3"])
def test_a_form_with_a_placeholder_anywhere_is_dropped_whole(key):
    _key, data, _error = bew.parse_result_line(_result(key, {
        "impressum": {"found": False},
        "contact_form": {"found": True, "form_action": "/kontakt/senden", "fields": {
            "rueckruf": {"type": "hidden", "value": "[TELEFON_2]"}}}}))
    assert data == {"impressum": {"found": False}}


def test_an_answer_of_a_job_from_before_the_filter_is_read_as_before():
    answer = {"impressum": {"found": True, "ceo_name": "Anna Muster", "email": "a@b.example"},
              "contact_form": {"found": True, "fields": {"telefon_1": {"type": "tel"}}}}
    assert bew.parse_result_line(_result("ic-4", answer)) == ("ic-4", answer, None)

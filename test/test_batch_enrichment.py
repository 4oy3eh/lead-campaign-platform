#!/usr/bin/env python3
"""Unit tests for the night-batch enrichment helpers (pure logic, no network).

Run:
    python -m pytest test/test_batch_enrichment.py -v
"""

import json
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import workers.batch_enrichment_worker as bew  # noqa: E402
from workers.batch_enrichment_worker import (  # noqa: E402
    build_jsonl_line,
    form_to_payload,
    impressum_to_result,
    load_open_session,
    parse_result_line,
    save_session,
)


# ─── build_jsonl_line ─────────────────────────────────────────────────────────


def test_jsonl_line_shape():
    line = build_jsonl_line("hp-1", "Analyse this: ümlaut")
    entry = json.loads(line)
    assert entry["key"] == "hp-1"
    assert entry["request"]["contents"][0]["parts"][0]["text"] == "Analyse this: ümlaut"
    gen = entry["request"]["generation_config"]
    assert gen["response_mime_type"] == "application/json"
    assert gen["temperature"] == 0.0
    assert "\n" not in line  # must stay a single JSONL line


def test_jsonl_line_neutralises_unicode_line_separators():
    # json.dumps(ensure_ascii=False) leaves these RAW inside strings — they
    # split the JSONL line and the Batch API rejects the file (400). Scraped
    # German web text (pasted from Word/PDF) contains them.
    # U+2028/U+2029/U+0085: json.dumps leaves them RAW → must be stripped to
    # a space so the line stays single. (\r and \n are escaped by json.dumps
    # to \\r/\\n, so they never split a line and are not in this set.)
    for sep in (chr(0x2028), chr(0x2029), chr(0x85)):
        line = build_jsonl_line("k", f"Become a{sep}member")
        assert line.count("\n") == 0          # one physical line
        assert len(line.splitlines()) == 1     # incl. unicode separators
        text = json.loads(line)["request"]["contents"][0]["parts"][0]["text"]
        assert sep not in text
        assert "Become a member" in text


# ─── parse_result_line ────────────────────────────────────────────────────────


def _result_line(key, text):
    return json.dumps({
        "key": key,
        "response": {
            "candidates": [{"content": {"parts": [{"text": text}]}}]
        },
    })


def test_parse_result_line_success():
    key, data, error = parse_result_line(
        _result_line("ic-3", '{"impressum": {"found": true}}')
    )
    assert key == "ic-3"
    assert error is None
    assert data == {"impressum": {"found": True}}


def test_parse_result_line_with_fences_still_parses():
    key, data, error = parse_result_line(
        _result_line("hp-1", '```json\n{"industry_category": "Handwerk"}\n```')
    )
    assert error is None
    assert data["industry_category"] == "Handwerk"


def test_parse_result_line_error_entry():
    key, data, error = parse_result_line(
        json.dumps({"key": "hp-2", "error": {"code": 13, "message": "internal"}})
    )
    assert key == "hp-2"
    assert data is None
    assert "internal" in error


def test_parse_result_line_empty_response():
    key, data, error = parse_result_line(json.dumps({"key": "hp-9", "response": {}}))
    assert key == "hp-9"
    assert data is None
    assert error == "empty response"


def test_parse_result_line_garbage():
    key, data, error = parse_result_line("{{{not json")
    assert key == ""
    assert data is None


# ─── impressum_to_result ──────────────────────────────────────────────────────


def test_impressum_to_result_full():
    imp = {
        "found": True, "ceo_name": "Anna Weber", "ceo_gender": "Frau",
        "confidence": 0.95, "email": "Info@Firma.DE",
        "address": " Hauptstraße 15 ", "plz": 10115, "city": "Berlin",
        "country": "de",
    }
    result, flags = impressum_to_result(imp, 0.7)
    assert result["ceo_name"] == "Anna Weber"
    assert result["email"] == "info@firma.de"
    assert result["address"] == "Hauptstraße 15"
    assert result["plz"] == "10115"
    assert result["country"] == "DE"
    assert flags == {"ceo_found": True, "email_found": True}


def test_impressum_to_result_low_confidence_drops_ceo_keeps_email():
    imp = {
        "found": True, "ceo_name": "Anna Weber", "confidence": 0.5,
        "email": "info@firma.de",
    }
    result, flags = impressum_to_result(imp, 0.7)
    assert "ceo_name" not in result
    assert result["email"] == "info@firma.de"
    assert flags == {"ceo_found": False, "email_found": True}


def test_impressum_to_result_unavailable_ceo():
    result, flags = impressum_to_result(
        {"found": False, "ceo_name": "unavailable", "confidence": 0.0}, 0.7
    )
    assert result == {}
    assert flags == {"ceo_found": False, "email_found": False}


# ─── form_to_payload ──────────────────────────────────────────────────────────


def test_form_to_payload_ready():
    payload = form_to_payload(
        {"found": True, "form_action": "/kontakt", "fields": {"a": {}}},
        "https://x.de/kontakt",
    )
    assert payload["status"] == "ready"
    assert payload["contact_page_url"] == "https://x.de/kontakt"
    assert payload["form_fields"] == {"a": {}}


def test_form_to_payload_captcha_beats_js_only():
    payload = form_to_payload(
        {"found": True, "has_captcha": True, "is_js_only": True}, "u"
    )
    assert payload["status"] == "captcha"


def test_form_to_payload_not_found():
    assert form_to_payload({"found": False}, "u") is None


# ─── session persistence ──────────────────────────────────────────────────────


def test_save_and_load_open_session(tmp_path, monkeypatch):
    monkeypatch.setattr(bew, "sessions_dir", lambda: tmp_path)

    done = {
        "version": 2, "phase": "done", "round": 1, "jobs": [],
        "pending_files": [], "companies": {},
        "file": str(tmp_path / "session_20260610_010101.json"),
    }
    save_session(done)
    open_one = {
        "version": 2, "phase": "round1_submitted", "round": 1,
        "jobs": [{"name": "batches/new"}], "pending_files": ["c1.jsonl"],
        "companies": {"a.de": {}},
        "file": str(tmp_path / "session_20260611_020202.json"),
    }
    save_session(open_one)

    loaded = load_open_session()
    assert loaded is not None
    assert loaded["jobs"] == [{"name": "batches/new"}]
    assert loaded["pending_files"] == ["c1.jsonl"]
    assert loaded["file"].endswith("session_20260611_020202.json")


def test_load_open_session_upgrades_v1_format(tmp_path, monkeypatch):
    monkeypatch.setattr(bew, "sessions_dir", lambda: tmp_path)
    save_session({
        "version": 1, "phase": "round1_submitted", "round": 1,
        "job_name": "batches/legacy", "companies": {},
        "file": str(tmp_path / "session_20260611_040404.json"),
    })
    loaded = load_open_session()
    assert loaded["jobs"] == [{"name": "batches/legacy"}]
    assert loaded["pending_files"] == []


def test_load_open_session_ignores_done(tmp_path, monkeypatch):
    monkeypatch.setattr(bew, "sessions_dir", lambda: tmp_path)
    save_session({
        "phase": "done", "companies": {},
        "file": str(tmp_path / "session_20260611_030303.json"),
    })
    assert load_open_session() is None


# ─── _ChunkWriter ─────────────────────────────────────────────────────────────


def test_chunk_writer_rotates_by_request_count(tmp_path):
    writer = bew._ChunkWriter(tmp_path, "20260612_000000", 1, max_requests=3)
    # 2 companies × 2 lines: second company would exceed 3 → new chunk
    writer.add(["line-a1", "line-a2"])
    writer.add(["line-b1", "line-b2"])
    paths = writer.close()
    assert len(paths) == 2
    assert open(paths[0], encoding="utf-8").read() == "line-a1\nline-a2\n"
    assert open(paths[1], encoding="utf-8").read() == "line-b1\nline-b2\n"


def test_chunk_writer_keeps_company_atomic(tmp_path):
    writer = bew._ChunkWriter(tmp_path, "20260612_000001", 1, max_requests=2)
    writer.add(["a"])
    writer.add(["b1", "b2", "b3"])  # exceeds the cap but stays in ONE chunk
    paths = writer.close()
    assert len(paths) == 2
    assert open(paths[1], encoding="utf-8").read() == "b1\nb2\nb3\n"


def test_chunk_writer_rotates_by_bytes(tmp_path):
    writer = bew._ChunkWriter(
        tmp_path, "20260612_000002", 1, max_requests=100, max_bytes=10
    )
    writer.add(["x" * 8])
    writer.add(["y" * 8])
    assert len(writer.close()) == 2


def test_chunk_writer_discard_removes_files(tmp_path):
    writer = bew._ChunkWriter(tmp_path, "20260612_000003", 1)
    writer.add(["only-line"])
    writer.discard()
    assert list(tmp_path.glob("requests_*.jsonl")) == []


# ─── resplit_pending_file ─────────────────────────────────────────────────────


def _jsonl(n, start=0):
    """n valid one-line JSON request strings."""
    return [build_jsonl_line(f"k-{i}", f"prompt {i}") for i in range(start, start + n)]


def test_resplit_oversized_file(tmp_path):
    big = tmp_path / "requests_x_r1_c001.jsonl"
    lines = _jsonl(350)
    big.write_text("\n".join(lines) + "\n", encoding="utf-8")

    parts = bew.resplit_pending_file(str(big), max_requests=150)

    assert len(parts) == 3                  # 150 + 150 + 50
    assert not big.exists()                 # original removed
    counts = [len(open(p, encoding="utf-8").read().splitlines()) for p in parts]
    assert counts == [150, 150, 50]
    # No requests lost or duplicated
    keys = []
    for p in parts:
        for ln in open(p, encoding="utf-8").read().splitlines():
            keys.append(json.loads(ln)["key"])
    assert keys == [f"k-{i}" for i in range(350)]


def test_resplit_small_clean_file_untouched(tmp_path):
    small = tmp_path / "requests_x_r1_c002.jsonl"
    small.write_text("\n".join(_jsonl(3)) + "\n", encoding="utf-8")
    parts = bew.resplit_pending_file(str(small), max_requests=150)
    assert parts == [str(small)]
    assert small.exists()


def test_resplit_repairs_separator_broken_lines(tmp_path):
    # Simulate the historical corruption: a request split across two physical
    # lines by a raw separator. resplit must re-join it, not lose it.
    good = build_jsonl_line("k-0", "clean")
    broken = build_jsonl_line("k-1", "two part prompt")
    half = len(broken) // 2
    corrupt = tmp_path / "requests_x_r1_c003.jsonl"
    corrupt.write_text(
        good + "\n" + broken[:half] + "\n" + broken[half:] + "\n", encoding="utf-8"
    )

    parts = bew.resplit_pending_file(str(corrupt), max_requests=150)

    assert len(parts) == 1
    objs = [json.loads(ln) for ln in open(parts[0], encoding="utf-8").read().splitlines()]
    assert [o["key"] for o in objs] == ["k-0", "k-1"]  # both recovered, one line each


# ─── api_call_with_retry transient-retry ──────────────────────────────────────


def _unavailable() -> Exception:
    """A 503 as google-genai raises it; the kind is read from type and code."""
    from google.genai import errors

    return errors.ServerError(503, {"error": {"code": 503, "status": "UNAVAILABLE"}})


def test_api_call_retries_then_succeeds(monkeypatch):
    monkeypatch.setattr(bew.time, "sleep", lambda *_: None)  # no real waiting
    calls = {"n": 0}

    def flaky():
        calls["n"] += 1
        if calls["n"] < 3:
            raise _unavailable()
        return "ok"

    assert bew.api_call_with_retry(flaky, delays=(0, 0, 0, 0)) == "ok"
    assert calls["n"] == 3


def test_api_call_does_not_retry_client_errors(monkeypatch):
    monkeypatch.setattr(bew.time, "sleep", lambda *_: None)
    calls = {"n": 0}

    def quota():
        from google.genai import errors

        calls["n"] += 1
        raise errors.ClientError(429, {"error": {"code": 429, "status": "RESOURCE_EXHAUSTED"}})

    import pytest
    with pytest.raises(Exception, match="429"):
        bew.api_call_with_retry(quota, delays=(0, 0))
    assert calls["n"] == 1  # client error → no retry


def test_api_call_stops_when_not_running(monkeypatch):
    monkeypatch.setattr(bew.time, "sleep", lambda *_: None)
    calls = {"n": 0}

    def flaky():
        calls["n"] += 1
        raise _unavailable()

    import pytest
    with pytest.raises(Exception, match="503"):
        bew.api_call_with_retry(flaky, is_running=lambda: False, delays=(0, 0))
    assert calls["n"] == 1  # stopped → no further attempts


def test_api_call_exhausts_retries_and_raises(monkeypatch):
    monkeypatch.setattr(bew.time, "sleep", lambda *_: None)
    calls = {"n": 0}

    def always_down():
        calls["n"] += 1
        raise _unavailable()

    import pytest
    with pytest.raises(Exception, match="503"):
        bew.api_call_with_retry(always_down, delays=(0, 0, 0))
    assert calls["n"] == 4  # first attempt + 3 retries

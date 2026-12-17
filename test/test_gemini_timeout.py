"""A Gemini call has a deadline: the send loop waits for it, whatever the delay."""

from __future__ import annotations

import os
import sys
from types import SimpleNamespace

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

from shared.llm import gemini  # noqa: E402
from workers import gemini_service  # noqa: E402


def test_the_letter_texts_client_gets_the_configured_timeout(monkeypatch):
    built: list[dict] = []
    monkeypatch.setattr(gemini.genai, "Client", lambda **kwargs: built.append(kwargs)
                        or SimpleNamespace(models=None))
    service = gemini_service.GeminiService({"gemini": {}, "llm": {
        "timeout": 45, "entries": [{"api_key": "key", "model": "gemini-test-model"}]}})
    entry = service._llm.entries.entries[0]
    service._llm._adapters["gemini"].client(entry)
    assert built[0]["http_options"].timeout == 45_000

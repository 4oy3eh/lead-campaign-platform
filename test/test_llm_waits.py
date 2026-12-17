"""How the app waits when an AI provider is limited or down.

Every AI call goes through the LLM client with its ordered entry list:

  * no module has a retry loop of its own: the LLM client's engine waits;
  * an entry cools for the server's wait, not a fixed time;
  * the CEO modes of the AI Enricher ask through the LLM client with the
    run's Stop;
  * a Batch API ``create`` that failed with a 503 is sent once, and the job
    is looked up on the next Collect;
  * a quota pause of the letter text keeps the firm, which is generated
    again after Resume.

Everything is synthetic; no request leaves the machine.
"""

from __future__ import annotations

import ast
from datetime import date
from pathlib import Path
from types import SimpleNamespace

import pytest

from test import source_files

ROOT = Path(__file__).parent.parent


class _Clock:
    """Stands in for the ``time`` module of the code under test."""

    def __init__(self) -> None:
        self.now = 0.0
        self.sleeps: list[float] = []

    def sleep(self, seconds: float) -> None:
        self.sleeps.append(seconds)
        self.now += seconds

    def time(self) -> float:
        return self.now

    def monotonic(self) -> float:
        return self.now


@pytest.fixture
def clock(monkeypatch: pytest.MonkeyPatch) -> _Clock:
    from workers import batch_enrichment_worker

    fake = _Clock()
    monkeypatch.setattr(batch_enrichment_worker, "time", fake)
    return fake


def test_no_module_has_its_own_retry_loop():
    """No ``execute_with_retry`` with fixed waits outside the LLM client.

    Every AI call waits in the LLM client's engine: the server's
    ``retryDelay`` after a minute limit, 10/20 s on the same entry after a
    5xx (``test_llm_retry.py``).
    """
    # The files git tracks: a walk of the checkout would list .venv and the real profiles/.
    for path in source_files.python_files():
        relative = path.relative_to(source_files.ROOT).parts
        if len(relative) == 1 or relative[-2] == "test":
            continue
        source = path.read_text(encoding="utf-8-sig")
        assert "execute_with_retry" not in source, path


def test_an_entry_cools_for_the_servers_wait():
    """An entry cools for the server's ``retryDelay``, not a fixed 65 s.

    The failover list itself is pinned in ``test_llm_failover.py``.
    """
    from shared.llm.errors import ErrorKind, LLMError
    from shared.llm.failover import FailoverList, make_entry

    entry = make_entry(1, "gemini", "AIzaSynthetic0001", "gemini-test-model", "A")
    entries = FailoverList([entry], clock=lambda: 0.0, jitter=lambda _s: 0.0)
    entries.mark(entry, LLMError(ErrorKind.RATE_MINUTE, retry_after=7.0))
    assert entries.statuses()[0].until == 7.0


def test_the_ceo_modes_ask_with_the_runs_stop():
    """The AI Enricher has no retry loop of its own.

    Its modes ask through the LLM client with the run's gate; Stop in a wait
    and the end after ten minutes of limits are pinned in
    ``test_ai_enricher_llm.py``.
    """
    source = (ROOT / "workers" / "enrichment_worker.py").read_text(encoding="utf-8-sig")
    calls = {getattr(node.func, "attr", "") for node in ast.walk(ast.parse(source))
             if isinstance(node, ast.Call)}
    assert "execute_with_retry" not in calls
    assert "self._gate" in source


def test_a_batch_create_that_got_a_503_is_sent_once(clock: _Clock):
    """No second, paid job.

    ``batches.create`` is no longer sent through ``api_call_with_retry``; the
    unknown outcome is parked and resolved by the next Collect
    (``test_batch_enrichment_llm.py``).
    """
    source = (ROOT / "workers" / "batch_enrichment_worker.py").read_text(encoding="utf-8-sig")
    retried = [node for node in ast.walk(ast.parse(source))
               if isinstance(node, ast.Call) and getattr(node.func, "attr", "") == "_api_call"
               and any(getattr(arg, "attr", "") == "create" for arg in node.args)]
    assert retried == []


# --------------------------------------------------------------------------- #
# The letter text of an e-mail campaign
# --------------------------------------------------------------------------- #

class _Event:
    """The worker's resume event; a wait is a click on Resume."""

    def __init__(self, worker: object) -> None:
        self.worker = worker
        self.waits = 0

    def set(self) -> None:
        pass

    def clear(self) -> None:
        pass

    def wait(self, *_args: object) -> bool:
        self.waits += 1
        self.worker.resume()
        return True


class KiDays:
    """``db.sending``'s failed AI-text days (revision 0003), in memory."""

    def __init__(self) -> None:
        self.rows: set[tuple[object, int, date]] = set()
        self.counted: list[int] = []
        self.cleared: list[int] = []

    def record_ki_text_failure(self, profile_id: object, company_id: int, day: date,
                               _reason: str) -> int:
        self.counted.append(company_id)
        self.rows.add((profile_id, company_id, day))
        return sum(1 for row in self.rows if row[:2] == (profile_id, company_id))

    def clear_ki_text_failures(self, profile_id: object, company_id: int) -> None:
        self.cleared.append(company_id)
        self.rows = {row for row in self.rows if row[:2] != (profile_id, company_id)}


def _campaign(make_config, monkeypatch, generate, firms: int = 2) -> SimpleNamespace:
    """An e-mail campaign of firms 1 to *firms* whose letter text comes from *generate*.

    Its failed AI-text days go to ``seen.days``; the day is ``seen.clock.day``.
    """
    from workers.email_worker import EmailWorker
    from workers.worker_base import WorkerBase

    monkeypatch.setattr(WorkerBase, "open_dedicated_db",
                        staticmethod(lambda db: (db, None)))
    # The profile would come from <app data>/profiles: real firms' data in a checkout.
    monkeypatch.setattr(EmailWorker, "_load_profile_data", lambda _self: {})
    days, clock = KiDays(), SimpleNamespace(day=date(2026, 12, 9))
    companies = [{"company_id": n, "firma": f"Firma {n}", "email": f"info@firma{n}.example",
                  "website": f"https://firma{n}.example"} for n in range(1, firms + 1)]
    worker = EmailWorker(
        companies=companies, config=make_config({}), gemini_config={}, smtp_config={},
        campaign_settings={"delay_between_emails": 0,
                           "_templates": {"email_1": "{ki_url_text}"}},
        campaign_dates={}, db_manager=SimpleNamespace(sending=days), pdf_dir="", test_mode=False,
        test_email="", today=lambda: clock.day)
    seen = SimpleNamespace(generated=[], sent=[], failed=[], event=_Event(worker), days=days,
                           clock=clock)
    worker._resume_event = seen.event
    worker.ai_enabled = True
    worker.gemini_service = SimpleNamespace(generate_personalization=lambda urls, name, **_kw: (
        seen.generated.append(name), generate(name))[1])
    worker._smtp_preflight = lambda: None
    worker._skip_dead_domain = lambda _company: False
    worker._profile_problem = lambda: ""
    worker._deliver = lambda company: (True, None, "")
    worker._record_sent = lambda company, _outgoing: seen.sent.append(company["firma"])
    worker._save_failed = lambda company, error: (  # the failed row is written
        seen.failed.append((company["firma"], error)) or True)
    seen.worker = worker
    return seen


def test_a_quota_pause_keeps_the_firm_and_generates_it_again_after_resume(
    make_config, monkeypatch
):
    """Regression: it used to file the firm failed and go on with the next."""
    from shared.llm.errors import AllEntriesOut, ErrorKind, LLMError

    errors = [AllEntriesOut(LLMError(ErrorKind.QUOTA_DAY, code=429), None)]

    def generate(_name: str) -> str:
        if errors:
            raise errors.pop()
        return "Ein Absatz."

    seen = _campaign(make_config, monkeypatch, generate)
    seen.worker.run()
    assert seen.failed == []
    assert seen.event.waits == 1
    assert seen.generated == ["Firma 1", "Firma 1", "Firma 2"]
    assert seen.sent == ["Firma 1", "Firma 2"]

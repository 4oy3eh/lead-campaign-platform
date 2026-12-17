"""German status texts for the LLM client's events, shared by the AI workers.

The e-mail campaign, the AI Enricher and the unified enrichment (with the
e-mail import and the discovery auto-enrichment) all show the client's
failovers and waits the same way, and the enrichers end their run with the
same text when no AI entry can answer. The AI Enricher's key list shows
what each entry is doing (:func:`entry_status_text`).
"""

from __future__ import annotations

import math
import time
from datetime import datetime

from shared.i18n import tr
from shared.i18n_keys import K
from shared.llm.errors import RATE_KINDS, AllEntriesOut, ErrorKind, LLMError
from shared.llm.failover import EntryStatus, next_gemini_reset
from shared.llm.retry import LLMEvent


#: The name of each provider, as the settings show it.
_PROVIDER_NAMES = {
    "gemini": K.settings.llm_provider_gemini,
    "openai": K.settings.llm_provider_openai,
    "claude": K.settings.llm_provider_claude,
}


def provider_name(provider: str) -> str:
    """The name of *provider* as the user sees it ("Google Gemini", "OpenAI", ...)."""
    key = _PROVIDER_NAMES.get(provider)
    return tr(key) if key else provider


def event_text(event: LLMEvent, company: str = "") -> str:
    """The status line of a failover, a return to entry 1 or a wait.

    Args:
        event: What the LLM client reported.
        company: The firm the call is for; named when the AI refused its text.

    Returns:
        The German (or English) text of the active language; "" for a refusal
        without a firm, which the caller leaves out.
    """
    if event.kind in ("failover", "back"):
        return _switch_text(event, company)
    seconds = int(round(event.seconds))
    if event.reason == "rate":
        return tr(K.campaign.ai_wait_rate, seconds=seconds)
    return tr(K.campaign.ai_wait_server, seconds=seconds)



def _switch_text(event: LLMEvent, company: str) -> str:
    """The text of a ``"failover"`` or ``"back"`` event (see :func:`event_text`)."""
    entry = event.entry
    # The engine names the entry of every failover and back event.
    assert entry is not None, f"{event.kind} event without its entry"
    if event.kind == "back":
        return tr(K.campaign.ai_back_to_first, label=entry.label)
    if event.reason == "refused":
        return tr(K.campaign.ai_refused_next_provider,
                  provider=provider_name(entry.provider),
                  company=company) if company else ""
    next_entry = event.next_entry
    assert next_entry is not None, "failover event without the next entry"
    key = (K.campaign.ai_failover_limit if event.reason == "limit"
           else K.campaign.ai_failover_outage)
    return tr(key, nr=entry.number, label=entry.label,
              next=next_entry.number, next_label=next_entry.label)

def enrichment_stop_text(exc: LLMError) -> str:
    """Why an enrichment run ended without an AI answer.

    Args:
        exc: ``AllEntriesOut``, a ``STALLED`` error, ``STOPPED`` (Stop
            pressed during an AI wait) or ``PRIVACY_GATE`` (the privacy
            filter is on and cannot load its model).

    Returns:
        The text for the run's log.
    """
    if exc.kind is ErrorKind.STOPPED:
        return tr(K.campaign.ai_stopped_in_wait)
    if exc.kind is ErrorKind.PRIVACY_GATE:
        return tr(K.enrichment.ai_stopped_privacy_filter)
    if isinstance(exc, AllEntriesOut) and exc.earliest_reset is not None:
        at = datetime.fromtimestamp(exc.earliest_reset).strftime("%H:%M")
        return tr(K.enrichment.ai_stopped_entries_out, time=at)
    if isinstance(exc, AllEntriesOut):
        # Every entry rejected (key, model) or out without a named time.
        return tr(K.enrichment.ai_stopped_no_entry_answers)
    if exc.cause in RATE_KINDS:
        return tr(K.enrichment.ai_stopped_limits_10_min)
    return tr(K.enrichment.ai_stopped_outage_10_min)


def discovery_stop_text(exc: LLMError) -> str:
    """Why a discovery run ended without an AI answer.

    Discovery runs on the Gemini entries only, so the texts name those.

    Args:
        exc: ``AllEntriesOut``, a ``STALLED`` error, or ``STOPPED`` (Stop
            pressed during an AI wait).

    Returns:
        The text for the run's log.
    """
    if exc.kind is ErrorKind.STOPPED:
        return tr(K.campaign.ai_stopped_in_wait)
    if exc.kind is ErrorKind.SEARCH_QUOTA:
        return tr(K.discovery.search_quota_day, time=search_reset_time())
    if isinstance(exc, AllEntriesOut) and exc.earliest_reset is not None:
        at = datetime.fromtimestamp(exc.earliest_reset).strftime("%H:%M")
        return tr(K.discovery.ai_stopped_entries_out, time=at)
    if isinstance(exc, AllEntriesOut):
        return tr(K.discovery.ai_stopped_no_entry_answers)
    if exc.cause in RATE_KINDS:
        return tr(K.discovery.ai_stopped_limits_10_min)
    return tr(K.discovery.ai_stopped_outage_10_min)


def search_reset_time(now: float | None = None) -> str:
    """``HH:MM`` local time when the daily Google search quota is reset (midnight Pacific)."""
    reset = next_gemini_reset(time.time() if now is None else now)
    return datetime.fromtimestamp(reset).strftime("%H:%M")


def needs_gemini_text(task_key: str) -> str:
    """The task needs a Google Gemini entry and the list has none.

    Args:
        task_key: The i18n key of the task's name (``K.common.ai_task_...``).
    """
    return tr(K.common.ai_needs_gemini_entry, task=tr(task_key))


#: Status of an entry skipped until a reset or a restart, by its kind.
_OUT_TEXTS = {
    ErrorKind.QUOTA_DAY.value: K.enrichment.key_quota_day,
    ErrorKind.SPEND_CAP.value: K.enrichment.key_spend_cap,
    ErrorKind.AUTH.value: K.enrichment.key_rejected,
    ErrorKind.MODEL.value: K.enrichment.key_model_missing,
}


def entry_status_text(status: EntryStatus, now: float) -> str:
    """What one AI entry is doing, for the key list.

    Args:
        status: From ``FailoverList.statuses()``.
        now: Epoch seconds.

    Returns:
        "bereit", "wartet noch 7 s", "Tageslimit erreicht, wieder ab 09:00 Uhr", ...
    """
    at = datetime.fromtimestamp(status.until).strftime("%H:%M") if status.until else ""
    if status.state == "cooling":
        assert status.until is not None, "a cooling entry has its end time"
        return tr(K.enrichment.key_cooling, seconds=max(1, math.ceil(status.until - now)))
    if status.state == "down":
        return tr(K.enrichment.key_down, time=at)
    key = _OUT_TEXTS.get(status.state)
    if key is None:
        return tr(K.enrichment.key_ready)
    return tr(key, time=at) if key == K.enrichment.key_quota_day else tr(key)


def key_list_rows(statuses: list[EntryStatus], now: float) -> list[str]:
    """The rows of the AI Enricher's status list: every entry in failover order.

    Args:
        statuses: From ``FailoverList.statuses()`` (entry 1 first).
        now: Epoch seconds.

    Returns:
        ``"1. Label — OpenAI — sk-synth... — bereit"`` per entry; the key itself
        is neither in the text nor returned.
    """
    rows = []
    for status in statuses:
        entry = status.entry
        masked = entry.api_key[:8] + "..."
        text = (f"{entry.number}. {entry.label} — {provider_name(entry.provider)} — "
                f"{masked} — {entry_status_text(status, now)}")
        rows.append(text)
    return rows

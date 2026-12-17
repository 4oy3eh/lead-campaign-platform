"""The LLM client: one call over the ordered entry list, for every AI task.

``make_llm(settings)`` returns the process-wide client, so every run shares
the entries' cooldowns. A caller hands over its prompt, its task and the Stop
and Pause flags of its run (a :class:`~shared.llm.gate.Gate`); the client
picks the entry, sends the request, waits and fails over as the error kinds
say (see :mod:`shared.llm.retry`).
"""

from __future__ import annotations

import logging
import threading
import time
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from shared.app_config import AppConfig
from shared.llm import prompts
from shared.llm.anthropic_adapter import AnthropicAdapter, classify_anthropic
from shared.llm.errors import ErrorKind, LLMError
from shared.llm.failover import FailoverList, ListEntry, list_entries
from shared.llm.gate import Gate
from shared.llm.gemini import GeminiAdapter, classify_gemini
from shared.llm.openai_adapter import OpenAIAdapter, classify_openai
from shared.llm.pii import APPLIED, Policy, Redacted, redact
from shared.llm.retry import LLMEvent, run

logger = logging.getLogger(__name__)

#: Tasks any entry may answer.
COMMON_TASKS = frozenset({"ki_text", "enrichment", "wz_judge", "wz_contacts"})
#: Tasks only Gemini can answer (Google search, embeddings, Batch API).
GEMINI_TASKS = frozenset({"discovery", "embeddings", "batch_enrichment"})


@dataclass(frozen=True)
class LLMResult:
    """One answer.

    Attributes:
        text: The answer text.
        usage: Token counts (``input``, ``output``, ``thinking``).
        entry: The entry that answered.
        provider: Its provider.
        model: Its model.
        retries: Attempts before the one that answered.
        placeholders: The privacy filter's placeholders in the prompt and
            their originals (:func:`shared.llm.pii.restore`); in memory only.
    """

    text: str
    usage: dict
    entry: ListEntry
    provider: str
    model: str
    retries: int
    placeholders: dict[str, str] = field(default_factory=dict, repr=False)


class LLMClient:
    """Sends prompts over a failover list.

    Args:
        entries: The ordered entries and their cooldowns.
        timeout: Seconds per request.
        clock: Epoch seconds, for the stall clock; injectable for tests.
        privacy_filter: Reads the privacy filter switch
            (``settings.llm.privacy_filter``) at each call; None: always on.
    """

    def __init__(self, entries: FailoverList, *, timeout: float,
                 clock: Callable[[], float] = time.time,
                 privacy_filter: Callable[[], bool] | None = None) -> None:
        """Build the client; SDK clients are built on first use."""
        self.entries = entries
        self._clock = clock
        self.privacy_filter = privacy_filter or _always_on
        self._adapters = _adapters(timeout)
        self._timeout = timeout

    def set_timeout(self, timeout: float) -> None:
        """Use *timeout* for new requests (new SDK clients are built)."""
        if timeout != self._timeout:
            self._adapters = _adapters(timeout)
            self._timeout = timeout

    def generate(self, prompt_path: str | Path, values: Mapping[str, str], *, task: str,
                 pii: Policy, keep: Sequence[str] = (),
                 fixed: Mapping[str, str] | None = None, limit: int | None = None,
                 gate: Gate | None = None,
                 on_event: Callable[[LLMEvent], None] | None = None,
                 schema: Any = None, as_json: bool = False,
                 **gemini: Any) -> LLMResult:
        """Fill a prompt file and send it.

        The file is resolved for the provider of each entry tried, so an
        entry of another provider gets its own wording (see :mod:`prompts`).
        The values go through the privacy filter first; the file never does.

        Args:
            prompt_path: The common prompt file (``prompts/x.txt``).
            values: Text for its ``{name}`` slots.
            task: What it is for (:data:`COMMON_TASKS`, :data:`GEMINI_TASKS`).
            pii: What the privacy filter removes from *values*
                (:class:`shared.llm.pii.Policy`); every call site names it.
            keep: Names never removed as a person: the firm's own name.
            fixed: Text for slots that is part of the prompt, not page text
                (the taxonomy guide, a URL): filled first, never filtered.
                Never put website text here: it would reach the AI unfiltered.
            limit: Each value's length at most, cut after the filter
                (:func:`shared.llm.pii.redact`).
            gate: Stop and Pause of the run; None never stops.
            on_event: Gets failovers and waits for the status line.
            schema: JSON schema of the answer (dict or pydantic model).
            as_json: Ask for a JSON answer (implied by *schema*).
            **gemini: Gemini-only options (:data:`GEMINI_OPTIONS`): ``web_search``
                (Google search before the answer), ``model``, ``timeout``,
                ``thinking_budget``. Any of them limits the call to the Gemini entries.

        Returns:
            The answer.

        Raises:
            LLMError: See :func:`shared.llm.retry.run`; ``PRIVACY_GATE`` when
                the filter is on and cannot load its model (nothing is sent).
            OSError: The prompt file cannot be read.
            ValueError: *pii* filters but *values* is empty.
        """
        output = _output(schema, as_json, gemini)
        redacted = self._redact(values, pii, keep, limit)

        def build(provider: str) -> str:
            template = prompts.fill(prompts.load(prompt_path, provider), fixed or {})
            return prompts.fill(template, redacted.values)

        return self._run(build, task, gate, on_event, output, redacted.mapping)

    def generate_prompt(self, prompt: str, values: Mapping[str, str] | None = None, *,
                        task: str, pii: Policy, keep: Sequence[str] = (),
                        limit: int | None = None, gate: Gate | None = None,
                        on_event: Callable[[LLMEvent], None] | None = None,
                        schema: Any = None, as_json: bool = False,
                        **gemini: Any) -> LLMResult:
        """Send a prompt the caller assembled itself (the letter text does).

        Args:
            prompt: The prompt, with a ``{name}`` slot for each of *values*.
            values: The page text for its slots; it goes through the privacy
                filter, the prompt never does. None: no slots.
            task: What it is for.
            pii: What the privacy filter removes from *values*.
            keep: Names never removed as a person: the firm's own name.
            limit: Keep of each value only the text before this original
                offset, cut between two words after the filter found its
                spans (:func:`shared.llm.pii.redact`): a value cut before the
                filter could split an address it then misses.
            gate: Stop and Pause of the run; None never stops.
            on_event: Gets failovers and waits for the status line.
            schema: JSON schema of the answer (dict or pydantic model).
            as_json: Ask for a JSON answer (implied by *schema*).
            **gemini: Gemini-only options, as for :meth:`generate`.

        Returns:
            The answer.

        Raises:
            LLMError: See :func:`shared.llm.retry.run`; ``PRIVACY_GATE`` when
                the filter is on and cannot load its model (nothing is sent).
            ValueError: *pii* filters but there are no *values*.
        """
        output = _output(schema, as_json, gemini)
        redacted = self._redact(values or {}, pii, keep, limit)
        filled = prompts.fill(prompt, redacted.values)
        return self._run(lambda _provider: filled, task, gate, on_event, output,
                         redacted.mapping)

    def _redact(self, values: Mapping[str, str], policy: Policy, keep: Sequence[str],
                limit: int | None = None) -> Redacted:
        """*values* through the privacy filter, only cut to *limit* while its switch is off.

        Logs the counts only, never a value.

        Raises:
            LLMError: ``PRIVACY_GATE``: the filter is on and cannot load its model.
            ValueError: *policy* filters but *values* is empty: the page text
                would reach the AI in the prompt itself, unfiltered.
        """
        if not isinstance(policy, Policy):
            raise TypeError(f"pii must be a shared.llm.pii.Policy, not {policy!r}")
        if policy in APPLIED and not values:
            raise ValueError(f"pii={policy.name} filters values, but the call has none: "
                             "pass the page text as values")
        if not self.privacy_filter():
            return redact(values, Policy.NONE, limit=limit)
        redacted = redact(values, policy, keep, limit)
        if redacted.counts:
            logger.debug(f"pii: {redacted.summary()} replaced ({policy.name})")
        return redacted

    def _run(self, build: Callable[[str], str], task: str, gate: Gate | None,
             on_event: Callable[[LLMEvent], None] | None, output: dict,
             placeholders: dict[str, str]) -> LLMResult:
        """Run the engine over the entries the task may use."""
        if task not in GEMINI_TASKS | COMMON_TASKS:
            raise ValueError(f"unknown LLM task {task!r}")
        gemini_only = task in GEMINI_TASKS or bool(output.keys() & GEMINI_OPTIONS)
        providers = {"gemini"} if gemini_only else None
        attempts = 0

        def call(entry: ListEntry) -> LLMResult:
            nonlocal attempts
            attempts += 1
            adapter = self._adapters[entry.provider]
            text, usage = adapter.generate(entry, build(entry.provider), **output)
            model = output.get("model") or entry.model
            return LLMResult(text, usage, entry, entry.provider, model, attempts - 1,
                             placeholders)

        classify = _classify_own_model if output.get("model") else _classify
        return run(call, classify, self.entries, gate or Gate(), on_event,
                   providers=providers, clock=self._clock)


#: Options only the Gemini adapter knows; a call with one runs on Gemini entries only.
GEMINI_OPTIONS = frozenset({"web_search", "model", "timeout", "thinking_budget"})


def _output(schema: Any, as_json: bool, gemini: dict[str, Any]) -> dict[str, Any]:
    """What the adapter gets besides the prompt: the output format and Gemini options.

    Only a JSON answer asks for an output format; a Gemini option is passed
    only when it is set.
    """
    unknown = gemini.keys() - GEMINI_OPTIONS
    if unknown:
        raise TypeError(f"unknown LLM option(s): {sorted(unknown)}")
    output = {"schema": schema, "as_json": as_json} if schema is not None or as_json else {}
    output.update({name: value for name, value in gemini.items() if value})
    return output


def _always_on() -> bool:
    """The privacy filter switch of a client built without settings: on."""
    return True


def _adapters(timeout: float) -> dict[str, Any]:
    """One adapter per provider, each building its SDK clients with *timeout*."""
    return {"gemini": GeminiAdapter(timeout), "openai": OpenAIAdapter(timeout),
            "claude": AnthropicAdapter(timeout)}


def _classify(exc: BaseException) -> LLMError | None:
    """The kind of an SDK error, whichever provider raised it.

    Each classifier knows only its own SDK's errors and returns None for the
    others (the SDKs share no error class).
    """
    for classify in (classify_gemini, classify_openai, classify_anthropic):
        error = classify(exc)
        if error is not None:
            return error
    return None


def _classify_own_model(exc: BaseException) -> LLMError | None:
    """As :func:`_classify`, for a call on a model of the task's own setting.

    A missing model is then that setting's fault, not the entry's: it must
    not take the entry out for every other task. The SDK error reaches the
    caller unchanged.
    """
    error = _classify(exc)
    return None if error is not None and error.kind is ErrorKind.MODEL else error


_process_lock = threading.Lock()
_process_client: LLMClient | None = None
_profile_keys: tuple[tuple[str, str], ...] = ()


def make_llm(settings: AppConfig,
             profile_keys: Sequence[tuple[str, str]] | None = None) -> LLMClient:
    """The process-wide client, brought up to date with *settings*.

    Every call rebuilds the entries from the settings; an entry keeps its
    cooldown and quota state as long as its provider, key and model stay.

    Args:
        settings: The app's settings.
        profile_keys: ``(profile name, key)`` of the old per-profile Gemini
            keys (``ProfileManager.profile_gemini_keys()``), appended to the
            list; None keeps the ones of the last call.

    Returns:
        The client every run shares.
    """
    global _process_client, _profile_keys
    with _process_lock:
        if profile_keys is not None:
            _profile_keys = tuple(profile_keys)
        entries = list_entries(settings.llm, _profile_keys)
        rpm = settings.gemini.requests_per_minute
        if _process_client is None:
            _process_client = LLMClient(FailoverList(entries, requests_per_minute=rpm),
                                        timeout=settings.llm.timeout)
        else:
            _process_client.entries.update(entries, rpm)
            _process_client.set_timeout(settings.llm.timeout)
        # Read at each call, so a switch saved in the settings applies at once.
        _process_client.privacy_filter = lambda: settings.llm.privacy_filter
        return _process_client

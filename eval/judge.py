#!/usr/bin/env python3
"""The LLM judge: the same questions the human answered, asked of a model.

A judge is only useful once it has been shown to agree with the human on
documents it was not tuned against — that is what ``run_eval calibrate``
measures, and until it clears the agreement bar its labels are worth nothing at
scale. Everything here is therefore built to keep that measurement honest:

* **Blind.** The judge sees the document text and its language. It never sees
  the extractor's own status, signal score or junk verdict, so its answers
  cannot be a paraphrase of the thing being graded.
* **Identical questions.** The prompt's question block is generated from the
  same :class:`~eval.tasks.Task` field descriptions that the human sheet is
  rendered from, so the two raters are never quietly answering different
  questions.
* **Constrained.** The task's response schema is passed to the SDK, so the
  answer is machine-readable by construction.

Reuses the application's Gemini seam — the ordered key list and the retry
engine of :mod:`shared.llm`, the model from ``config.json`` — rather than
opening a second, differently-behaved path to the same API.
"""
from __future__ import annotations

import hashlib
import logging
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from pathlib import Path

from eval.labels import SOURCE_JUDGE, LabelRecord, now_stamp
from eval.sampler import SampleItem
from eval.tasks import Task
from shared.llm.failover import FailoverList, ListEntry, make_entry
from shared.llm.gate import Gate
from shared.llm.gemini import classify_gemini
from shared.llm.retry import run

logger = logging.getLogger(__name__)

try:  # pragma: no cover - import shape depends on the installed SDK
    from google import genai
    from google.genai import types as genai_types
except ImportError:  # pragma: no cover
    genai = None  # type: ignore[assignment]
    genai_types = None  # type: ignore[assignment]

#: Seconds per request; a request without a timeout can hang the batch forever.
REQUEST_TIMEOUT_MS = 60_000

# List price of gemini-2.5-flash-lite in USD per million tokens, for the cost
# line in the run log. Only ever an estimate — it is here so a run that suddenly
# costs ten times the last one is visible in the output rather than on a bill.
PRICE_IN_PER_MTOK = 0.10
PRICE_OUT_PER_MTOK = 0.40

_PLACEHOLDER_QUESTIONS = "{{QUESTIONS}}"
_PLACEHOLDER_LANGUAGE = "{{LANGUAGE}}"
_PLACEHOLDER_DOCUMENT = "{{DOCUMENT}}"


@dataclass
class JudgeUsage:
    """Running cost of a judging pass.

    Attributes:
        calls: Successful model invocations.
        failures: Documents the judge could not label.
        tokens_in: Prompt tokens billed.
        tokens_out: Answer tokens billed.
    """

    calls: int = 0
    failures: int = 0
    tokens_in: int = 0
    tokens_out: int = 0

    @property
    def estimated_usd(self) -> float:
        """Rough cost of the pass at list price."""
        return (
            self.tokens_in * PRICE_IN_PER_MTOK
            + self.tokens_out * PRICE_OUT_PER_MTOK
        ) / 1_000_000

    def add(self, response: object) -> None:
        """Accumulate one SDK response's token usage.

        Args:
            response: A ``GenerateContentResponse``; missing usage metadata is
                tolerated and simply leaves the counters where they were.
        """
        self.calls += 1
        meta = getattr(response, "usage_metadata", None)
        if meta is None:
            return
        self.tokens_in += int(getattr(meta, "prompt_token_count", 0) or 0)
        self.tokens_out += int(getattr(meta, "candidates_token_count", 0) or 0)

    def line(self) -> str:
        """Return a one-line summary for the run log."""
        return (
            f"{self.calls} calls, {self.failures} failures, "
            f"{self.tokens_in} in / {self.tokens_out} out tokens, "
            f"~${self.estimated_usd:.4f}"
        )


@dataclass
class GeminiJudge:
    """Asks one model the task's questions about one document at a time.

    Attributes:
        task: The labelling task; supplies questions, schema and prompt file.
        prompt_template: Contents of the task's prompt file.
        model: Model id, e.g. ``gemini-2.5-flash-lite``.
        api_keys: ``{"key", "label"}`` dicts as returned by
            the Gemini entries of ``llm.entries``.
        prompt_version: Recorded on every label. A run whose prompt changed is
            not comparable with an earlier one, and this is what says so.
        usage: Token and cost tally for the pass.
    """

    task: Task
    prompt_template: str
    model: str
    api_keys: Sequence[dict]
    prompt_version: str = ""
    usage: JudgeUsage = field(default_factory=JudgeUsage)
    _clients: dict = field(default_factory=dict, repr=False)
    _entries: FailoverList | None = field(default=None, repr=False)

    def __post_init__(self) -> None:
        """Turn the keys into the ordered failover list (entry 1 first)."""
        self._entries = FailoverList([
            make_entry(number, "gemini", item["key"], self.model, item.get("label", ""))
            for number, item in enumerate(self.api_keys, 1)])

    @classmethod
    def from_config(cls, task: Task, config) -> GeminiJudge:
        """Build a judge from the application configuration.

        Args:
            task: The labelling task.
            config: A ``ConfigManager``.

        Returns:
            A ready judge.

        Raises:
            RuntimeError: When the SDK is missing, no API key is configured, or
                the prompt file cannot be read. All three are unrecoverable at
                the start of a paid batch, so they fail loudly rather than
                halfway through.
        """
        if genai is None:
            raise RuntimeError(
                "google-genai is not installed (pip install google-genai)"
            )
        gemini = [entry for entry in config.settings.llm.entries
                  if entry.provider == "gemini" and entry.api_key.strip()]
        keys = [{"key": entry.api_key.strip(), "label": entry.label} for entry in gemini]
        if not keys:
            raise RuntimeError("No Gemini entry in config.json (llm.entries)")
        path = Path(task.prompt_file)
        if not path.is_absolute():
            path = Path(__file__).resolve().parent.parent / task.prompt_file
        try:
            template = path.read_text(encoding="utf-8")
        except OSError as exc:
            raise RuntimeError(f"Cannot read {task.prompt_file}: {exc}") from exc
        return cls(
            task=task,
            prompt_template=template,
            model=gemini[0].model if gemini else "",
            api_keys=keys,
            prompt_version=prompt_version(template),
        )

    def build_prompt(self, item: SampleItem) -> str:
        """Render the prompt for one document.

        Args:
            item: The sampled document, as the annotator saw it.

        Returns:
            The full prompt text.
        """
        return (
            self.prompt_template.replace(_PLACEHOLDER_QUESTIONS, self.questions())
            .replace(_PLACEHOLDER_LANGUAGE, item.language or "unknown")
            .replace(_PLACEHOLDER_DOCUMENT, item.text)
        )

    def questions(self) -> str:
        """Return the task's questions, worded as the annotator saw them.

        Returns:
            One block per field: its name, its allowed answers and its meaning.
        """
        blocks = []
        for spec in self.task.fields:
            allowed = "free text" if spec.is_free_text else " | ".join(spec.values)
            blocks.append(f"- {spec.name} ({allowed}): {spec.description}")
        return "\n".join(blocks)

    def judge(self, item: SampleItem) -> LabelRecord | None:
        """Label one document.

        Args:
            item: The sampled document.

        Returns:
            The judge's record, or None when the call or the reply failed. A
            failure is counted and skipped rather than raised: one unreadable
            answer must not end a batch of several hundred.
        """
        prompt = self.build_prompt(item)
        try:
            raw = run(lambda entry: self._call(entry, prompt), classify_gemini,
                      self._entries, Gate(), providers={"gemini"})
        except Exception as exc:  # noqa: BLE001 — one document is not the batch
            logger.warning(f"Judge failed on {item.website}: {exc}")
            self.usage.failures += 1
            return None
        labels = self.task.parse_response(raw)
        if labels is None:
            self.usage.failures += 1
            return None
        return LabelRecord(
            website=item.website,
            task=self.task.name,
            task_version=self.task.version,
            labels=labels,
            source=SOURCE_JUDGE,
            annotator=self.model,
            labeled_at=now_stamp(),
            stratum=item.stratum,
            weight=item.weight,
            split=item.split,
            meta={"prompt_version": self.prompt_version},
        )

    def judge_all(
        self,
        items: Sequence[SampleItem],
        on_progress: Callable[[int, int], None] | None = None,
    ) -> list[LabelRecord]:
        """Label every document in *items*.

        Args:
            items: The sampled documents.
            on_progress: Called with ``(done, total)`` after each document.

        Returns:
            One record per successfully judged document.
        """
        records: list[LabelRecord] = []
        for index, item in enumerate(items, 1):
            record = self.judge(item)
            if record is not None:
                records.append(record)
            if on_progress is not None:
                on_progress(index, len(items))
        logger.info(f"Judging finished: {self.usage.line()}")
        return records

    def _call(self, entry: ListEntry, prompt: str) -> str:
        """Send one constrained, deterministic request on *entry*.

        Args:
            entry: The key list's entry the retry engine picked.
            prompt: The rendered prompt.

        Returns:
            The response text.

        Raises:
            Exception: Propagated so the retry engine can classify it (a
                minute limit moves to the next key, a 5xx waits).
        """
        if entry.id not in self._clients:
            self._clients[entry.id] = genai.Client(
                api_key=entry.api_key,
                http_options=genai_types.HttpOptions(timeout=REQUEST_TIMEOUT_MS))
        response = self._clients[entry.id].models.generate_content(
            model=self.model,
            contents=prompt,
            config={
                "response_mime_type": "application/json",
                "response_schema": self.task.response_schema(),
                # A judge that answers differently on a re-run cannot be
                # calibrated: the agreement figure would move on its own.
                "temperature": 0.0,
            },
        )
        self.usage.add(response)
        return response.text


def prompt_version(template: str) -> str:
    """Return a short, stable fingerprint of a prompt.

    Recorded on every judged label so two runs made with different prompt
    wording are never silently compared.

    Args:
        template: The prompt text.

    Returns:
        First 12 hex characters of its sha256.
    """
    return hashlib.sha256(template.encode("utf-8")).hexdigest()[:12]

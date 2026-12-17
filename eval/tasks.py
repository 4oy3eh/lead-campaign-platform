#!/usr/bin/env python3
"""What a labelling task *is* — the one seam that makes the harness reusable.

The sampler, the label store, the judge and the metrics are written against
:class:`Task` rather than against document quality, so the second task (was the
right WZ 2025 code assigned?) reuses all of them by declaring its label fields
here instead of forking the harness.

A task owns four things and nothing else: the label fields, the Gemini response
schema derived from them, the prompt file, and how a model reply becomes a
label dict. Pure — no I/O, no Gemini, no database.
"""
from __future__ import annotations

import json
import logging
from collections.abc import Mapping
from dataclasses import dataclass

logger = logging.getLogger(__name__)

# Value used for a conditional field that does not apply to this document
# (``junk_kind`` on a document that is not junk). Stored explicitly rather than
# omitted, so a missing key always means "not labelled yet".
NOT_APPLICABLE = "-"


@dataclass(frozen=True)
class LabelField:
    """One question asked about a document.

    Attributes:
        name: Key under which the answer is stored in a label dict.
        values: Allowed answers; empty means free text.
        description: Shown to the annotator and pasted into the judge prompt,
            so both are answering literally the same question.
        required_when: ``(field, value)`` pair — the field only applies when
            that other answer was given. None means always required.
    """

    name: str
    values: tuple[str, ...] = ()
    description: str = ""
    required_when: tuple[str, str] | None = None

    @property
    def is_free_text(self) -> bool:
        """Whether the field takes prose rather than one of a fixed set."""
        return not self.values


@dataclass(frozen=True)
class Task:
    """A labelling task: its questions, its prompt, and how replies are read.

    Attributes:
        name: Stable identifier, written into every label record and used to
            name the golden file. Never rename one — old labels would orphan.
        version: Bumped whenever the label set or its meaning changes. Records
            carry it so a metrics run can refuse to mix incompatible vintages.
        fields: The questions, in the order a human should answer them.
        prompt_file: Path of the judge prompt, relative to the project root.
    """

    name: str
    version: str
    fields: tuple[LabelField, ...]
    prompt_file: str

    def field(self, name: str) -> LabelField | None:
        """Return the field called *name*, or None.

        Args:
            name: Field name.

        Returns:
            The matching :class:`LabelField`, or None when the task has none.
        """
        for spec in self.fields:
            if spec.name == name:
                return spec
        return None

    @property
    def categorical_fields(self) -> tuple[str, ...]:
        """Names of the fields metrics can be computed over (non-free-text)."""
        return tuple(f.name for f in self.fields if not f.is_free_text)

    def response_schema(self) -> dict:
        """Return the Gemini ``response_schema`` for this task's questions.

        Constrained decoding does the validation the parser would otherwise do
        by hand: the model physically cannot answer outside the enum. The
        conditional field carries :data:`NOT_APPLICABLE` in its enum, because a
        schema cannot express "required only when another field says junk".

        Returns:
            Schema dict in the OpenAPI subset the google-genai SDK accepts.
        """
        properties: dict[str, dict] = {}
        for spec in self.fields:
            if spec.is_free_text:
                properties[spec.name] = {"type": "STRING"}
                continue
            values = list(spec.values)
            if spec.required_when and NOT_APPLICABLE not in values:
                values.append(NOT_APPLICABLE)
            properties[spec.name] = {"type": "STRING", "enum": values}
        return {
            "type": "OBJECT",
            "properties": properties,
            "required": [f.name for f in self.fields],
        }

    def validate(self, labels: Mapping[str, object]) -> tuple[str, ...]:
        """Report everything wrong with a label dict.

        Args:
            labels: Answers keyed by field name.

        Returns:
            Human-readable problems, empty when the dict is a complete and
            legal answer to this task. Returned rather than raised: the CLI
            reports every bad row of a hand-edited golden file at once instead
            of stopping at the first.
        """
        problems: list[str] = []
        for spec in self.fields:
            raw = labels.get(spec.name)
            applies = self._applies(spec, labels)
            if raw is None or raw == "":
                if applies and not spec.is_free_text:
                    problems.append(f"{spec.name}: missing")
                continue
            if spec.is_free_text:
                continue
            if not applies:
                if raw != NOT_APPLICABLE:
                    problems.append(
                        f"{spec.name}: {raw!r} given, but the field does not apply"
                    )
                continue
            if raw not in spec.values:
                problems.append(f"{spec.name}: {raw!r} is not one of {spec.values}")
        return tuple(problems)

    def normalize(self, labels: Mapping[str, object]) -> dict[str, str]:
        """Return *labels* as clean strings with inapplicable fields blanked.

        Args:
            labels: Answers keyed by field name, possibly with stray casing,
                surrounding whitespace, or a junk_kind on a document that is
                not junk.

        Returns:
            A dict holding every field of the task.
        """
        cleaned: dict[str, str] = {}
        for spec in self.fields:
            raw = labels.get(spec.name)
            value = "" if raw is None else str(raw).strip()
            cleaned[spec.name] = value if spec.is_free_text else value.lower()
        for spec in self.fields:
            if not spec.is_free_text and not self._applies(spec, cleaned):
                cleaned[spec.name] = NOT_APPLICABLE
        return cleaned

    def parse_response(self, raw: str) -> dict[str, str] | None:
        """Turn one judge reply into a normalised label dict.

        Args:
            raw: The model's response text. JSON mode is on, so this is
                expected to be a bare object, but a fenced block is tolerated
                because rejecting one costs a paid call.

        Returns:
            The normalised labels, or None when the reply is unusable.
        """
        text = (raw or "").strip()
        if text.startswith("```"):
            text = text.strip("`")
            _, _, text = text.partition("\n")
        try:
            data = json.loads(text)
        except (ValueError, TypeError) as exc:
            logger.warning(f"Judge reply is not JSON: {exc}")
            return None
        if not isinstance(data, dict):
            logger.warning(f"Judge reply is a {type(data).__name__}, not an object")
            return None
        return self.normalize(data)

    def _applies(self, spec: LabelField, labels: Mapping[str, object]) -> bool:
        """Whether *spec* is answerable given the other answers.

        Args:
            spec: The field under test.
            labels: The answers so far.

        Returns:
            True when the field has no condition or its condition is met.
        """
        if spec.required_when is None:
            return True
        other, expected = spec.required_when
        return str(labels.get(other, "")).strip().lower() == expected


# Junk categories as named by enrichment.site_extractor.assemble.detect_junk,
# plus an escape hatch for junk the detector has no verdict for — without it an
# annotator has to force a wrong category, and the confusion matrix inherits
# the mistake.
JUNK_KINDS: tuple[str, ...] = (
    "parked",
    "hijacked",
    "blocked",
    "error_dump",
    "consent_banner",
    "unrendered_template",
    "other",
)

DOC_QUALITY_TASK = Task(
    name="doc_quality",
    version="1",
    prompt_file="prompts/eval_doc_quality.txt",
    fields=(
        LabelField(
            name="is_real_business",
            values=("yes", "no", "unsure"),
            description=(
                "Does this text come from the website of a real, operating "
                "business or organisation? Answer no for a parked domain, a "
                "hosting placeholder, a hijacked or spam page, an error page, "
                "or a page with no content at all. Answer unsure only when the "
                "text genuinely could be either."
            ),
        ),
        LabelField(
            name="has_classifiable_signal",
            values=("yes", "no"),
            description=(
                "Does the text say what the business actually does, well "
                "enough to place it in an industry taxonomy? A single trade "
                "word is enough - 'Tanzschule', 'CNC Drehtechnik' - while a "
                "company name and a welcome greeting are not. This is a "
                "separate question from the one above: a real business can "
                "have a document that identifies it without saying what it "
                "sells, and that document is useless to a classifier."
            ),
        ),
        LabelField(
            name="correct_status",
            values=("ok", "empty", "junk", "dead"),
            description=(
                "The status this document should carry. ok: usable text from a "
                "real site. empty: a real site whose text says nothing usable, "
                "or no text at all. junk: not a real company's page - parked, "
                "hijacked, blocked, an error dump, a cookie wall or an "
                "unrendered template. dead: the site could not be reached at "
                "all, so there is no text to read."
            ),
        ),
        LabelField(
            name="junk_kind",
            values=JUNK_KINDS,
            required_when=("correct_status", "junk"),
            description=(
                "Which kind of junk. parked: a domain-for-sale or registrar "
                "holding page. hijacked: a real domain now serving unrelated "
                "spam, usually gambling or pharma. blocked: a bot wall or "
                "captcha. error_dump: a server error or stack trace. "
                "consent_banner: nothing but a cookie dialog. "
                "unrendered_template: raw template placeholders such as "
                "{{title}}. other: junk that fits none of these."
            ),
        ),
        LabelField(
            name="note",
            description="Why this was a hard call. One line, free text.",
        ),
    ),
)

# Placeholder for the next task on this harness: given a document and the WZ
# 2025 code a classifier assigned, was the code right? Deliberately a skeleton
# — its label set follows the classifier's output shape, which does not exist
# yet, and inventing it now would be a fiction to maintain.
WZ_CODE_TASK: Task | None = None

TASKS: dict[str, Task] = {DOC_QUALITY_TASK.name: DOC_QUALITY_TASK}


def get_task(name: str) -> Task:
    """Return the task registered under *name*.

    Args:
        name: Task identifier, e.g. ``doc_quality``.

    Returns:
        The task.

    Raises:
        KeyError: When no such task is registered — a typo on the command line
            must not silently evaluate the wrong thing.
    """
    if name not in TASKS:
        raise KeyError(f"Unknown task {name!r}; known: {sorted(TASKS)}")
    return TASKS[name]

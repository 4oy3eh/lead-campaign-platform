"""The AI calls of the CEO modes of the AI Enricher (validation, extraction).

They go through the process-wide LLM client with a JSON schema per task, so
the model answers in the shape of :class:`CEOValidationBatch` or
:class:`CEOExtractionResult`.
"""

from __future__ import annotations

import json
import logging
import re
import unicodedata
from collections.abc import Callable
from typing import Literal, Optional

from pydantic import BaseModel, Field, ValidationError

from shared.llm.gate import Gate
from shared.llm.pii import Policy, restore_exact
from shared.llm.retry import LLMEvent

logger = logging.getLogger(__name__)

#: The German letters a name may be written without: the prompt itself turns
#: "Mueller" into "Müller", so both spellings are one word. ``ł`` and ``ø``
#: have no accent to drop, so they are spelled out too.
_UMLAUTS = str.maketrans({"ä": "ae", "ö": "oe", "ü": "ue", "ß": "ss", "ł": "l", "ø": "o"})
_WORD = re.compile(r"[^\W_]+")
#: An academic title the corrected name may carry in front: "Dr.", "Prof.",
#: "Dipl.-Ing.", "Dr. med.". No single letter: "H. Müller" is an initial.
_TITLE = re.compile(r"(?:(?:prof|dr|dipl|ing|med|dent|vet|phil|rer|nat|jur|oec|pol|kfm|kffr)"
                    r"\.-?)+", re.IGNORECASE)


# ============================================================================
# Pydantic Models for Structured Output
# ============================================================================

class CEOValidationResult(BaseModel):
    """Single CEO validation result"""
    id: int = Field(description="Company ID")
    ceo_name: Optional[str] = Field(description="Corrected CEO name or null if NICHTNAME")
    ceo_gender: Optional[Literal["Herr", "Frau"]] = Field(description="Gender or null if NICHTNAME")
    valid: bool = Field(description="True if valid person name, False if NICHTNAME")
    confidence: float = Field(description="Confidence score 0.0-1.0", ge=0.0, le=1.0)
    reason: str = Field(default="", description="Reason if NICHTNAME or low confidence")


class CEOValidationBatch(BaseModel):
    """Batch validation response"""
    results: list[CEOValidationResult]


class CEOExtractionResult(BaseModel):
    """Single CEO extraction result"""
    id: int = Field(description="Company ID")
    ceo_name: str = Field(description="Extracted CEO name or 'unavailable'")
    ceo_gender: Optional[Literal["Herr", "Frau"]] = Field(description="Gender or null if not found")
    found: bool = Field(description="True if CEO found in impressum")
    confidence: float = Field(description="Confidence score 0.0-1.0", ge=0.0, le=1.0)
    reason: str = Field(default="", description="Explanation if not found or low confidence")


# ============================================================================
# Client
# ============================================================================

class CeoClient:
    """Validates and extracts CEO names through the LLM client.

    Args:
        llm: The process-wide ``shared.llm.client.LLMClient``.
        gate: Stop of the run, for the client's waits.
        on_event: Gets the client's failovers and waits.
    """

    def __init__(self, llm: object, gate: Gate | None = None,
                 on_event: Callable[[LLMEvent], None] | None = None) -> None:
        """Remember the client and the run's Stop."""
        self._llm = llm
        self._gate = gate
        self._on_event = on_event
        #: Validation answers dropped so far (:func:`_within_the_batch`).
        self.dropped = 0

    def _ask(self, prompt: str, schema: type[BaseModel], pii: Policy,
             values: dict[str, str] | None = None) -> str:
        """Send *prompt*; the answer text in the shape of *schema*, placeholders restored.

        Args:
            prompt: The prompt, with a ``{name}`` slot for each of *values*.
            schema: The answer's shape.
            pii: What the privacy filter removes from *values*.
            values: The page text for its slots.

        Raises:
            LLMError: Through the LLM client: see :mod:`shared.llm.retry`;
                ``PRIVACY_GATE`` when the filter is on and unavailable.
        """
        result = self._llm.generate_prompt(prompt, values, task="enrichment", pii=pii,
                                           schema=schema, gate=self._gate,
                                           on_event=self._on_event)
        return restore_exact(result.text, result.placeholders)

    def validate_ceo_names_batch(self, companies: list[dict],
                                 prompt_text: str) -> list[CEOValidationResult]:
        """Validate the CEO names of a batch of companies.

        Args:
            companies: ``{"id", "ceo_name", "ceo_gender"}`` per company.
            prompt_text: The validation prompt.

        Returns:
            One result per company of the batch the model answered for,
            checked by :func:`_within_the_batch`; [] when the answer is not
            in the schema.

        Raises:
            LLMError: The AI did not answer (see :mod:`shared.llm.retry`).
        """
        items = [{"id": c["id"], "ceo_name": c["ceo_name"], "ceo_gender": c["ceo_gender"]}
                 for c in companies]
        input_json = json.dumps(items, ensure_ascii=False, indent=2)
        # The names from the database are the input itself.
        text = self._ask(f"{prompt_text}\n\nINPUT:\n{input_json}", CEOValidationBatch,
                         Policy.NONE)
        try:
            result = CEOValidationBatch.model_validate_json(text)
        except ValidationError as exc:
            logger.error(f"CEO validation answer not in the schema: {exc} | {text[:200]}")
            return []
        logger.info(f"Validated {len(result.results)} companies")
        kept = _within_the_batch(result.results, companies)
        self.dropped += len(result.results) - len(kept)
        return kept

    def extract_ceo_from_impressum(self, company_id: int, impressum_text: str,
                                   prompt_text: str) -> CEOExtractionResult:
        """Extract the CEO from an impressum text.

        Args:
            company_id: The company.
            impressum_text: Text of its impressum page.
            prompt_text: The extraction prompt.

        Returns:
            The extraction result.

        Raises:
            LLMError: The AI did not answer (see :mod:`shared.llm.retry`).
            ValidationError: The answer is not in the schema.
        """
        # The imprint goes through the privacy filter as a value, never
        # spliced into the prompt: its phones and IBANs are removed.
        prompt = (f"{prompt_text}\n\nCompany ID: {company_id}\n\n"
                  "Impressum Text:\n{impressum_page}\n")
        text = self._ask(prompt, CEOExtractionResult, Policy.MINIMISE,
                         {"impressum_page": impressum_text})
        try:
            return CEOExtractionResult.model_validate_json(text)
        except ValidationError:
            logger.error(f"CEO extraction answer not in the schema (id={company_id}): "
                         f"{text[:200]}")
            raise


# ============================================================================
# Helper Functions
# ============================================================================

def _within_the_batch(results: list[CEOValidationResult],
                      companies: list[dict]) -> list[CEOValidationResult]:
    """The answers that may change a stored name; the log names ids only.

    The stored names come from websites and the batch is one prompt, so a
    name can steer the answer for another firm or into a name of its own.
    An answer for an id that was not sent is dropped. A corrected name must
    be made of words the stored name holds (:func:`_holds`); otherwise a
    valid answer is dropped, so the stored name stays, and an answer that
    says "no name" stays one, without the name.

    Args:
        results: The model's answers.
        companies: The batch that was sent, with ``id`` and ``ceo_name``.

    Returns:
        The answers to apply, in their order.
    """
    stored = {company["id"]: company.get("ceo_name") or "" for company in companies}
    kept = []
    for result in results:
        if result.id not in stored:
            logger.warning(f"CEO validation: answer for id={result.id} was not asked for, dropped")
            continue
        if result.ceo_name and not _holds(stored[result.id], result.ceo_name):
            logger.warning(f"CEO validation (id={result.id}): the corrected name is not "
                           f"in the stored one, the stored name stays")
            if result.valid:
                continue
            result = result.model_copy(update={"ceo_name": None, "ceo_gender": None})
        kept.append(result)
    return kept


def _holds(stored: str, name: str) -> bool:
    """True when every word of *name* occurs in *stored*.

    Compared without case, accents and the spaces of *stored*: "Mueller" holds
    "Müller", and "Hans Müller" is in a stored "Geschäftsführer:HansMüller".
    An academic title in front of *name* (:data:`_TITLE`) needs not occur.

    Args:
        stored: The name as the database holds it.
        name: The name the model wrote.
    """
    letters = "".join(_WORD.findall(_folded(stored)))
    tokens = name.split()
    while tokens and _TITLE.fullmatch(tokens[0]):
        tokens.pop(0)
    words = _WORD.findall(_folded(" ".join(tokens)))
    return bool(words) and all(word in letters for word in words)


def _folded(text: str) -> str:
    """*text* in lower case, umlauts written out, other accents dropped."""
    plain = unicodedata.normalize("NFC", text).casefold().translate(_UMLAUTS)
    return "".join(char for char in unicodedata.normalize("NFKD", plain)
                   if not unicodedata.combining(char))


def load_prompt(prompt_file: str) -> str:
    """Load prompt from file"""
    try:
        with open(prompt_file, 'r', encoding='utf-8') as f:
            return f.read()
    except Exception as e:
        logger.error(f"[ERROR] Failed to load prompt: {e}")
        raise

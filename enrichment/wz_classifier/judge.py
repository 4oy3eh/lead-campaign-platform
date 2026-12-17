#!/usr/bin/env python3
"""LLM judge — picks the WZ 2025 code from the retriever's candidates.

The retriever answers *which codes are plausible*; the judge answers *which one
is right*, using the part of the catalog an embedding cannot represent: the
Ausschlüsse ("umfasst nicht: Rechtsberatung, siehe 69.10"), the
Vermittlung-versus-own-business distinction, and the difference between
manufacturing, trading and repairing the same product.

Two design points carried over from the eval stage:

**The judge is biased toward assigning a code.** WZ 2025 covers essentially
every organised activity — libraries, allotment associations, parishes and
holiday flats all have codes. The eval stage caught a judge calling exactly
those "unclassifiable". A wrong code with low confidence is visible and
correctable; a wrong ``KEINER`` loses the company silently. The prompt says so,
and :data:`NO_CODE` is only reachable when no candidate fits at all.

**The model's confidence is one signal, not the answer.** A self-reported
percentage from an LLM is poorly calibrated, so the judge emits a coarse
ordinal (``hoch`` / ``mittel`` / ``niedrig``) and
:func:`combined_confidence` folds it together with the retriever's rank and
whether the judge could quote evidence. The probe run showed why a cosine
cannot stand in for this: scores spanned 0.59–0.74 for right and wrong answers
alike.
"""
from __future__ import annotations

import json
import logging
import re
from dataclasses import dataclass, field

from enrichment.wz_classifier.index import Candidate
from shared.wz_taxonomy import get_node, normalize_code

logger = logging.getLogger(__name__)

PROMPT_PATH = "prompts/wz_classify.txt"
#: The "short" profile's prompt, written for gemini-2.5-flash-lite (WZ lab
#: round lr1, role Q): a "wer" sentence first, five Merksätze, examples.
SHORT_PROMPT_PATH = "prompts/wz_classify_short.txt"

#: Answer shapes: ``standard`` (the V4 schema) and ``short`` (a ``wer``
#: sentence first, a quote before each secondary code).
SCHEMA_SHAPES = ("standard", "short")

#: Sentinel the model emits when no candidate fits. Not a WZ code.
NO_CODE = "KEINER"

#: Ordinal confidence levels, weakest first.
CONFIDENCE_LEVELS = ("niedrig", "mittel", "hoch")

#: Numeric weight per level, for combining signals.
_CONFIDENCE_WEIGHT = {"niedrig": 0.25, "mittel": 0.55, "hoch": 0.85}

#: How much of a document the judge sees. The judge model's window is far
#: larger than the embedder's, so this is about cost and attention, not limits.
DOCUMENT_CHAR_LIMIT = 12000

#: Retriever ranks that count as strong agreement when the judge picks them.
_STRONG_RANK = 3

#: Upper bound on combined confidence. See :func:`combined_confidence`.
_CONFIDENCE_CEILING = 0.95

#: Further business areas per site. Three since 2026-10-12: a site that
#: explicitly offers several businesses (Autohaus: Verkauf, Werkstatt,
#: Waschanlage) gets one code each; measured on the multi-activity set
#: (data/wz2025/eval/README.md), 41 % -> 57 % of them found.
MAX_SECONDARY_CODES = 3


@dataclass(frozen=True)
class SecondaryCode:
    """An additional, independent line of business.

    Attributes:
        code: WZ 2025 Unterklasse.
        confidence: One of :data:`CONFIDENCE_LEVELS`.
    """

    code: str
    confidence: str


@dataclass
class Verdict:
    """What the judge decided for one document.

    Attributes:
        primary_code: WZ 2025 code, or ``""`` when the judge answered
            :data:`NO_CODE` or emitted something unusable.
        primary_confidence: The model's own ordinal confidence.
        evidence: Verbatim quote from the document backing the choice.
        secondary_codes: Up to two further business areas.
        language_mismatch: The document is not German and may not describe a
            German company.
        retriever_rank: 1-based rank the chosen code had among candidates, or
            None when the judge picked nothing.
        confidence: Combined confidence in ``[0, 1]`` — see
            :func:`combined_confidence`.
        parse_error: The response could not be read at all. Distinct from a
            refusal: ``KEINER`` is the judge deciding, this is the judge's
            answer being lost. Conflating them silently inflates the refusal
            rate and charges the classifier for an instrumentation failure.
        finish_reason: Why generation stopped (``STOP``, ``MAX_TOKENS``,
            ``SAFETY`` ...), as the caller passed it to :func:`parse_verdict`;
            ``""`` when unknown. Kept because a response cut off at the output
            ceiling and one that was never written look the same otherwise.
        raw: The parsed model response, kept for the pilot report.
    """

    primary_code: str = ""
    primary_confidence: str = "niedrig"
    evidence: str = ""
    secondary_codes: tuple[SecondaryCode, ...] = ()
    language_mismatch: bool = False
    retriever_rank: int | None = None
    confidence: float = 0.0
    parse_error: str = ""
    finish_reason: str = ""
    raw: dict = field(default_factory=dict)

    @property
    def refused(self) -> bool:
        """Whether the judge deliberately assigned no code."""
        return not self.primary_code and not self.parse_error

    @property
    def assigned(self) -> bool:
        """Whether a WZ code was assigned at all."""
        return bool(self.primary_code)

    def all_codes(self) -> tuple[str, ...]:
        """Primary plus secondary codes, in order.

        Returns:
            Every code this verdict assigns.
        """
        if not self.primary_code:
            return ()
        return (self.primary_code, *(s.code for s in self.secondary_codes))


def response_schema(candidates: list[Candidate], shape: str = "standard") -> dict:
    """Gemini ``response_schema`` constraining codes to the candidate list.

    Constrained decoding is what makes the judge's output safe to store without
    a validation pass: the model physically cannot emit a code outside the
    retrieved candidates, so a hallucinated or retired WZ 2008 code never
    reaches the pilot table.

    The SDK keeps the order of ``properties``, and the model writes the fields
    in that order. The ``short`` shape uses it: the model first says who runs
    the site (``wer``), and quotes the offer (``zitat``) before each secondary
    code. ``parse_verdict`` ignores both fields.

    Args:
        candidates: Retrieved candidates the judge may choose from.
        shape: One of :data:`SCHEMA_SHAPES`.

    Returns:
        Schema dict for ``config={"response_schema": ...}``.

    Raises:
        ValueError: An unknown shape.
    """
    if shape not in SCHEMA_SHAPES:
        raise ValueError(f"schema shape {shape!r} is not one of {SCHEMA_SHAPES}")
    schema = _standard_schema([candidate.code for candidate in candidates])
    return _short_schema(schema) if shape == "short" else schema


def _short_schema(schema: dict) -> dict:
    """The standard schema reordered for the ``short`` profile.

    Args:
        schema: A fresh standard schema; changed in place.

    Returns:
        ``wer``, then primary code, evidence and confidence, then secondary
        codes as ``{zitat, code, confidence}``, then the language flag; every
        field required.
    """
    props = schema["properties"]
    item = props["secondary_codes"]["items"]
    item["properties"] = {"zitat": {"type": "STRING"}, **item["properties"]}
    item["required"] = ["zitat", *item["required"]]
    order = ("primary_code", "primary_evidence", "primary_confidence",
             "secondary_codes", "language_mismatch")
    schema["properties"] = {"wer": {"type": "STRING"}, **{k: props[k] for k in order}}
    schema["required"] = list(schema["properties"])
    return schema


def _standard_schema(codes: list[str]) -> dict:
    """The V4 answer schema over *codes* (see :func:`response_schema`)."""
    return {
        "type": "OBJECT",
        "properties": {
            "primary_code": {"type": "STRING", "enum": [*codes, NO_CODE]},
            "primary_confidence": {"type": "STRING",
                                   "enum": list(CONFIDENCE_LEVELS)},
            "primary_evidence": {"type": "STRING"},
            "secondary_codes": {
                "type": "ARRAY",
                "maxItems": MAX_SECONDARY_CODES,
                "items": {
                    "type": "OBJECT",
                    "properties": {
                        "code": {"type": "STRING", "enum": codes},
                        "confidence": {"type": "STRING",
                                       "enum": list(CONFIDENCE_LEVELS)},
                    },
                    "required": ["code", "confidence"],
                },
            },
            "language_mismatch": {"type": "BOOLEAN"},
        },
        "required": ["primary_code", "primary_confidence", "primary_evidence",
                     "secondary_codes", "language_mismatch"],
    }


def format_candidates(candidates: list[Candidate], detailed: int = 0) -> str:
    """Render candidates as the prompt's numbered list.

    Each entry carries the title, the breadcrumb that disambiguates repeated
    leaf titles, the positive Erläuterung, and — deliberately — the
    *Ausschlüsse*. The exclusions are the judge's main advantage over the
    retriever: an embedding cannot represent "this is NOT us, see 69.10", and
    a language model can.

    Args:
        candidates: Retrieved candidates, best first.
        detailed: Entries that get the Erläuterung and Ausschlüsse; the rest
            get their title line only. 0 renders every entry in full.

    Returns:
        The block substituted into ``{candidates}``.
    """
    blocks = []
    for rank, candidate in enumerate(candidates, 1):
        node = get_node(candidate.code)
        if node is None:
            continue
        lines = [f"## {rank}. {candidate.code} — {node.title}"]
        if detailed and rank > detailed:
            blocks.append(lines[0])
            continue
        if node.description:
            lines.append(f"Umfasst: {_shorten(node.description, 900)}")
        if node.excludes:
            lines.append(f"Umfasst NICHT: {_shorten(node.excludes, 700)}")
        blocks.append("\n".join(lines))
    return "\n\n".join(blocks)


def _shorten(text: str, limit: int) -> str:
    """Cut text at a word boundary.

    Args:
        text: Source text.
        limit: Maximum characters.

    Returns:
        The text, or its head plus an ellipsis.
    """
    if len(text) <= limit:
        return text
    return text[:limit].rsplit(" ", 1)[0] + " …"


#: Whitespace that does not break a line: space, tab, NBSP and the other
#: Unicode spaces (``str.isspace`` minus the line separators).
_HSPACE = r"[^\S\n\r\x0b\x0c\x1c-\x1f\x85  ]"
_HSPACE_RUN = re.compile(f"{_HSPACE}{{2,}}")
_TRAILING_HSPACE = re.compile(f"{_HSPACE}+(?=\\r?\\n|\\Z)")
_BLANK_LINES = re.compile(r"((?:\r?\n){2})(?:\r?\n)+")


def normalize_document(text: str) -> str:
    """Collapse the whitespace runs of a scraped document, and nothing else.

    In the pilot, 6 of 576 answers ran into ``max_output_tokens``: each time
    the model copied a whitespace run of the document (``"Info \\n\\t\\t\\t…"``)
    into ``primary_evidence`` and kept looping, a full output ceiling paid
    for no verdict, and at temperature 0 again on every retry. So before the
    document enters the prompt:

    * a run of two or more horizontal whitespace characters (spaces, tabs,
      NBSP and the other Unicode spaces) becomes one space;
    * horizontal whitespace at the end of a line goes;
    * three or more line breaks become two.

    A single space, tab or NBSP between words, the line breaks themselves
    and every other character are kept byte for byte, so an ordinary
    document comes out unchanged.

    Args:
        text: ``CompactSiteDoc.assembled_text``.

    Returns:
        The text with its whitespace runs collapsed.
    """
    text = _HSPACE_RUN.sub(" ", text)
    text = _TRAILING_HSPACE.sub("", text)
    return _BLANK_LINES.sub(r"\1", text)


def build_prompt(document: str, candidates: list[Candidate],
                 language: str = "de", template: str | None = None,
                 detailed: int = 0) -> str:
    """Fill the judge prompt template.

    The document's whitespace runs are collapsed first
    (:func:`normalize_document`), then it is cut to
    :data:`DOCUMENT_CHAR_LIMIT`, so whitespace no longer eats the budget.

    Args:
        document: ``CompactSiteDoc.assembled_text`` (impressum included).
        candidates: Retrieved candidates, best first.
        language: Detected document language, shown to the judge so it does not
            silently assign a German code to a foreign site.
        template: Prompt text; read from ``prompts/wz_classify.txt`` when
            omitted.
        detailed: Candidates shown in full (:func:`format_candidates`).

    Returns:
        The rendered prompt.
    """
    if template is None:
        from shared.paths import get_resource_path
        with open(get_resource_path(PROMPT_PATH), encoding="utf-8") as handle:
            template = handle.read()

    document = _shorten(normalize_document(document), DOCUMENT_CHAR_LIMIT)
    return (template
            .replace("{candidate_count}", str(len(candidates)))
            .replace("{language}", language or "unbekannt")
            .replace("{candidates}", format_candidates(candidates, detailed))
            .replace("{document}", document))


def parse_verdict(raw_text: str | None, candidates: list[Candidate],
                  finish_reason: str = "") -> Verdict:
    """Turn the model's JSON into a :class:`Verdict`.

    Every code is re-validated against both the candidate list and the live
    WZ 2025 catalog. Constrained decoding should make that impossible to fail,
    but the check is cheap and the failure it guards against — storing a code
    that is not in WZ 2025 — is silent.

    Args:
        raw_text: Raw model response. ``None`` is what the SDK's
            ``response.text`` returns when the response holds no text at all,
            typically a thinking model that spent the whole
            ``max_output_tokens`` before writing the answer.
        candidates: The candidates offered, used to recover the retriever rank.
        finish_reason: Why generation stopped, e.g. ``MAX_TOKENS``; recorded
            on the verdict and in its ``parse_error``.

    Returns:
        The parsed verdict. Unparseable or missing output yields a verdict
        with ``parse_error`` set rather than raising, so one bad response
        cannot abort a run. Such a response was still billed; the caller
        counts its tokens.
    """
    data = parse_json_object(raw_text or "")
    if not data:
        logger.warning("wz judge returned unparseable output (finish_reason %s): "
                       "%.200s", finish_reason or "?", raw_text)
        # Most often a response cut off mid-JSON by the output token limit.
        if raw_text:
            detail = f"unparseable response ({len(raw_text)} chars)"
        else:
            detail = "no response text"
        if finish_reason:
            detail += f", finish_reason {finish_reason}"
        return Verdict(parse_error=detail, finish_reason=finish_reason)

    allowed = {candidate.code: rank
               for rank, candidate in enumerate(candidates, 1)}

    primary = normalize_code(str(data.get("primary_code", "")))
    if primary not in allowed:
        if str(data.get("primary_code", "")).strip().upper() != NO_CODE:
            logger.warning("wz judge emitted off-list code %r",
                           data.get("primary_code"))
        primary = ""

    secondary: list[SecondaryCode] = []
    for entry in data.get("secondary_codes") or []:
        if not isinstance(entry, dict):
            continue
        code = normalize_code(str(entry.get("code", "")))
        # The schema cannot stop the model naming one code twice, and the
        # storage layer rejects a verdict that carries a code twice.
        if (code not in allowed or code == primary
                or code in {s.code for s in secondary}):
            continue
        secondary.append(SecondaryCode(
            code=code, confidence=_clean_level(entry.get("confidence"))))

    verdict = Verdict(
        primary_code=primary,
        primary_confidence=_clean_level(data.get("primary_confidence")),
        evidence=str(data.get("primary_evidence") or "").strip(),
        secondary_codes=tuple(secondary[:MAX_SECONDARY_CODES]),
        language_mismatch=bool(data.get("language_mismatch")),
        retriever_rank=allowed.get(primary),
        finish_reason=finish_reason,
        raw=data,
    )
    verdict.confidence = combined_confidence(verdict)
    return verdict


def _clean_level(value: object) -> str:
    """Normalise a confidence label to one of :data:`CONFIDENCE_LEVELS`.

    Args:
        value: Raw model value.

    Returns:
        A known level, defaulting to ``"niedrig"``.
    """
    text = str(value or "").strip().casefold()
    return text if text in CONFIDENCE_LEVELS else "niedrig"


def combined_confidence(verdict: Verdict) -> float:
    """Fold the judge, the retriever and the evidence into one number.

    Not the model's self-assessment, which is poorly calibrated on its own, and
    not the cosine, which the 57-probe run showed spans the same 0.59–0.74 band
    for right and wrong answers alike. The signals combined here are the ones
    that actually disagree with each other when the answer is shaky:

    * the judge's own ordinal confidence — the base;
    * whether the judge's pick was also near the top of the retriever's
      ranking — two independent methods agreeing;
    * whether the judge could quote the document — a decision backed by text
      rather than by prior;
    * a foreign-language document, which caps the result.

    Args:
        verdict: A parsed verdict with ``retriever_rank`` already set.

    Returns:
        Confidence in ``[0, 1]``; 0.0 when no code was assigned.
    """
    if not verdict.primary_code:
        return 0.0

    score = _CONFIDENCE_WEIGHT[verdict.primary_confidence]

    rank = verdict.retriever_rank
    if rank == 1:
        score += 0.10
    elif rank is not None and rank > _STRONG_RANK:
        # The judge overruled the retriever. That is allowed and sometimes
        # right, but two methods disagreeing is exactly what low confidence is
        # for.
        score -= 0.10

    if len(verdict.evidence) >= 20:
        score += 0.05
    else:
        score -= 0.05

    if verdict.language_mismatch:
        score = min(score, 0.5)

    # Capped below 1.0 on purpose. Every signal agreeing means the answer is
    # very likely right, not certain — the judge reads one website, the
    # taxonomy has 983 leaves, and the pilot has no ground truth yet. A
    # reported 1.0 would invite a downstream threshold of "accept only
    # certain", which nothing in this pipeline can earn.
    return round(max(0.0, min(_CONFIDENCE_CEILING, score)), 3)


_JSON_BLOCK = re.compile(r"\{.*\}", re.DOTALL)


def parse_json_object(raw_text: str) -> dict:
    """Extract the JSON object from a model response (shared with contacts).

    Args:
        raw_text: Raw response, possibly wrapped in a code fence.

    Returns:
        The parsed object, or ``{}`` when nothing parses.
    """
    if not raw_text:
        return {}
    try:
        parsed = json.loads(raw_text)
        return parsed if isinstance(parsed, dict) else {}
    except json.JSONDecodeError:
        pass
    match = _JSON_BLOCK.search(raw_text)
    if not match:
        return {}
    try:
        parsed = json.loads(match.group(0))
        return parsed if isinstance(parsed, dict) else {}
    except json.JSONDecodeError:
        return {}

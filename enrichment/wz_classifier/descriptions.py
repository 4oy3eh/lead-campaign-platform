#!/usr/bin/env python3
"""Curated embedding text for every WZ 2025 code — "what this business looks like".

Pure and offline: no network, no database, no Qt. Turns a taxonomy node into the
one paragraph the retriever embeds, so the same wording can be unit-tested and
diffed between index builds.

Why not just embed the official title? "Unternehmensberatung" and
"Rechtsberatung" sit close together as bare words while the businesses behind
them look nothing alike on a website. The Erläuterung says what the code
actually covers, and the 36k Destatis Stichwörter say it in the vocabulary a
company uses about itself ("Existenzgründungsberatung", "Betriebsberatung"),
which is the vocabulary the site documents are written in.

Three deliberate choices:

* **Ausschlüsse stay out.** "Umfasst nicht: Rechtsberatung, siehe 69.10" is a
  paragraph about *lawyers*; embedding it drags 70.20.0 toward exactly the
  neighbourhood the sentence rules out. Exclusions are for the LLM judge, which
  can read a negation — an embedding cannot.
* **Ancestor titles are context, not filler.** They separate codes whose leaf
  titles are identical across branches ("Sonstige … a. n. g." occurs 70+ times).
  Pass-through repeats are dropped, so the chain reads once.
* **Keywords are the truncation buffer.** The 2048-token input limit of
  ``gemini-embedding-001`` binds on a handful of codes (46.14.9 alone has 1144
  Stichwörter). Cutting keywords loses the tail of a synonym list; cutting the
  Erläuterung would lose the definition.
"""
from __future__ import annotations

import logging
from dataclasses import dataclass

from shared.wz_taxonomy import get_node, keywords, leaves, path

logger = logging.getLogger(__name__)

# German section labels for the assembled document. Kept German on purpose: the
# node text is German, and mixing languages inside one embedded string measurably
# blurs the vector.
_CONTEXT_LABEL = "Bereich"
_KEYWORD_LABEL = "Typische Tätigkeiten und Stichwörter"

# Stichwörter are joined with a pipe, not a comma: 28 804 of the 36 184 official
# search words contain a comma themselves ("Abbauhämmer (handgeführte
# Druckluftwerkzeuge), Handelsvermittlung"), so a comma-joined list reads as
# roughly twice as many, much shorter items than it has. The pipe occurs in none
# of them.
_KEYWORD_SEPARATOR = " | "


@dataclass(frozen=True)
class DescriptionConfig:
    """Shape of the text built for one code.

    Attributes:
        char_budget: Total character ceiling for the assembled document.
            ``gemini-embedding-001`` accepts 2048 tokens; German averages
            roughly 4 characters per token, so 6000 leaves headroom while
            keeping the longest documents inside the limit. The budget is
            enforced on characters rather than tokens because tokenising 983
            documents locally would mean another dependency for a bound that
            only binds on a few dozen codes.
        max_keywords: Upper bound on Stichwörter per code, applied before the
            character budget. Stops one 1144-keyword code from producing a
            document whose vector is dominated by a synonym list.
        include_context: Whether to prepend the ancestor breadcrumb.
        include_keywords: Whether to append Stichwörter at all. Off makes the
            document title + Erläuterung only — the ablation the pilot measures
            keyword value against.
    """

    char_budget: int = 6000
    max_keywords: int = 60
    include_context: bool = True
    include_keywords: bool = True


def _context_line(code: str) -> str:
    """Ancestor breadcrumb with pass-through repeats removed.

    ``70.20.0`` sits under three levels all titled "Unternehmensberatung"; only
    the levels that add a distinct word survive.

    Args:
        code: WZ 2025 code.

    Returns:
        ``"Bereich: <Abschnitt> | <Abteilung> | …"``, or ``""`` when the code
        has no ancestors worth naming.
    """
    node = get_node(code)
    if node is None:
        return ""

    seen: list[str] = []
    for ancestor_code in path(code)[:-1]:
        title = get_node(ancestor_code).title
        # Abschnitt headings are upper-case in the source and stay that way.
        # German capitalises every noun, so no case transform can restore
        # "ERBRINGUNG VON WISSENSCHAFTLICHEN DIENSTLEISTUNGEN" correctly --
        # .capitalize() lower-cases the nouns, .title() upper-cases the
        # prepositions, and both produce German that does not exist. Shouting
        # costs a few extra tokens; wrong orthography costs the match.
        if title.casefold() != node.title.casefold() and title not in seen:
            seen.append(title)
    return f"{_CONTEXT_LABEL}: {' | '.join(seen)}" if seen else ""


def _keyword_line(code: str, config: DescriptionConfig) -> str:
    """Comma-joined Stichwörter, capped at ``max_keywords``.

    Args:
        code: WZ 2025 code.
        config: Active description settings.

    Returns:
        ``"Typische Tätigkeiten und Stichwörter: a, b, c"``, or ``""`` when the
        code has none.
    """
    words = keywords(code)[:config.max_keywords]
    joined = _KEYWORD_SEPARATOR.join(words)
    return f"{_KEYWORD_LABEL}: {joined}" if words else ""


def _fit_to_budget(blocks: list[str], budget: int) -> tuple[str, bool]:
    """Join blocks under a character ceiling, dropping from the end.

    Blocks are ordered most-important-first by the caller, so the ceiling eats
    the keyword list before it touches the Erläuterung, and the title survives
    unconditionally even if it alone exceeds the budget — a document without
    its own name is worse than one slightly over.

    Args:
        blocks: Text blocks, most important first.
        budget: Character ceiling for the joined result.

    Returns:
        ``(text, truncated)`` — ``truncated`` is True when a block was dropped
        or shortened.
    """
    kept: list[str] = []
    used = 0
    truncated = False

    for index, block in enumerate(blocks):
        if not block:
            continue
        cost = len(block) + (1 if kept else 0)
        if index == 0 or used + cost <= budget:
            kept.append(block)
            used += cost
            continue
        # Partially fit the last block on a word boundary rather than dropping
        # a whole Erläuterung for the sake of a few characters.
        room = budget - used - 1
        if room > 200:
            head = block[:room].rsplit(" ", 1)[0]
            kept.append(head)
            used += len(head) + 1
        truncated = True

    return "\n".join(kept), truncated


def build_document(code: str, config: DescriptionConfig | None = None) -> str:
    """Assemble the text embedded for one WZ 2025 code.

    Args:
        code: WZ 2025 code, any form :func:`shared.wz_taxonomy.normalize_code`
            accepts.
        config: Description settings; defaults to :class:`DescriptionConfig`.

    Returns:
        The document, or ``""`` when the code is not part of WZ 2025.
    """
    config = config or DescriptionConfig()
    node = get_node(code)
    if node is None:
        return ""

    blocks = [node.title]
    if config.include_context:
        blocks.append(_context_line(node.code))
    blocks.append(node.includes)
    blocks.append(node.also_includes)
    if config.include_keywords:
        blocks.append(_keyword_line(node.code, config))

    text, truncated = _fit_to_budget(blocks, config.char_budget)
    if truncated:
        logger.debug("wz description for %s hit the %d-char budget",
                     node.code, config.char_budget)
    return text


def build_all(config: DescriptionConfig | None = None) -> dict[str, str]:
    """Build the embedding text for every Unterklasse.

    The index is built at leaf level: the 983 Unterklassen are the codes a
    result may carry, and every higher level is reachable from them through
    :func:`shared.wz_taxonomy.path`.

    Args:
        config: Description settings; defaults to :class:`DescriptionConfig`.

    Returns:
        ``code → document`` for all 983 leaves, in catalog order.
    """
    config = config or DescriptionConfig()
    documents = {code: build_document(code, config) for code in leaves()}

    lengths = sorted(len(text) for text in documents.values())
    at_budget = sum(1 for length in lengths if length >= config.char_budget - 1)
    logger.info(
        "wz descriptions: %d codes, median %d chars, max %d, %d at budget",
        len(documents), lengths[len(lengths) // 2], lengths[-1], at_budget,
    )
    return documents

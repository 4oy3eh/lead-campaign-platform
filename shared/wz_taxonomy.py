"""WZ 2025 taxonomy — the classifier's single source of truth for industry codes.

WZ 2025 ONLY. This module never sees a WZ 2008 code: the catalog is built from
the WZ 2025 export alone (:mod:`shared.wz_catalog_build`) and
:func:`normalize_code` rejects anything that is not a live WZ 2025 code. The two
editions share the same code *shape* (``62.01.1``), so a stray WZ 2008 value
would look valid while meaning something else — hence validation is by lookup,
never by pattern.

The tree has five levels:

    1 Abschnitt     A            22 nodes
    2 Abteilung     01           87
    3 Gruppe        01.1        287
    4 Klasse        01.11       651
    5 Unterklasse   01.11.0     983   ← the classification target

Everything is DERIVED from ``data/wz2025/catalog.json``:

  * :data:`LEAF_CODES`      — the closed enum the LLM judge may emit
  * :func:`path`            — Abschnitt→Unterklasse chain of a code
  * :func:`effective_leaf`  — collapses *durchlaufende* chains (see below)

**Durchlaufende Positionen.** Where a level has a single child carrying the same
title, the intermediate levels add nothing: ``70.2 Unternehmensberatung`` →
``70.20 Unternehmensberatung`` → ``70.20.0 Unternehmensberatung``. 630 of 1047
parents are such pass-throughs. Retrieval and judging happen on
:func:`effective_leaf` so the model is never asked to choose between three
spellings of one concept.
"""
from __future__ import annotations

import json
from dataclasses import dataclass
from functools import lru_cache
from typing import Iterator

from shared.paths import get_resource_path

WZ_VERSION = "WZ 2025"

CATALOG_PATH = "data/wz2025/catalog.json"
KEYWORDS_PATH = "data/wz2025/keywords.json"

#: The level a classification result is expressed at.
LEAF_LEVEL = 5

LEVEL_NAMES: dict[int, str] = {
    1: "Abschnitt",
    2: "Abteilung",
    3: "Gruppe",
    4: "Klasse",
    5: "Unterklasse",
}


@dataclass(frozen=True)
class WZNode:
    """One node of the WZ 2025 tree.

    Attributes:
        code: WZ 2025 key (``"A"``, ``"70"``, ``"70.2"``, ``"70.20"``,
            ``"70.20.0"``).
        level: 1 (Abschnitt) … 5 (Unterklasse).
        parent: Code of the parent node, None for an Abschnitt.
        title: Official German designation.
        includes: *Einschlüsse* — what the position covers.
        also_includes: *Umfasst ferner* — additional activities it covers.
        excludes: *Ausschlüsse* — what belongs elsewhere, with the target code.
            Negative signal: useful to the judge, harmful in embedding text.
    """

    code: str
    level: int
    parent: str | None
    title: str
    includes: str
    also_includes: str
    excludes: str

    @property
    def level_name(self) -> str:
        """German name of this node's level (``"Unterklasse"``)."""
        return LEVEL_NAMES[self.level]

    @property
    def is_leaf(self) -> bool:
        """True for an Unterklasse — the level results are expressed at."""
        return self.level == LEAF_LEVEL

    @property
    def description(self) -> str:
        """Positive Erläuterung text: includes plus *umfasst ferner*.

        Deliberately excludes the *Ausschlüsse*, which describe what the code
        is NOT and would pull an embedding towards the wrong neighbourhood.
        """
        return " ".join(part for part in (self.includes, self.also_includes) if part)


@dataclass(frozen=True)
class _Catalog:
    """Loaded catalog with its derived indexes.

    Attributes:
        nodes: ``code → WZNode`` for all 2030 positions.
        children: ``code → tuple of child codes`` in catalog order.
        leaves: The 983 Unterklassen in catalog order.
        snapshot: Destatis snapshot date the catalog was built from.
    """

    nodes: dict[str, WZNode]
    children: dict[str, tuple[str, ...]]
    leaves: tuple[str, ...]
    snapshot: str


@lru_cache(maxsize=1)
def _catalog() -> _Catalog:
    """Load and index ``catalog.json`` once per process.

    Returns:
        The parsed catalog with its child index.

    Raises:
        ValueError: The file on disk is not a WZ 2025 catalog.
    """
    path = get_resource_path(CATALOG_PATH)
    with open(path, encoding="utf-8") as handle:
        raw = json.load(handle)

    if raw.get("version") != WZ_VERSION:
        raise ValueError(
            f"{path} declares version {raw.get('version')!r}, expected "
            f"{WZ_VERSION!r} — refusing to load a foreign classification"
        )

    nodes: dict[str, WZNode] = {}
    children: dict[str, list[str]] = {}
    for entry in raw["nodes"]:
        node = WZNode(
            code=entry["code"],
            level=entry["level"],
            parent=entry["parent"],
            title=entry["title"],
            includes=entry["includes"],
            also_includes=entry["also_includes"],
            excludes=entry["excludes"],
        )
        nodes[node.code] = node
        children.setdefault(node.code, [])
        if node.parent is not None:
            children.setdefault(node.parent, []).append(node.code)

    return _Catalog(
        nodes=nodes,
        children={code: tuple(kids) for code, kids in children.items()},
        leaves=tuple(c for c, n in nodes.items() if n.is_leaf),
        snapshot=raw.get("snapshot", ""),
    )


def normalize_code(raw: str | None) -> str:
    """Canonicalise a WZ 2025 code, or return ``""`` if it is not one.

    Accepts the dotted form and the digits-only form models like to emit
    (``"70200"`` → ``"70.20.0"``, ``"7020"`` → ``"70.20"``). Validation is a
    catalog lookup, not a regex: a well-formed code that does not exist in
    WZ 2025 — a WZ 2008 leftover, a hallucination — normalises to ``""`` so the
    caller can treat it as "no code" instead of storing a plausible fake.

    Args:
        raw: Model output, DB value, or user input.

    Returns:
        The canonical WZ 2025 code, or ``""`` when unrecognised.
    """
    if not raw:
        return ""
    text = raw.strip().upper().replace(" ", "")
    if text in _catalog().nodes:
        return text

    digits = text.replace(".", "")
    if digits.isdigit():
        spaced = {
            2: digits,
            3: f"{digits[:2]}.{digits[2:]}",
            4: f"{digits[:2]}.{digits[2:]}",
            5: f"{digits[:2]}.{digits[2:4]}.{digits[4:]}",
        }.get(len(digits), "")
        if spaced in _catalog().nodes:
            return spaced
    return ""


def get_node(code: str) -> WZNode | None:
    """Look up one node.

    Args:
        code: WZ 2025 code, in any form :func:`normalize_code` accepts.

    Returns:
        The node, or None if the code is not part of WZ 2025.
    """
    return _catalog().nodes.get(normalize_code(code))


def all_nodes() -> Iterator[WZNode]:
    """Iterate every position of the tree in catalog order.

    Yields:
        Each of the 2030 nodes, Abschnitt before its Abteilungen.
    """
    return iter(_catalog().nodes.values())


def sections() -> tuple[str, ...]:
    """The 22 Abschnitte, the roots of the tree.

    Returns:
        Level-1 codes (``"A"`` … ``"V"``) in catalog order.
    """
    return tuple(code for code, node in _catalog().nodes.items() if node.level == 1)


def children(code: str) -> tuple[str, ...]:
    """Direct children of a node.

    Args:
        code: WZ 2025 code.

    Returns:
        Child codes in catalog order; empty for an Unterklasse or an unknown
        code.
    """
    return _catalog().children.get(normalize_code(code), ())


def path(code: str) -> tuple[str, ...]:
    """Ancestor chain from Abschnitt down to the node itself.

    Args:
        code: WZ 2025 code.

    Returns:
        Codes root-first, e.g. ``("M", "70", "70.2", "70.20", "70.20.0")``.
        Empty when the code is not part of WZ 2025.

    Raises:
        ValueError: The catalog contains a parent cycle (corrupt file).
    """
    node = get_node(code)
    if node is None:
        return ()
    chain: list[str] = []
    seen: set[str] = set()
    while node is not None:
        if node.code in seen:
            raise ValueError(f"parent cycle at {node.code}")
        seen.add(node.code)
        chain.append(node.code)
        node = _catalog().nodes.get(node.parent) if node.parent else None
    return tuple(reversed(chain))


def title_path(code: str, separator: str = " › ") -> str:
    """Human-readable breadcrumb of a code.

    Args:
        code: WZ 2025 code.
        separator: Joins the level titles.

    Returns:
        ``"Freiberufliche … › Unternehmensberatung"``, or ``""`` for an unknown
        code.
    """
    nodes = (_catalog().nodes[c] for c in path(code))
    return separator.join(node.title for node in nodes)


def is_passthrough(code: str) -> bool:
    """Whether a node is a *durchlaufende Position*.

    A node is pass-through when it has exactly one child and that child repeats
    its title — the level carries no information of its own.

    Args:
        code: WZ 2025 code.

    Returns:
        True when the node collapses into its single child.
    """
    node = get_node(code)
    if node is None:
        return False
    kids = children(node.code)
    if len(kids) != 1:
        return False
    return _catalog().nodes[kids[0]].title == node.title


def effective_leaf(code: str) -> str:
    """Resolve a code to the leaf a durchlaufende chain collapses into.

    ``70.2`` → ``70.20`` → ``70.20.0`` are all "Unternehmensberatung", so
    :func:`effective_leaf` of any of them is ``"70.20.0"``. Descent stops as
    soon as a level genuinely branches: ``66.22`` has two distinct children, so
    it resolves to itself, not to one of them.

    Args:
        code: WZ 2025 code at any level.

    Returns:
        The collapsed code — an Unterklasse when the chain is unambiguous, the
        input's canonical form otherwise, ``""`` for an unknown code.
    """
    current = normalize_code(code)
    if not current:
        return ""
    while is_passthrough(current):
        current = children(current)[0]
    return current


def leaves() -> tuple[str, ...]:
    """All 983 Unterklassen — the closed enum a result may use.

    Returns:
        Leaf codes in catalog order.
    """
    return _catalog().leaves


def is_leaf(code: str) -> bool:
    """Whether a code is an Unterklasse.

    Args:
        code: WZ 2025 code.

    Returns:
        True for a level-5 position.
    """
    node = get_node(code)
    return node is not None and node.is_leaf


def snapshot() -> str:
    """Destatis snapshot date the loaded catalog was built from.

    Returns:
        ``"2026-08-07"``-style date, or ``""`` if the catalog predates the field.
    """
    return _catalog().snapshot


@lru_cache(maxsize=1)
def _keywords() -> dict[str, tuple[str, ...]]:
    """Load the official Stichwörter index once per process.

    Returns:
        ``code → search words``. Empty when ``keywords.json`` is absent — it is
        an optional companion file only the embedding-index build needs.
    """
    try:
        with open(get_resource_path(KEYWORDS_PATH), encoding="utf-8") as handle:
            raw = json.load(handle)
    except FileNotFoundError:
        return {}
    return {code: tuple(words) for code, words in raw["keywords"].items()}


def keywords(code: str) -> tuple[str, ...]:
    """Official Destatis Stichwörter pointing at a code.

    The 36k search words are the richest description of what a code covers in
    practice ("Aalräuchereien" → 10.20.0) and feed the curated embedding text.

    Args:
        code: WZ 2025 code.

    Returns:
        Search words, alphabetically; empty for non-leaf or unknown codes.
    """
    return _keywords().get(normalize_code(code), ())

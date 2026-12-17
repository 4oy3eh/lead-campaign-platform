"""Which WZ 2025 industries a profile targets — pure logic, no Qt, no I/O.

A profile stores its target industries in ``profile.json``::

    "wz": {"codes": ["N", "62", "47.8"], "match": "primary"}

A code may sit at any level of the tree and covers its whole subtree: ``"N"``
targets every company whose code lies under Abschnitt N. ``match`` says which
of a company's codes count: ``"primary"`` (its main activity only, the
default) or ``"any"`` (the main activity or one of up to three secondary
ones).

A section that cannot be trusted never turns into "no restriction": a
corrupt ``profile.json``, a malformed ``wz`` section or a code list whose
codes are all unknown yields an *invalid* assignment (:attr:`WZAssignment.error`
set), which the campaign filter treats as "nothing qualifies" until the user
fixes it in the WZ tab. Only a missing section or an explicitly empty code
list means "all industries".

The tree UI collapses *durchlaufende* chains (``70.2 › 70.20 › 70.20.0`` all
read "Unternehmensberatung") into one row: :func:`chain` lists the codes of a
row, :func:`display_children` the rows under one.
"""
from __future__ import annotations

import logging
from collections.abc import Iterable, Mapping
from dataclasses import dataclass

from shared import wz_taxonomy

logger = logging.getLogger(__name__)

#: Only the company's primary (main-activity) code counts.
MATCH_PRIMARY = "primary"
#: The primary code or any secondary code counts.
MATCH_ANY = "any"
MATCH_MODES = (MATCH_PRIMARY, MATCH_ANY)
#: A new profile starts precise: main activity only.
DEFAULT_MATCH = MATCH_PRIMARY

#: Key of the section in ``profile.json``.
SECTION_KEY = "wz"

#: profile.json could not be parsed (and no backup could be recovered).
ERROR_CORRUPT_FILE = "corrupt_file"
#: The ``wz`` section, or its code list, has the wrong shape.
ERROR_MALFORMED = "malformed_section"
#: The code list is not empty, but none of its codes exists in WZ 2025.
ERROR_UNKNOWN_CODES = "unknown_codes"
#: Reading the profile failed for another reason (I/O, unknown profile).
ERROR_UNREADABLE = "unreadable"
ERRORS = (ERROR_CORRUPT_FILE, ERROR_MALFORMED, ERROR_UNKNOWN_CODES, ERROR_UNREADABLE)


@dataclass(frozen=True)
class WZAssignment:
    """A profile's target industries.

    Attributes:
        codes: Assigned WZ 2025 codes of any level, normalised (see
            :func:`normalize_codes`). Empty and valid = no WZ restriction.
        match: :data:`MATCH_PRIMARY` or :data:`MATCH_ANY`.
        error: Empty for a usable assignment; one of :data:`ERRORS` when the
            stored section could not be trusted. An invalid assignment has no
            codes and excludes every company.
    """

    codes: tuple[str, ...] = ()
    match: str = DEFAULT_MATCH
    error: str = ""

    @property
    def is_valid(self) -> bool:
        """True unless the stored assignment was broken."""
        return not self.error

    @property
    def is_active(self) -> bool:
        """True when the assignment restricts campaigns (codes, or broken)."""
        return bool(self.codes) or not self.is_valid

    def to_section(self) -> dict:
        """The ``profile.json`` section for this assignment.

        Returns:
            ``{"codes": [...], "match": "..."}``.
        """
        return {"codes": list(self.codes), "match": self.match}


def _order() -> dict[str, int]:
    """Catalog position of every code (parents come before children)."""
    return {node.code: pos for pos, node in enumerate(wz_taxonomy.all_nodes())}


def covers(codes: Iterable[str], code: str) -> bool:
    """Whether *code* lies inside the subtree of any of *codes*.

    Args:
        codes: Assigned codes.
        code: The code to test.

    Returns:
        True when *code* itself or one of its ancestors is assigned.
    """
    assigned = set(codes)
    return any(step in assigned for step in wz_taxonomy.path(code))


def normalize_codes(codes: Iterable[str]) -> tuple[str, ...]:
    """Canonicalise assigned codes.

    Unknown codes (e.g. a WZ 2008 leftover) are dropped and logged; so is a
    code already covered by an assigned ancestor, which adds nothing.

    Args:
        codes: Raw codes, in any form :func:`wz_taxonomy.normalize_code`
            accepts.

    Returns:
        Unique codes in catalog order.
    """
    canonical: set[str] = set()
    for raw in codes:
        code = wz_taxonomy.normalize_code(str(raw))
        if code:
            canonical.add(code)
        else:
            logger.warning(f"Ignoring unknown WZ code in a profile assignment: {raw!r}")
    kept = [code for code in canonical
            if not any(step in canonical for step in wz_taxonomy.path(code)[:-1])]
    order = _order()
    return tuple(sorted(kept, key=order.__getitem__))


def invalid(error: str, match: str = DEFAULT_MATCH) -> WZAssignment:
    """An assignment that could not be read: it excludes every company.

    Args:
        error: One of :data:`ERRORS`.
        match: The match mode, when it was still readable.

    Returns:
        A code-less assignment with *error* set.
    """
    return WZAssignment(codes=(), match=match if match in MATCH_MODES else DEFAULT_MATCH,
                        error=error)


def parse_section(raw: object) -> WZAssignment:
    """Read the ``wz`` section of a ``profile.json``, failing closed.

    Args:
        raw: Whatever the file holds under ``"wz"`` (may be missing/None).

    Returns:
        The assignment. An empty, valid one only when the section is absent,
        has no ``codes`` key or an empty code list; an invalid one (see
        :func:`invalid`) when the section or its code list has the wrong
        shape, or every listed code is unknown.
    """
    if raw is None:
        return WZAssignment()
    if not isinstance(raw, dict):
        logger.warning(f"Malformed WZ section in profile.json, nothing qualifies: {raw!r}")
        return invalid(ERROR_MALFORMED)
    match = raw.get("match")
    if match not in MATCH_MODES:
        match = DEFAULT_MATCH
    codes = raw.get("codes")
    if codes is None:
        return WZAssignment(match=match)
    if not isinstance(codes, list):
        logger.warning(f"Malformed WZ code list in profile.json, nothing qualifies: {codes!r}")
        return invalid(ERROR_MALFORMED, match)
    normalised = normalize_codes(codes)
    if codes and not normalised:
        logger.warning(f"No known WZ 2025 code in the profile's list, nothing qualifies: {codes!r}")
        return invalid(ERROR_UNKNOWN_CODES, match)
    return WZAssignment(codes=normalised, match=match)


def chain(code: str) -> tuple[str, ...]:
    """The codes one tree row stands for: *code* and its pass-through tail.

    Args:
        code: Head code of the row.

    Returns:
        ``("70.2", "70.20", "70.20.0")`` for a durchlaufende chain, ``(code,)``
        otherwise; empty for an unknown code.
    """
    current = wz_taxonomy.normalize_code(code)
    if not current:
        return ()
    codes = [current]
    while wz_taxonomy.is_passthrough(current):
        current = wz_taxonomy.children(current)[0]
        codes.append(current)
    return tuple(codes)


def display_children(code: str | None) -> tuple[str, ...]:
    """Rows directly under a row, as chain heads.

    Args:
        code: Head code of the parent row; None for the root (the Abschnitte).

    Returns:
        Head codes of the child rows in catalog order.
    """
    if code is None:
        return wz_taxonomy.sections()
    rows = chain(code)
    return wz_taxonomy.children(rows[-1]) if rows else ()


def toggle_code(codes: Iterable[str], code: str, on: bool) -> tuple[str, ...]:
    """Assign or unassign one tree row.

    Turning a row on adds its head code (which absorbs assigned descendants).
    Turning it off removes every code of its chain and every assigned
    descendant; when an ancestor covers it, the ancestor is split into its
    other children so that only this row's subtree leaves the assignment.

    Args:
        codes: Current assignment.
        code: Head code of the row.
        on: True to assign, False to unassign.

    Returns:
        The new normalised assignment.
    """
    current = set(normalize_codes(codes))
    rows = chain(code)
    if not rows:
        return normalize_codes(current)
    if on:
        return normalize_codes(current | {rows[0]})
    current = {c for c in current if not any(step in rows for step in wz_taxonomy.path(c))}
    route = wz_taxonomy.path(rows[0])
    for depth, ancestor in enumerate(route[:-1]):
        if ancestor in current:
            current.discard(ancestor)
            for below, step in zip(route[depth:-1], route[depth + 1:]):
                current |= {kid for kid in wz_taxonomy.children(below) if kid != step}
            break
    return normalize_codes(current)


def coverage_by_node(assignments: Mapping[str, WZAssignment]) -> dict[str, frozenset[str]]:
    """Which profiles cover each node, directly or through an ancestor.

    Args:
        assignments: ``profile_id → WZAssignment``.

    Returns:
        ``code → profile ids`` for every node at least one profile covers.
    """
    direct: dict[str, set[str]] = {}
    for profile_id, assignment in assignments.items():
        for code in assignment.codes:
            direct.setdefault(code, set()).add(profile_id)
    covered: dict[str, frozenset[str]] = {}
    for node in wz_taxonomy.all_nodes():  # parents come first
        inherited = covered.get(node.parent, frozenset()) if node.parent else frozenset()
        mine = inherited | direct.get(node.code, set())
        if mine:
            covered[node.code] = frozenset(mine)
    return covered


def partial_nodes(assignments: Mapping[str, WZAssignment]) -> dict[str, frozenset[str]]:
    """Which profiles assign something strictly below each node.

    Args:
        assignments: ``profile_id → WZAssignment``.

    Returns:
        ``code → profile ids`` that assign a strict descendant of the node
        (the tree shows a partial check there).
    """
    partial: dict[str, set[str]] = {}
    for profile_id, assignment in assignments.items():
        for code in assignment.codes:
            for ancestor in wz_taxonomy.path(code)[:-1]:
                partial.setdefault(ancestor, set()).add(profile_id)
    return {code: frozenset(ids) for code, ids in partial.items()}


__all__ = [
    "DEFAULT_MATCH",
    "ERRORS",
    "ERROR_CORRUPT_FILE",
    "ERROR_MALFORMED",
    "ERROR_UNKNOWN_CODES",
    "ERROR_UNREADABLE",
    "MATCH_ANY",
    "MATCH_MODES",
    "MATCH_PRIMARY",
    "SECTION_KEY",
    "WZAssignment",
    "chain",
    "coverage_by_node",
    "covers",
    "display_children",
    "invalid",
    "normalize_codes",
    "parse_section",
    "partial_nodes",
    "toggle_code",
]

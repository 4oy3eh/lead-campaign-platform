#!/usr/bin/env python3
"""Named company scopes for WZ 2025 classification runs.

A scope answers one question: which companies does a run classify? Each scope
is a fixed SQL predicate over ``companies c`` without bind parameters, picked
by name from :data:`SCOPES`. The database layer refuses every other name, so a
predicate is never assembled from user input. ``all_sites`` covers the whole
base (~2.4M websites); it is never a default and every paid round of it still
answers to ``--budget-usd``.

A scope is the OR of named *parts*, and ``WzStore.count_wz_scope``
counts every part on its own. A part that stops matching does not fail, it
quietly shrinks the run, and that has already happened once (see
:data:`VERBAENDE_SOURCES`).

The predicates contain ``%`` (``LIKE 'osm%'``). A statement executed with
bind parameters must double it; ``WzStore._wz_scope_sql`` does that in
one place.
"""
from __future__ import annotations

from collections.abc import Mapping
from types import MappingProxyType

#: Every ``companies.source`` label the Verbände (association member) rows
#: carry. The research database labelled them ``verbaende.com``; the customer
#: database labels the same 10,802 rows ``verbaende Leads`` (10,636) and
#: ``verbaende Partners`` (166). The research predicate named only the first
#: label and silently matched zero Verbände on the customer database, so all
#: labels live in this one constant.
VERBAENDE_SOURCES: tuple[str, ...] = (
    "verbaende.com",
    "verbaende Leads",
    "verbaende Partners",
)


def _quote(value: str) -> str:
    """Render a constant as a SQL string literal.

    Args:
        value: The text to quote.

    Returns:
        The value in single quotes, with embedded single quotes doubled.
    """
    return "'" + value.replace("'", "''") + "'"


#: Association members: a real organisation stands behind every website.
VERBAENDE_SQL: str = (
    "c.source IN (" + ", ".join(_quote(s) for s in VERBAENDE_SOURCES) + ")"
)

#: OSM rows that carry a contact name, i.e. leads a campaign can personalise.
#: The rest of OSM is a map entry that may not be a business at all.
#: ``unavailable`` is what the CEO enricher writes when it found nobody.
OSM_CONTACT_SQL: str = (
    "(c.source LIKE 'osm%'"
    " AND c.ceo_name IS NOT NULL"
    " AND c.ceo_name <> ''"
    " AND lower(c.ceo_name) <> 'unavailable')"
)

#: Not flagged by ``JunkWebsiteValidator``. ``junk_website`` is the active
#: junk flag; NULL means never checked and counts as not junk.
NOT_JUNK_SQL: str = "COALESCE(c.junk_website, FALSE) = FALSE"

#: Every OSM category (``osm``, ``osm_medical``, ``osm_tourism``, ...).
OSM_SQL: str = "c.source LIKE 'osm%'"

#: Overture Maps places: 80% of the customer's websites.
OVERTURE_SQL: str = "c.source = 'overture'"

#: Every other source, including none (NULL).
OTHER_SOURCE_SQL: str = (
    "(c.source IS NULL OR NOT (" + VERBAENDE_SQL + " OR " + OSM_SQL
    + " OR " + OVERTURE_SQL + "))"
)


def _not_junk(predicate: str) -> str:
    """Restrict a part predicate to websites not flagged as junk.

    Args:
        predicate: A predicate over ``companies c``.

    Returns:
        The predicate ANDed with :data:`NOT_JUNK_SQL`.
    """
    return f"({predicate} AND {NOT_JUNK_SQL})"


#: Scope name -> ordered ``(part name, predicate)`` pairs. A company is in the
#: scope when any of its parts matches. Parts may overlap.
SCOPE_PARTS: Mapping[str, tuple[tuple[str, str], ...]] = MappingProxyType({
    "eligible": (
        ("verbaende", VERBAENDE_SQL),
        ("osm_contact", OSM_CONTACT_SQL),
    ),
    # The full run: every source, junk excluded. The parts cover all rows
    # without overlap, so a sample can be drawn from one source alone
    # (``--part-weights overture=1``).
    "all_sites": (
        ("verbaende", _not_junk(VERBAENDE_SQL)),
        ("osm", _not_junk(OSM_SQL)),
        ("overture", _not_junk(OVERTURE_SQL)),
        ("other", _not_junk(OTHER_SOURCE_SQL)),
    ),
})

#: Scope name -> predicate over ``companies c``. The whitelist the database
#: layer accepts; read-only so nothing can register a scope at runtime.
SCOPES: Mapping[str, str] = MappingProxyType({
    name: "(" + " OR ".join(sql for _, sql in parts) + ")"
    for name, parts in SCOPE_PARTS.items()
})


def scope_sql(scope: str) -> str:
    """Return the predicate of a named scope.

    Args:
        scope: A key of :data:`SCOPES`.

    Returns:
        The SQL predicate over ``companies c``.

    Raises:
        ValueError: *scope* is not a known scope name.
    """
    try:
        return SCOPES[scope]
    except (KeyError, TypeError):
        raise ValueError(
            f"unknown WZ scope {scope!r}; known scopes: {sorted(SCOPES)}"
        ) from None


def scope_parts(scope: str) -> tuple[tuple[str, str], ...]:
    """Return the named parts a scope is the union of.

    Args:
        scope: A key of :data:`SCOPES`.

    Returns:
        ``(part name, predicate)`` pairs in reporting order.

    Raises:
        ValueError: *scope* is not a known scope name.
    """
    scope_sql(scope)
    return SCOPE_PARTS[scope]

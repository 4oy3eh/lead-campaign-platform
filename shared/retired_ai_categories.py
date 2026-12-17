"""Keep a record of the retired AI-category campaign restrictions.

WZ 2025 codes replaced the AI categories in campaigns (2026-10-12). Two
places used to restrict a profile's industries by AI category:

* the profile × AI-category matrix, config key ``profile_ai_matrix``
  (``{profile_uuid: [category, ...]}``);
* the campaign filter's "AI Category" input, saved per profile as
  ``industry_ai_category_tags`` in ``email_filters[<uuid>]`` (older configs:
  ``email_filter_<uuid>``, and the bare ``email_filter`` that a profile
  without its own saved filters falls back to).

Dropping them would silently widen those profiles to every industry. So
:func:`retire_ai_categories` first writes them to a side file next to
``config.json`` (:data:`SIDE_FILE`), and only then removes them from the
config; :func:`restricted_profiles` names the profiles concerned, for the
one-time warning the main window shows.
"""
from __future__ import annotations

import logging
from datetime import datetime
from pathlib import Path
from typing import Any

from shared.atomic_io import read_json_resilient, write_json_atomic

logger = logging.getLogger(__name__)

#: Name of the side file, in the directory of ``config.json``.
SIDE_FILE = "retired_ai_categories.json"
#: The retired matrix's config key.
MATRIX_KEY = "profile_ai_matrix"
#: Saved filter-state keys of the retired AI inputs.
TAG_KEYS = ("industry_ai_category_tags", "industry_ai_subcategory_tags")
_LEGACY_PREFIX = "email_filter_"
_GLOBAL_STATE = "email_filter"


def _tags(state: object) -> list[str]:
    """The AI tags one saved filter state holds (both keys, in order)."""
    if not isinstance(state, dict):
        return []
    found: list[str] = []
    for key in TAG_KEYS:
        value = state.get(key)
        if isinstance(value, list):
            found.extend(str(tag) for tag in value if str(tag).strip())
    return found


def _filter_states(config: dict) -> dict[str, dict]:
    """Every saved per-profile filter state: ``uuid → state``.

    The namespaced block wins over a legacy ``email_filter_<uuid>`` key, as
    in ``migrate_config``.
    """
    states: dict[str, dict] = {}
    for key, value in config.items():
        if key.startswith(_LEGACY_PREFIX) and isinstance(value, dict):
            states[key[len(_LEGACY_PREFIX):]] = value
    block = config.get("email_filters")
    if isinstance(block, dict):
        states.update({uuid: state for uuid, state in block.items() if isinstance(state, dict)})
    return states


def collect(config: dict) -> dict[str, Any]:
    """The AI-category restrictions a config still holds.

    Args:
        config: The loaded config.

    Returns:
        ``{"profile_ai_matrix": {uuid: [...]}, "filter_tags": {uuid: [...]},
        "global_filter_tags": [...], "profiles_with_own_filters": [...]}``,
        with empty entries left out of the two maps.
    """
    matrix = config.get(MATRIX_KEY)
    matrix = {str(uuid): [str(c) for c in cats] for uuid, cats in matrix.items()
              if isinstance(cats, list) and cats} if isinstance(matrix, dict) else {}
    states = _filter_states(config)
    return {
        MATRIX_KEY: matrix,
        "filter_tags": {uuid: tags for uuid, state in states.items() if (tags := _tags(state))},
        "global_filter_tags": _tags(config.get(_GLOBAL_STATE)),
        "profiles_with_own_filters": sorted(states),
    }


def _has_restriction(found: dict[str, Any]) -> bool:
    """True when any profile was restricted by AI category."""
    return bool(found[MATRIX_KEY] or found["filter_tags"] or found["global_filter_tags"])


def _has_retired_keys(config: dict) -> bool:
    """True when the config still carries a retired key."""
    states = list(_filter_states(config).values()) + [config.get(_GLOBAL_STATE)]
    return MATRIX_KEY in config or any(
        isinstance(state, dict) and any(key in state for key in TAG_KEYS) for state in states)


def _strip(config: dict) -> None:
    """Remove the retired keys from the config, in place."""
    config.pop(MATRIX_KEY, None)
    states = list(_filter_states(config).values()) + [config.get(_GLOBAL_STATE)]
    for state in states:
        if isinstance(state, dict):
            for key in TAG_KEYS:
                state.pop(key, None)


def _merge(old: dict, new: dict) -> dict:
    """Union of two records (a second capture never loses the first)."""
    merged = dict(old)
    for key in (MATRIX_KEY, "filter_tags"):
        target = dict(old.get(key) or {})
        for uuid, values in new[key].items():
            target[uuid] = sorted(set(target.get(uuid, [])) | set(values))
        merged[key] = target
    merged["global_filter_tags"] = sorted(
        set(old.get("global_filter_tags") or []) | set(new["global_filter_tags"]))
    merged["profiles_with_own_filters"] = sorted(
        set(old.get("profiles_with_own_filters") or []) | set(new["profiles_with_own_filters"]))
    merged.setdefault("saved_at", datetime.now().isoformat(timespec="seconds"))
    return merged


def retire_ai_categories(config: dict, side_file: Path) -> bool:
    """Save the retired AI restrictions to *side_file*, then drop them.

    Nothing is dropped when the side file cannot be written: the keys stay
    in the config (unused) and the next start tries again.

    Args:
        config: The loaded config, changed in place.
        side_file: Where to keep the record (next to ``config.json``).

    Returns:
        True when the config changed and must be saved.
    """
    if not _has_retired_keys(config):
        return False
    found = collect(config)
    if _has_restriction(found):
        try:
            old, _status = read_json_resilient(side_file)
            write_json_atomic(side_file, _merge(old if isinstance(old, dict) else {}, found))
        except OSError as exc:
            logger.error(f"Could not save the retired AI categories to {side_file}: {exc}; "
                         "keeping them in config.json for now")
            return False
        logger.warning(f"AI-category restrictions retired (WZ codes replace them); "
                       f"saved to {side_file}")
    _strip(config)
    return True


def restricted_profiles(side_file: Path, profiles: list[tuple[str, str]]) -> list[str]:
    """Names of the profiles that had an AI-category restriction.

    Args:
        side_file: The record :func:`retire_ai_categories` wrote.
        profiles: ``(name, uuid)`` of every current profile.

    Returns:
        Names in the given order; empty when there is no record. A profile
        without its own saved filters counts when the global fallback state
        had AI tags.
    """
    if not side_file.is_file():
        return []
    record, status = read_json_resilient(side_file)
    if status not in ("ok", "recovered") or not isinstance(record, dict):
        return []
    restricted = set(record.get(MATRIX_KEY) or {}) | set(record.get("filter_tags") or {})
    own = set(record.get("profiles_with_own_filters") or [])
    has_global = bool(record.get("global_filter_tags"))
    return [name for name, uuid in profiles
            if uuid in restricted or (has_global and uuid not in own)]


__all__ = [
    "MATRIX_KEY",
    "SIDE_FILE",
    "TAG_KEYS",
    "collect",
    "restricted_profiles",
    "retire_ai_categories",
]

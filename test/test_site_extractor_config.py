#!/usr/bin/env python3
"""Unit tests for building an ExtractConfig from configuration.

The values here come from a hand-edited config.json, so the tests are mostly
about what happens when a human types something the code did not expect. The
expensive setting is `use_playwright`, and the direction it fails in matters.
"""
from __future__ import annotations

import json
import os
import sys
from pathlib import Path

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from enrichment.site_extractor.models import (  # noqa: E402
    ExtractConfig,
    config_from_mapping,
)


def test_the_shipped_template_reproduces_the_defaults() -> None:
    """config_template.json and ExtractConfig must not drift apart."""
    template = Path(__file__).parent.parent / "config_template.json"
    values = json.loads(template.read_text(encoding="utf-8-sig"))["extractor"]

    assert config_from_mapping(values) == ExtractConfig()


def test_values_are_applied() -> None:
    config = config_from_mapping({"cache_ttl_days": 7, "max_target_pages": 2})

    assert config.cache_ttl_days == 7
    assert config.max_target_pages == 2
    assert config.fetch_timeout == ExtractConfig().fetch_timeout


def test_numbers_written_as_strings_are_accepted() -> None:
    assert config_from_mapping({"fetch_timeout": "35"}).fetch_timeout == 35


@pytest.mark.parametrize("raw,expected", [
    (True, True),
    (False, False),
    ("true", True),
    ("TRUE", True),
    ("yes", True),
    ("on", True),
    ("false", False),
    ("no", False),
    ("off", False),
])
def test_the_browser_flag_reads_every_sane_spelling(raw: object, expected: bool) -> None:
    """`bool("false")` is True in Python, which would switch the browser on.

    That is the single most expensive setting in the module, so the string
    forms a human actually writes are handled explicitly.
    """
    assert config_from_mapping({"use_playwright": raw}).use_playwright is expected


@pytest.mark.parametrize("raw", ["vielleicht", "", None, 1, 0, [], {}])
def test_an_unreadable_browser_flag_stays_off(raw: object) -> None:
    """When the value cannot be trusted, fail towards the cheap behaviour."""
    assert config_from_mapping({"use_playwright": raw}).use_playwright is False


def test_a_boolean_in_a_numeric_field_is_refused() -> None:
    """bool subclasses int, so True would otherwise become a 1-second timeout."""
    assert config_from_mapping({"fetch_timeout": True}).fetch_timeout == 20


@pytest.mark.parametrize("raw", ["sehr lange", None, [], {}])
def test_an_unusable_number_falls_back_to_the_default(raw: object) -> None:
    assert config_from_mapping({"fetch_timeout": raw}).fetch_timeout == 20


def test_unknown_keys_are_ignored() -> None:
    """A config from a newer or older build must still start the extractor."""
    assert config_from_mapping({"retired_setting": 1, "typo": "x"}) == ExtractConfig()


@pytest.mark.parametrize("values", [None, "", [], 42])
def test_anything_that_is_not_a_mapping_yields_defaults(values: object) -> None:
    assert config_from_mapping(values) == ExtractConfig()

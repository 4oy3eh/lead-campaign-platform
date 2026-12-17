#!/usr/bin/env python3
"""Unit tests for the canonical industry taxonomy (v2).

Run:
    python -m pytest test/test_industry_taxonomy.py -v
"""

import json
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import pytest  # noqa: E402

from shared.industry_taxonomy import (  # noqa: E402
    ALIASES,
    CANONICAL_CATEGORIES,
    CATEGORY_SPECS,
    LEGACY_PASSTHROUGH,
    UNKNOWN_LABEL,
    build_classification_guide,
    homepage_response_schema,
    industry_response_schema,
    inject_categories,
    is_canonical,
    normalize_category,
)


# ─── taxonomy consistency (guards the data-driven single source of truth) ────


def test_no_duplicate_categories():
    keys = [c.casefold() for c in CANONICAL_CATEGORIES]
    assert len(keys) == len(set(keys))


def test_aliases_do_not_shadow_canonical_or_legacy():
    reserved = {c.casefold() for c in CANONICAL_CATEGORIES}
    reserved |= {c.casefold() for c in LEGACY_PASSTHROUGH}
    assert not set(ALIASES) & reserved


def test_legacy_not_canonical():
    for legacy in LEGACY_PASSTHROUGH:
        assert legacy not in CANONICAL_CATEGORIES


def test_specs_have_examples():
    for spec in CATEGORY_SPECS:
        assert spec.name.strip()
        assert spec.examples.strip()


# ─── normalize_category ───────────────────────────────────────────────────────


def test_canonical_passthrough():
    for cat in CANONICAL_CATEGORIES:
        assert normalize_category(cat) == cat


def test_canonical_case_and_space_tolerant():
    assert normalize_category("  einzelhandel ") == "Einzelhandel"
    assert normalize_category("MASCHINENBAU & INDUSTRIE") == "Maschinenbau & Industrie"


def test_legacy_passthrough_preserved():
    # v1 categories that were split in v2: DB rows keep their value until the
    # batch re-classification — normalize must NOT blank or remap them.
    assert normalize_category("Gesundheitswesen") == "Gesundheitswesen"
    assert normalize_category("finanzdienstleistungen") == "Finanzdienstleistungen"
    assert not is_canonical("Gesundheitswesen")
    assert "Gesundheitswesen" not in homepage_response_schema()["properties"][
        "industry_category"
    ]["enum"]


def test_known_aliases_map_to_canon():
    assert normalize_category("Handel") == "Einzelhandel"
    assert normalize_category("Industrie") == "Maschinenbau & Industrie"
    assert normalize_category("Politik") == "Öffentlicher Sektor"
    assert normalize_category("Umweltorganisation") == "Soziale Einrichtungen"
    assert normalize_category("Verkehr & Mobilität") == "Logistik & Transport"
    assert normalize_category("Verein") == "Vereine & Verbände"


def test_keyword_fallback_families():
    assert normalize_category("Politik & Verwaltung") == "Öffentlicher Sektor"
    assert normalize_category("Berufsverband") == "Vereine & Verbände"
    assert normalize_category("Umwelt- und Naturschutz") == "Soziale Einrichtungen"
    assert normalize_category("Tourismus & Freizeit") == "Hotellerie & Tourismus"
    assert normalize_category("Verkehrssicherheit") == "Logistik & Transport"
    assert normalize_category("Forschung & Entwicklung") == "Wissenschaft & Forschung"
    assert normalize_category("Ingenieurbüro für Statik") == "Architektur & Ingenieurwesen"
    assert normalize_category("Kulturförderung") == "Kultur & Kunst"
    assert normalize_category("Kunsthandel") == "Kultur & Kunst"
    # v2 splits reachable via keywords
    assert normalize_category("Chemische Industrie") == "Chemie & Kunststoff"
    assert normalize_category("Pharma & Biotechnologie") == "Pharma & Medizintechnik"
    assert normalize_category("Zahnarztpraxis Dr. X") == "Zahnärzte"
    assert normalize_category("Softwareentwicklung") == "Software & KI"


def test_keyword_order_first_hit_wins():
    # "kunststoff" must win over "kunst", "sportverein" over "verein"
    assert normalize_category("Kunststofftechnik") == "Chemie & Kunststoff"
    assert normalize_category("Sportvereinigung") == "Sport & Fitness"


def test_ambiguous_families_stay_blank():
    # Deliberately NOT keyword-mapped — honest re-classification is better
    # than a sticky wrong canonical label.
    assert normalize_category("Glücksspiel") == ""
    assert normalize_category("Sicherheitsdienst") == ""


def test_unknown_and_sentinel_blank():
    assert normalize_category(None) == ""
    assert normalize_category("") == ""
    assert normalize_category(UNKNOWN_LABEL) == ""
    assert normalize_category("unbekannt") == ""
    assert normalize_category("Kreative Sphärenharmonisierung") == ""


def test_is_canonical():
    assert is_canonical("Gastronomie")
    assert is_canonical("öffentlicher sektor")
    assert is_canonical("Zahnärzte")
    assert not is_canonical("Handel")  # alias, not canon
    assert not is_canonical("")
    assert not is_canonical(None)


# ─── prompt guide generation ──────────────────────────────────────────────────


def test_guide_contains_every_canonical_category():
    guide = build_classification_guide()
    for cat in CANONICAL_CATEGORIES:
        assert f"{cat} → " in guide


def test_inject_categories_replaces_placeholder():
    out = inject_categories("HEAD\n{industry_categories}\nTAIL")
    assert "{industry_categories}" not in out
    assert "Gastronomie → " in out
    # Templates without the placeholder pass through untouched.
    assert inject_categories("no placeholder") == "no placeholder"


def test_shipped_prompts_carry_placeholder():
    base = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    for rel in ("prompts/homepage_analyzer.txt", "prompts/industry_classification.txt"):
        with open(os.path.join(base, rel), encoding="utf-8") as fh:
            text = fh.read()
        assert "{industry_categories}" in text, rel
        # No stale hardcoded guide lines besides the placeholder.
        assert "Gastronomie → " not in text, rel


# ─── response schemas ─────────────────────────────────────────────────────────


def test_schema_contains_full_enum():
    schema = homepage_response_schema()
    enum = schema["properties"]["industry_category"]["enum"]
    assert set(enum) == set(CANONICAL_CATEGORIES) | {UNKNOWN_LABEL}
    assert "" not in enum  # empty string is not a valid enum member


def test_industry_schema_matches_homepage_enum():
    assert (
        industry_response_schema()["properties"]["category"]["enum"]
        == homepage_response_schema()["properties"]["industry_category"]["enum"]
    )


def test_schema_validates_against_sdk():
    types = pytest.importorskip("google.genai.types")
    parsed = types.Schema.model_validate(homepage_response_schema())
    assert parsed.properties["industry_category"].enum


def test_batch_jsonl_line_carries_schema():
    pytest.importorskip("PyQt6")
    from workers.batch_enrichment_worker import build_jsonl_line

    line = build_jsonl_line("hp-1", "prompt", homepage_response_schema())
    entry = json.loads(line)
    gen = entry["request"]["generation_config"]
    assert "Gastronomie" in gen["response_schema"]["properties"]["industry_category"]["enum"]

    plain = json.loads(build_jsonl_line("ic-1", "prompt"))
    assert "response_schema" not in plain["request"]["generation_config"]

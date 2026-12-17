#!/usr/bin/env python3
"""Tests for the contacts domain: prompt, schema, parsing, applying."""

import json
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import pytest  # noqa: E402

from enrichment.wz_classifier import judge  # noqa: E402
from enrichment.wz_classifier.batch import JudgeSettings, RunIdentity  # noqa: E402
from enrichment.wz_classifier.contacts import (  # noqa: E402
    apply_run_contacts,
    build_contacts_prompt,
    contacts_schema,
    impressum_sha256,
    nothing_found,
    parse_contacts,
)
from enrichment.wz_classifier.index import Candidate  # noqa: E402
from shared.wz_taxonomy import leaves  # noqa: E402

CANDIDATES = [Candidate(code, "", 0.5) for code in leaves()[:3]]


def test_the_contacts_schema_is_the_impressum_object_alone():
    schema = contacts_schema()
    assert schema["required"] == ["impressum"]
    impressum = schema["properties"]["impressum"]
    assert impressum["properties"]["ceo_gender"]["enum"] == ["Herr", "Frau"]
    assert impressum["properties"]["email"]["nullable"] is True


def test_the_judge_no_longer_knows_the_impressum():
    """Asked in the judge's call, the Impressum moved ~8 % of WZ codes."""
    assert "impressum" not in judge.response_schema(CANDIDATES)["properties"]
    assert not hasattr(judge, "parse_contacts")
    assert not hasattr(judge, "build_contacts_block")
    assert "contacts" not in JudgeSettings.__dataclass_fields__


def test_run_keys_match_the_keys_before_contacts_existed():
    """Contacts are a stage, not part of a run: every stored key still resumes.

    Pinned to the classifier version the stored runs carry (wz-batch-2), so
    a later version bump does not hide a key change made by contacts.
    """
    identity = RunIdentity(
        settings=JudgeSettings(model="gemini-2.5-flash", thinking_budget=0),
        prompt_sha256="p" * 64, catalog_sha256="c" * 64,
        embedding_space_key="space", index_sha256="i" * 64,
        classifier_version="wz-batch-2")
    assert identity.config_key() == (
        "c11466dce4efffdf10e4f131481c570af921826937c7511b2a36dd1d18bdbe06")
    assert not any(key.startswith("contacts") for key in identity.components())


def test_the_prompt_shows_the_cleaned_impressum_and_none_without_one():
    template = "# IMPRESSUM-AUSZUG\n\n{impressum}"
    prompt = build_contacts_prompt(template, "Inhaber:\t\t Max   Muster\n\n\n")
    assert prompt == "# IMPRESSUM-AUSZUG\n\nInhaber: Max Muster"
    assert build_contacts_prompt(template, "") is None
    assert build_contacts_prompt(template, " \n\t ") is None
    assert impressum_sha256("Inhaber:  Max Muster") == impressum_sha256(
        "Inhaber: Max Muster")


def test_the_shipped_prompt_puts_the_geschaeftsfuehrer_first():
    with open(os.path.join(os.path.dirname(os.path.dirname(
            os.path.abspath(__file__))), "prompts", "wz_contacts.txt"),
            encoding="utf-8") as handle:
        template = handle.read()
    assert "{impressum}" in template
    assert "nimm IMMER den Geschäftsführer" in template


def test_parse_contacts_cleans_what_the_model_sent():
    raw = json.dumps({"impressum": {
        "ceo_name": "  Anna Schmidt ", "ceo_gender": "frau", "found": "yes",
        "confidence": 1.7, "email": "", "address": 12, "extra": "x"}})
    contacts = parse_contacts(raw)
    assert contacts["ceo_name"] == "Anna Schmidt"
    assert contacts["ceo_gender"] is None  # not one of Herr / Frau
    assert contacts["found"] is False and contacts["confidence"] == 1.0
    assert contacts["email"] is None and contacts["address"] is None
    assert "extra" not in contacts
    assert parse_contacts(json.dumps({"primary_code": "KEINER"})) is None
    assert parse_contacts(None) is None
    assert nothing_found()["ceo_name"] == "unavailable"


@pytest.fixture(autouse=True)
def _fakes_are_their_own_store(monkeypatch):
    """The fake databases here implement the ``WzStore`` methods themselves."""
    from enrichment.wz_classifier import contacts

    for module in (contacts,):
        monkeypatch.setattr(module, "WzStore", lambda db: db)


class _FakeDb:
    def __init__(self, rows):
        self.rows = rows
        self.updates = []

    @property
    def enrichment(self):
        """This fake also plays the ``db.enrichment`` repository."""
        return self

    def get_wz_run_contacts(self, run_id, after=None, limit=None,
                            pending_only=False):
        rows = [row for row in self.rows if after is None or row[0] > after]
        return rows[:limit]

    def update_companies_unified_enrichment(self, items):
        self.updates.extend(items)
        return 2 * len(items)

    def mark_wz_contacts_applied(self, run_id, websites):
        return len(websites)


@pytest.mark.parametrize("extra", [{}, {"status": "ok", "model": "m"}])
def test_apply_keeps_the_enrichments_confidence_rule(extra):
    rows = [
        ("a.de", {**extra, "found": True, "confidence": 0.95,
                  "ceo_name": "Anna Schmidt", "ceo_gender": "Frau",
                  "email": "INFO@A.DE", "address": None, "plz": None, "city": None,
                  "country": None}),
        ("b.de", {**extra, "found": True, "confidence": 0.5, "ceo_name": "Unsicher",
                  "ceo_gender": "Herr", "email": None, "address": "Weg 2",
                  "plz": "12345", "city": "Berlin", "country": "DE"}),
        ("c.de", {**extra, **nothing_found()}),
    ]
    db = _FakeDb(rows)
    summary = apply_run_contacts(db, 7)
    assert (summary.websites, summary.with_ceo, summary.with_email,
            summary.with_address) == (3, 1, 1, 1)
    updates = dict(db.updates)
    assert updates["a.de"] == {"ceo_name": "Anna Schmidt", "ceo_gender": "Frau",
                               "email": "info@a.de"}
    assert "ceo_name" not in updates["b.de"]  # below 0.7: the CEO is dropped
    assert updates["b.de"]["city"] == "Berlin"
    assert "c.de" not in updates  # nothing to write
    assert summary.companies_updated == 4

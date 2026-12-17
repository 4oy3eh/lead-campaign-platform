#!/usr/bin/env python3
"""Contacts from the Impressum: prompt, schema, parsing, and applying them.

A run's contacts stage (``batch.py --stage contacts``) asks a cheap model,
separately from the WZ judge, for the CEO, their gender, the e-mail and the
postal address in the site's condensed Impressum (``CompactSiteDoc.impressum``,
kept by the WZ crawl). The prompt (``prompts/wz_contacts.txt``) carries the
rules of the enrichment's ``impressum_contact_analyzer.txt`` part A, with the
Geschäftsführer ahead of a Präsident or Vorsitzender. A separate call leaves
the WZ answer untouched; asked in the judge's own call, the same block changed
about 8 % of the primary codes (2026-10-11, 474 sites).

The answer is stored on the run's result row (``wz_site_results.contacts``)
and travels with ``batch export``. ``companies`` changes only on ``publish``
(or ``contacts ID``), through the enrichment's own code:

* :func:`enrichment.result_mapping.impressum_to_result` accepts a CEO only at
  :data:`CONTACT_CONFIDENCE_THRESHOLD` or above and drops ``unavailable``;
* ``db.enrichment.update_company_unified_enrichment`` fills ``ceo_name`` /
  ``ceo_gender`` only where they are empty, replaces the e-mail of OSM rows
  and fills it elsewhere only where empty, and fills address, PLZ, city and
  country only where empty.

Applying twice changes nothing the first application wrote.
"""
from __future__ import annotations

import hashlib
from dataclasses import dataclass

from database.wz import WzStore
from enrichment.result_mapping import impressum_to_result
from enrichment.wz_classifier.judge import normalize_document, parse_json_object

CONTACTS_PROMPT_PATH = "prompts/wz_contacts.txt"
#: The model the separate call was validated with (82.8 % of known CEOs found
#: again on 474 sites, ~1,240 prompt and 110 output tokens per site).
DEFAULT_CONTACTS_MODEL = "gemini-2.5-flash-lite"
CONTACTS_MAX_OUTPUT_TOKENS = 512
#: Measured per call on the 474-site check, for estimates.
CONTACTS_PROMPT_TOKENS = 1_240
CONTACTS_OUTPUT_TOKENS = 110
#: The enrichment's default (``UnifiedEnrichmentConfig.confidence_threshold``).
CONTACT_CONFIDENCE_THRESHOLD = 0.7
#: Websites :func:`apply_run_contacts` reads and writes per transaction.
APPLY_BATCH = 500
#: Fields of the answer, as ``impressum_contact_analyzer.txt`` part A names
#: them, so ``impressum_to_result`` reads both.
CONTACT_STRING_FIELDS = ("ceo_name", "email", "address", "plz", "city", "country")
CEO_GENDERS = ("Herr", "Frau")


def contacts_schema() -> dict:
    """The response schema: one ``impressum`` object with part A's fields."""
    properties = {name: {"type": "STRING", "nullable": True}
                  for name in CONTACT_STRING_FIELDS}
    properties["ceo_gender"] = {"type": "STRING", "enum": list(CEO_GENDERS),
                                "nullable": True}
    properties["found"] = {"type": "BOOLEAN"}
    properties["confidence"] = {"type": "NUMBER"}
    impressum = {"type": "OBJECT", "properties": properties,
                 "required": ["ceo_name", "ceo_gender", "found", "confidence",
                              "email", "address", "plz", "city", "country"]}
    return {"type": "OBJECT", "properties": {"impressum": impressum},
            "required": ["impressum"]}


def clean_impressum(impressum: str | None) -> str:
    """The Impressum as the prompt shows it: whitespace runs collapsed."""
    return normalize_document(impressum or "").strip()


def impressum_sha256(impressum: str | None) -> str:
    """sha256 of the cleaned Impressum: identical ones are asked once."""
    return hashlib.sha256(clean_impressum(impressum).encode("utf-8")).hexdigest()


def build_contacts_prompt(template: str, impressum: str | None) -> str | None:
    """The contacts prompt for one site.

    Args:
        template: ``prompts/wz_contacts.txt`` as read.
        impressum: ``CompactSiteDoc.impressum``.

    Returns:
        The rendered prompt, or None when there is no Impressum to read (the
        answer is then "nothing found", without a call).
    """
    text = clean_impressum(impressum)
    return template.replace("{impressum}", text) if text else None


def parse_contacts(raw_text: str | None) -> dict | None:
    """The ``impressum`` object of an answer, cleaned.

    Args:
        raw_text: The raw response text.

    Returns:
        A dict with ``found``, ``confidence``, ``ceo_name``, ``ceo_gender``,
        ``email``, ``address``, ``plz``, ``city`` and ``country``, or None
        when the answer carries no such object. Unknown keys are dropped and
        wrong types become empty values.
    """
    data = parse_json_object(raw_text or "").get("impressum")
    if not isinstance(data, dict):
        return None
    contacts = {}
    for name in CONTACT_STRING_FIELDS:
        value = data.get(name)
        text = value.strip() if isinstance(value, str) else ""
        contacts[name] = text or None
    gender = data.get("ceo_gender")
    contacts["ceo_gender"] = gender if gender in CEO_GENDERS else None
    contacts["found"] = data.get("found") is True
    try:
        contacts["confidence"] = min(1.0, max(0.0, float(data.get("confidence") or 0)))
    except (TypeError, ValueError):
        contacts["confidence"] = 0.0
    return contacts


def nothing_found() -> dict:
    """The answer for a site without an Impressum, given without a call."""
    contacts = {name: None for name in CONTACT_STRING_FIELDS}
    contacts.update(ceo_name="unavailable", ceo_gender=None, found=False,
                    confidence=0.0)
    return contacts


@dataclass
class ContactsSummary:
    """What applying a run's contacts did.

    Attributes:
        websites: Results that carried contacts.
        with_ceo: Of those, a CEO the rules accept.
        with_email: Of those, an e-mail.
        with_address: Of those, a street address.
        companies_updated: Company rows the updates touched (a row whose
            fields were all filled already still counts).
    """

    websites: int = 0
    with_ceo: int = 0
    with_email: int = 0
    with_address: int = 0
    companies_updated: int = 0


def apply_run_contacts(db, run_id: int,
                       threshold: float = CONTACT_CONFIDENCE_THRESHOLD,
                       pending_only: bool = False) -> ContactsSummary:
    """Write a run's Impressum contacts into ``companies``, filling gaps only.

    Args:
        db: A connected manager.
        run_id: The run.
        threshold: Minimum CEO confidence.
        pending_only: Only contacts not applied yet (the pipeline, after
            each collect); ``publish`` applies them all again, which changes
            nothing already written.

    Returns:
        The counts.

    Read and written :data:`APPLY_BATCH` websites at a time, each page in one
    transaction, so a full run neither holds every contact in memory nor
    commits once per website. Each page is then marked applied.
    """
    wz = WzStore(db)
    summary = ContactsSummary()
    after = None
    while page := wz.get_wz_run_contacts(run_id, after=after, limit=APPLY_BATCH,
                                         pending_only=pending_only):
        updates = []
        for website, contacts in page:
            summary.websites += 1
            data, flags = impressum_to_result(contacts, threshold)
            summary.with_ceo += flags["ceo_found"]
            summary.with_email += flags["email_found"]
            summary.with_address += bool(data.get("address"))
            if data:
                updates.append((website, data))
        summary.companies_updated += db.enrichment.update_companies_unified_enrichment(updates)
        wz.mark_wz_contacts_applied(run_id, [website for website, _ in page])
        after = page[-1][0]
    return summary


def format_contacts(run_id: int, summary: ContactsSummary) -> str:
    """One line for the command line."""
    return (f"run {run_id} contacts: {summary.websites:,} websites read, CEO "
            f"{summary.with_ceo:,}, e-mail {summary.with_email:,}, address "
            f"{summary.with_address:,}; {summary.companies_updated:,} company rows "
            f"updated (empty fields only, OSM e-mails replaced)")

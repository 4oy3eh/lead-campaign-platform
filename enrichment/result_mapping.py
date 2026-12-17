#!/usr/bin/env python3
"""Map Gemini enrichment output to DB columns — single source of truth.

Shared by the interactive (:mod:`workers.unified_enrichment_worker`) and night
batch (:mod:`workers.batch_enrichment_worker`) enrichers so the validation /
column rules live in exactly one place (previously duplicated as
``_collect_impressum_fields`` and ``impressum_to_result`` with a "keep in sync"
comment). Pure logic: no Qt, no DB, no network.
"""
from __future__ import annotations

import json
from typing import Optional

from shared.email_leads import first_address

# ---------------------------------------------------------------------------
# Country normalisation
# ---------------------------------------------------------------------------

# Country names (German/English/native) → ISO-3166 alpha-2, for impressum
# pages that spell the country out instead of using a code. Without this map
# a naive upper()[:2] turns "Germany" into "GE" (Georgia).
_COUNTRY_NAME_TO_ISO = {
    "deutschland": "DE", "germany": "DE",
    "österreich": "AT", "oesterreich": "AT", "austria": "AT",
    "schweiz": "CH", "switzerland": "CH", "suisse": "CH", "svizzera": "CH",
    "liechtenstein": "LI",
    "luxemburg": "LU", "luxembourg": "LU",
    "niederlande": "NL", "netherlands": "NL", "nederland": "NL",
    "belgien": "BE", "belgium": "BE",
    "frankreich": "FR", "france": "FR",
    "polen": "PL", "poland": "PL", "polska": "PL",
    "tschechien": "CZ", "czechia": "CZ", "czech republic": "CZ",
    "italien": "IT", "italy": "IT", "italia": "IT",
    "dänemark": "DK", "denmark": "DK", "danmark": "DK",
    "spanien": "ES", "spain": "ES", "españa": "ES",
    "großbritannien": "GB", "united kingdom": "GB",
    "vereinigtes königreich": "GB",
}


def normalize_country_code(value) -> str:
    """Normalise a country value (ISO code or spelled-out name) to ISO alpha-2.

    Args:
        value: Raw country string from the impressum analysis (may be an ISO
            code like "DE", a name like "Deutschland", or anything else).

    Returns:
        Two-letter uppercase ISO code, or "" when the value is empty or not
        recognised (better no value than a wrong one in the DB).
    """
    if not value:
        return ""
    s = str(value).strip()
    if len(s) == 2 and s.isalpha():
        return s.upper()
    return _COUNTRY_NAME_TO_ISO.get(s.lower(), "")


# ---------------------------------------------------------------------------
# JSON parsing
# ---------------------------------------------------------------------------


def parse_json(text: str) -> Optional[dict]:
    """Parse a JSON object from raw Gemini response, stripping markdown fences.

    With JSON response mode enabled the text is normally already clean JSON;
    the fence/brace stripping remains as a defensive fallback.

    Args:
        text: Raw text from Gemini.

    Returns:
        Parsed dict or None on failure.
    """
    if not text:
        return None
    cleaned = text.strip()
    if "```" in cleaned:
        parts = cleaned.split("```")
        if len(parts) >= 3:
            cleaned = parts[1]
            if cleaned.startswith("json"):
                cleaned = cleaned[4:]
            cleaned = cleaned.strip()
    cleaned = cleaned.strip("`").strip()
    if not cleaned.startswith("{"):
        start = cleaned.find("{")
        end = cleaned.rfind("}")
        if start != -1 and end != -1:
            cleaned = cleaned[start : end + 1]
    try:
        return json.loads(cleaned)
    except json.JSONDecodeError:
        return None


# ---------------------------------------------------------------------------
# Impressum / contact-form → DB columns
# ---------------------------------------------------------------------------

# ``companies.ceo_gender`` is VARCHAR(10) with a CHECK (Herr|Frau|NULL). The
# model is asked for exactly "Herr"/"Frau"/null but occasionally returns a
# longer or off-domain value ("männlich", "keine Angabe", …) — which raised
# "value too long for type character varying(10)" and aborted the whole night-
# batch collect. Normalise to the strict domain here so no invalid value is
# ever written.
_GENDER_MALE = {"herr", "männlich", "maennlich", "male", "mann", "mr", "m"}
_GENDER_FEMALE = {"frau", "weiblich", "female", "mrs", "ms", "f", "w"}


def normalize_ceo_gender(value) -> Optional[str]:
    """Map a raw gender value to the strict DB domain: 'Herr', 'Frau', or None.

    Args:
        value: Raw ``ceo_gender`` from the impressum analysis.

    Returns:
        "Herr" / "Frau", or None when the value is empty or not clearly
        male/female (better no value than an invalid one).
    """
    if not value:
        return None
    s = str(value).strip().lower()
    if s in _GENDER_MALE:
        return "Herr"
    if s in _GENDER_FEMALE:
        return "Frau"
    return None


def clean_plz(value) -> str:
    """Return a postal code that always fits ``companies.plz`` (VARCHAR(10)).

    A messy value like "12345 Berlin" is reduced to its first token; anything
    still longer than 10 chars is hard-clamped so it can never overflow the
    column (which crashed the batch collect).

    Args:
        value: Raw ``plz`` from the impressum analysis.

    Returns:
        Cleaned postal code string (≤ 10 chars).
    """
    s = str(value).strip()
    if len(s) <= 10:
        return s
    first = s.split()[0] if s.split() else s
    return first[:10]


def impressum_to_result(imp: dict, confidence_threshold: float) -> tuple[dict, dict]:
    """Convert impressum analysis output into DB columns + stat flags.

    Single source of truth for the CEO/email/address validation rules — used
    by both enrichers. Country is normalised to ISO alpha-2; the legacy
    ``ceo_name == "unavailable"`` marker and sub-threshold confidence are
    rejected.

    Args:
        imp: Parsed impressum JSON from Gemini.
        confidence_threshold: Minimum CEO confidence to accept.

    Returns:
        Tuple ``(result_data, flags)`` where flags has keys
        ``ceo_found`` / ``email_found`` (bools).
    """
    result: dict = {}
    flags = {"ceo_found": False, "email_found": False}

    if (
        imp.get("found")
        and imp.get("ceo_name")
        and imp["ceo_name"] != "unavailable"
        and imp.get("confidence", 0.0) >= confidence_threshold
    ):
        result["ceo_name"] = imp["ceo_name"]
        gender = normalize_ceo_gender(imp.get("ceo_gender"))
        if gender:
            result["ceo_gender"] = gender
        flags["ceo_found"] = True

    # One recipient: a page can steer the answer into a list of addresses.
    email = first_address(imp.get("email"))
    if email:
        result["email"] = email.lower()
        flags["email_found"] = True

    if imp.get("address"):
        result["address"] = str(imp["address"]).strip()
    if imp.get("plz"):
        result["plz"] = clean_plz(imp["plz"])
    if imp.get("city"):
        result["city"] = str(imp["city"]).strip()
    country_code = normalize_country_code(imp.get("country"))
    if country_code:
        result["country"] = country_code

    return result, flags


def form_to_payload(form: dict, contact_form_url: str) -> Optional[dict]:
    """Convert contact-form analysis output into the contact_forms payload.

    Args:
        form: Parsed contact_form JSON from Gemini.
        contact_form_url: URL of the analysed contact page.

    Returns:
        Payload dict for ``upsert_contact_form_for_website``, or None when
        no form was found.
    """
    if not form.get("found"):
        return None
    status = (
        "captcha" if form.get("has_captcha")
        else ("js_only" if form.get("is_js_only") else "ready")
    )
    return {
        "status": status,
        "contact_page_url": contact_form_url,
        "form_action": form.get("form_action"),
        "form_method": form.get("form_method", "POST"),
        "form_fields": form.get("fields", {}),
        "has_captcha": form.get("has_captcha", False),
        "is_js_only": form.get("is_js_only", False),
    }

"""Validator: confirms a company is German via PLZ + city cross-check.

Uses the official geonames German postal code dataset (data/de_plz_cities.json).
Never excludes a company — only tags confirmed German companies as country='DE'.
Skips companies that already have a country set by a previous validator.
"""
import json
import re
from pathlib import Path
from validators.base_validator import BaseValidator, ValidationResult

# ─── PLZ DATASET ──────────────────────────────────────────────────────────────

_DATA_FILE = Path(__file__).parent.parent / 'data' / 'de_plz_cities.json'

def _load_plz_data() -> dict[str, list[str]]:
    try:
        with open(_DATA_FILE, encoding='utf-8') as f:
            return json.load(f)
    except FileNotFoundError:
        return {}

_PLZ_CITIES: dict[str, list[str]] = _load_plz_data()

# Valid German PLZ: 5 digits, 01001–99998
_PLZ_RE = re.compile(r'^\d{5}$')


def _is_valid_de_plz(plz: str) -> bool:
    plz = (plz or '').strip()
    if not _PLZ_RE.match(plz):
        return False
    return 1001 <= int(plz) <= 99998


# ─── CITY MATCHING ────────────────────────────────────────────────────────────

# English names for German cities that are commonly used in data
_CITY_EN_TO_DE: dict[str, str] = {
    'munich': 'münchen',
    'cologne': 'köln',
    'nuremberg': 'nürnberg',
    'nuernberg': 'nürnberg',
    'hanover': 'hannover',
    'dusseldorf': 'düsseldorf',
    'duesseldorf': 'düsseldorf',
    'frankfurt': 'frankfurt am main',
    'brunswick': 'braunschweig',
    'aachen': 'aachen',
    'freiburg': 'freiburg im breisgau',
    'mainz': 'mainz',
    'augsburg': 'augsburg',
}


def _normalize_city(city: str) -> list[str]:
    """Return normalized variants of a city name for fuzzy matching.

    Produces:
    - lowercase, stripped
    - umlaut-transliterated (ä→ae, ö→oe, ü→ue, ß→ss)
    - parenthetical stripped: "Halle (Saale)" → also "halle" and "halle saale"
    - English alias if known
    """
    if not city:
        return []

    base = city.strip().lower()
    variants = {base}

    # Umlaut normalization
    transliterated = (base
                      .replace('ä', 'ae').replace('ö', 'oe')
                      .replace('ü', 'ue').replace('ß', 'ss'))
    variants.add(transliterated)

    # Strip parenthetical annotation: "Halle (Saale)" → "halle" + "halle saale"
    no_paren = re.sub(r'\s*\(.*?\)', '', base).strip()
    if no_paren and no_paren != base:
        variants.add(no_paren)
        paren_content = re.search(r'\((.*?)\)', base)
        if paren_content:
            variants.add(f"{no_paren} {paren_content.group(1).strip()}")

    # English alias
    for eng, de in _CITY_EN_TO_DE.items():
        if base == eng or transliterated == eng:
            variants.add(de)
            break

    return list(variants)


def _city_matches_plz(city: str, plz: str) -> bool:
    """Return True if the city name plausibly matches any city for the given PLZ."""
    known_cities = _PLZ_CITIES.get(plz, [])
    if not known_cities:
        return False

    city_variants = set(_normalize_city(city))
    for known in known_cities:
        known_variants = set(_normalize_city(known))
        # Check any overlap between city variants and known city variants
        if city_variants & known_variants:
            return True
        # Also check substring: "Hamburg Altstadt" should match "Hamburg"
        for cv in city_variants:
            for kv in known_variants:
                if cv in kv or kv in cv:
                    return True
    return False


# ─── VALIDATOR ────────────────────────────────────────────────────────────────

class GermanyValidator(BaseValidator):
    """Tags company as German (DE) based on PLZ + optional city cross-check.

    Rules:
    - Skips companies that already have a country tag (set by CountryValidator).
    - PLZ field must be a valid German postal code (5 digits, 01001–99998).
    - PLZ must exist in the German postal code database.
    - If city is present: cross-checks city against known cities for that PLZ.
      Mismatch = data quality issue, NOT exclusion (PLZ is the reliable signal).
    - Never sets exclude=True — only provides detected_country='DE'.
    """

    def validate(self, company: dict) -> ValidationResult:
        # Skip if country already determined by a previous validator
        if company.get('country'):
            return ValidationResult(valid=True)

        plz = (company.get('plz') or '').strip()

        # PLZ must be a valid German format
        if not _is_valid_de_plz(plz):
            return ValidationResult(valid=True)

        # PLZ must exist in our dataset
        if plz not in _PLZ_CITIES:
            return ValidationResult(valid=True)

        # PLZ confirmed German — now check city as bonus signal
        city = (company.get('city') or '').strip()
        if city and _city_matches_plz(city, plz):
            method = 'plz_city'
        else:
            # City absent or mismatch — PLZ alone is still reliable
            method = 'plz_only'

        return ValidationResult(
            valid=True,
            metadata={'detected_country': 'DE', 'detection_method': method},
        )

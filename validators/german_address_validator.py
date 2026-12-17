"""Validator: detects company country from multiple signals and excludes non-German ones.

Detection priority:
  1. Website TLD (.de / .fr / .at …) — definitive per domain
  2. PLZ field         — always a valid German PLZ in this dataset (scraped by PLZ)
  3. Phone country code (+49 / +33 / …) — only when explicit +XX prefix
  4. German address patterns (Straße, Am Markt, Im Tal, …) — fallback for .com/.net
  5. Foreign country keywords in address text — last-resort exclusion
  6. No usable signal  — pass through without tagging
"""
import re
from validators.base_validator import BaseValidator, ValidationResult

# ─── 1. WEBSITE TLD ───────────────────────────────────────────────────────────

# Country-specific TLDs → ISO code.  None = generic (inconclusive).
WEBSITE_TLD_COUNTRY: dict[str, str | None] = {
    'de': 'DE',
    'at': 'AT', 'ch': 'CH',
    'fr': 'FR', 'nl': 'NL', 'be': 'BE',
    'pl': 'PL', 'cz': 'CZ', 'sk': 'SK',
    'dk': 'DK', 'se': 'SE', 'no': 'NO', 'fi': 'FI',
    'it': 'IT', 'es': 'ES', 'pt': 'PT',
    'hu': 'HU', 'ro': 'RO', 'bg': 'BG', 'hr': 'HR',
    'ua': 'UA', 'ru': 'RU', 'tr': 'TR',
    'cn': 'CN', 'jp': 'JP', 'in': 'IN',
    'us': 'US', 'uk': 'GB', 'gb': 'GB',
    # Generic / inconclusive
    'com': None, 'net': None, 'org': None,
    'eu': None, 'co': None, 'io': None,
    'info': None, 'biz': None, 'online': None,
    'shop': None, 'store': None, 'digital': None,
}


def _country_from_website(website: str) -> str | None:
    """Return ISO country code from website TLD, or None if inconclusive."""
    if not website:
        return None
    host = re.sub(r'^https?://', '', website.strip()).split('/')[0].lower()
    if not host:
        return None
    tld = host.rsplit('.', 1)[-1]
    return WEBSITE_TLD_COUNTRY.get(tld, None)   # None for unknown TLD too


# ─── 2. PLZ ───────────────────────────────────────────────────────────────────

def _is_valid_de_plz(plz: str) -> bool:
    """Return True if plz is a 5-digit German postal code (01001–99998).

    Data was originally scraped by German PLZ, so any non-empty plz field
    is expected to be a real German postal code.
    """
    plz = (plz or '').strip()
    if not re.match(r'^\d{5}$', plz):
        return False
    return 1001 <= int(plz) <= 99998


# ─── 3. PHONE COUNTRY CODE ────────────────────────────────────────────────────

# International dialing codes → ISO country code.
# Longer codes must be checked before shorter prefixes (e.g. +358 before +35).
PHONE_COUNTRY_CODES: dict[str, str] = {
    '+49': 'DE',
    '+43': 'AT', '+41': 'CH',
    '+33': 'FR', '+31': 'NL', '+32': 'BE',
    '+48': 'PL', '+420': 'CZ', '+421': 'SK',
    '+45': 'DK', '+46': 'SE', '+47': 'NO', '+358': 'FI',
    '+39': 'IT', '+34': 'ES', '+351': 'PT',
    '+36': 'HU', '+40': 'RO', '+359': 'BG', '+385': 'HR',
    '+380': 'UA', '+7': 'RU', '+90': 'TR',
    '+86': 'CN', '+81': 'JP', '+91': 'IN',
    '+1': 'US', '+44': 'GB',
}

# Pre-sorted by length descending so longer codes match first
_PHONE_CODES_SORTED = sorted(PHONE_COUNTRY_CODES, key=len, reverse=True)


def _country_from_phone(phone: str) -> str | None:
    """Return ISO country code from phone number if international prefix is present.

    Only fires on numbers with an explicit country code (+XX or 00XX).
    Numbers starting with a single 0 (national format) are skipped — cannot
    determine country without knowing the dialing plan.
    """
    if not phone:
        return None
    # Strip formatting characters
    digits = re.sub(r'[\s\-\(\)\/\.\u00a0]', '', phone.strip())
    # Normalise 00XX → +XX (European IDD prefix)
    if digits.startswith('00'):
        digits = '+' + digits[2:]
    if not digits.startswith('+'):
        return None   # national format — skip
    for code in _PHONE_CODES_SORTED:
        if digits.startswith(code):
            return PHONE_COUNTRY_CODES[code]
    return None


# ─── 4. GERMAN ADDRESS PATTERNS ───────────────────────────────────────────────

# Matches German-specific address structures:
#   • Compound street names: Hauptstraße, Kirchweg, Marktplatz, Lindenallee,
#     Stadtring, Elbdamm, Gutshof, Weinbergsteig, Waldpfad, Rheinchaussee
#   • Standalone Straße / Str. abbreviation
#   • Prepositional address phrases: Am Markt, Im Tal, Zur Linde, Zum Bahnhof,
#     An der Elbe, Auf dem Berg, Beim Gasthof, Hinter dem Wald, Vor dem Tor,
#     Unter den Linden, Neben der Kirche
DE_ADDRESS_RE = re.compile(
    # ── suffix compounds ──────────────────────────────────────────────────────
    r'\b\w+(?:straße|strasse|gasse|gässchen|weg|platz|ring|allee|damm|hof'
    r'|steig|pfad|chaussee|graben|bach|markt)\b'
    # ── standalone Straße / abbreviation ──────────────────────────────────────
    r'|\bstraße\b|\bstrasse\b|\bstr\.'
    # ── prepositional address phrases (Am …, Im …, Zur …, etc.) ──────────────
    r'|\b(?:'
    r'am|im'
    r'|zur?'                           # Zur Linde / Zum Bahnhof
    r'|an\s+der?'                      # An der Elbe / An dem Bach
    r'|auf\s+de[mr]'                   # Auf dem Berg / Auf der Höhe
    r'|beim'                           # Beim Gasthof
    r'|hinter\s+de[mr]?'              # Hinter dem Wald
    r'|vor\s+de[mr]?'                 # Vor dem Tor
    r'|unter\s+den?'                   # Unter den Linden / Unter dem Dach
    r'|neben\s+de[mr]?'               # Neben der Kirche
    r'|in\s+der?'                      # In der Au / In dem Park
    r')\s+\w+',
    re.IGNORECASE | re.UNICODE,
)


def _has_de_address_pattern(address: str) -> bool:
    return bool(address and DE_ADDRESS_RE.search(address))


# ─── 5. FOREIGN KEYWORD FALLBACK ─────────────────────────────────────────────

FOREIGN_KEYWORDS: dict[str, str] = {
    'france': 'FR', 'frankreich': 'FR',
    'finland': 'FI', 'finnland': 'FI', 'suomi': 'FI',
    'united states': 'US', 'usa': 'US',
    'illinois': 'US', 'california': 'US', 'new york': 'US',
    'netherlands': 'NL', 'niederlande': 'NL', 'holland': 'NL',
    'belgium': 'BE', 'belgien': 'BE',
    'poland': 'PL', 'polen': 'PL',
    'czech': 'CZ', 'tschechien': 'CZ',
    'denmark': 'DK', 'dänemark': 'DK',
    'sweden': 'SE', 'schweden': 'SE',
    'norway': 'NO', 'norwegen': 'NO',
    'italy': 'IT', 'italien': 'IT',
    'spain': 'ES', 'spanien': 'ES',
    'portugal': 'PT',
    'hungary': 'HU', 'ungarn': 'HU',
    'romania': 'RO', 'rumänien': 'RO',
    'ukraine': 'UA',
    'russia': 'RU', 'russland': 'RU',
    'turkey': 'TR', 'türkei': 'TR',
    'china': 'CN',
    'japan': 'JP',
    'india': 'IN', 'indien': 'IN',
    'austria': 'AT', 'österreich': 'AT',
    'switzerland': 'CH', 'schweiz': 'CH',
}

_KEYWORD_PATTERNS: dict[str, re.Pattern] = {
    kw: re.compile(r'(?<!\w)' + re.escape(kw) + r'(?!\w)')
    for kw in FOREIGN_KEYWORDS
}


def _country_from_keywords(company: dict) -> str | None:
    """Scan address+city text for foreign country names (whole-word match)."""
    text = ' '.join([
        company.get('address') or '',
        company.get('city') or '',
    ]).lower()
    for keyword, country_code in FOREIGN_KEYWORDS.items():
        if _KEYWORD_PATTERNS[keyword].search(text):
            return country_code
    return None


# ─── COMBINED DETECTION ───────────────────────────────────────────────────────

def _detect_country(company: dict) -> tuple[str | None, str]:
    """Try each signal in priority order.

    Returns:
        (country_code, method)  where country_code is None if undetermined.
    """
    # 1. Website TLD
    country = _country_from_website(company.get('website') or '')
    if country is not None:
        return country, 'website_tld'

    # 2. PLZ — always valid in this dataset
    if _is_valid_de_plz(company.get('plz') or ''):
        return 'DE', 'plz'

    # 3. Phone international prefix
    country = _country_from_phone(company.get('phone') or '')
    if country is not None:
        return country, 'phone'

    # 4. German street/address patterns
    if _has_de_address_pattern(company.get('address') or ''):
        return 'DE', 'street_pattern'

    # 5. Foreign keyword in address text
    country = _country_from_keywords(company)
    if country is not None:
        return country, 'address_keyword'

    return None, 'unknown'


# ─── VALIDATOR ────────────────────────────────────────────────────────────────

class GermanAddressValidator(BaseValidator):
    """Detects company country and excludes non-German companies."""

    def validate(self, company: dict) -> ValidationResult:
        country, method = _detect_country(company)

        if country == 'DE':
            return ValidationResult(
                valid=True,
                metadata={'detected_country': 'DE', 'detection_method': method},
            )

        if country is not None:
            return ValidationResult(
                valid=False,
                exclude=True,
                reason=f"Foreign country ({method}): {country}",
                metadata={'detected_country': country, 'detection_method': method},
            )

        # No signal — pass through without tagging
        return ValidationResult(valid=True)

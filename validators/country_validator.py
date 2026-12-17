"""Validator: detects company country from website TLD and phone number.

Detection priority:
  1. Website TLD (.de / .fr / .at …) — definitive per domain
  2. Phone country code (+49 / +33 / …) — only when explicit +XX prefix
  3. Foreign country keywords in address/city text — last-resort exclusion
  4. No usable signal — pass through without tagging
"""
import re
from validators.base_validator import BaseValidator, ValidationResult

# ─── WEBSITE TLD ──────────────────────────────────────────────────────────────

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
    return WEBSITE_TLD_COUNTRY.get(tld, None)


# ─── PHONE COUNTRY CODE ───────────────────────────────────────────────────────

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

_PHONE_CODES_SORTED = sorted(PHONE_COUNTRY_CODES, key=len, reverse=True)


def _country_from_phone(phone: str) -> str | None:
    """Return ISO country code from phone if international prefix (+XX / 00XX) is present.

    Skips numbers starting with a single 0 (national format — country unknown).
    """
    if not phone:
        return None
    digits = re.sub(r'[\s\-\(\)\/\.\u00a0]', '', phone.strip())
    if digits.startswith('00'):
        digits = '+' + digits[2:]
    if not digits.startswith('+'):
        return None
    for code in _PHONE_CODES_SORTED:
        if digits.startswith(code):
            return PHONE_COUNTRY_CODES[code]
    return None


# ─── FOREIGN KEYWORD FALLBACK ─────────────────────────────────────────────────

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


# ─── VALIDATOR ────────────────────────────────────────────────────────────────

class CountryValidator(BaseValidator):
    """Detects company country from website TLD and phone number.

    Excludes companies identified as non-German.
    Passes through companies whose country cannot be determined (no signal).
    """

    def validate(self, company: dict) -> ValidationResult:
        """Detect country via TLD → Phone → keywords → None.

        Args:
            company: dict with optional keys: website, phone, address, city.
        """
        # 1. Website TLD
        country = _country_from_website(company.get('website') or '')
        if country is not None:
            method = 'website_tld'
            return self._result(country, method)

        # 2. Phone international prefix
        country = _country_from_phone(company.get('phone') or '')
        if country is not None:
            method = 'phone'
            return self._result(country, method)

        # 3. Foreign keyword fallback
        country = _country_from_keywords(company)
        if country is not None:
            method = 'address_keyword'
            return self._result(country, method)

        # 4. No signal — pass through
        return ValidationResult(valid=True)

    @staticmethod
    def _result(country: str, method: str) -> ValidationResult:
        if country == 'DE':
            return ValidationResult(
                valid=True,
                metadata={'detected_country': 'DE', 'detection_method': method},
            )
        return ValidationResult(
            valid=False,
            metadata={'detected_country': country, 'detection_method': method},
        )

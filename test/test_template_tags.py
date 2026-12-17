"""
Validates that all {tags} used in templates are correctly resolved
by ContentGenerator and passed through by TemplateEngine.
"""

import logging
import re
from datetime import datetime, date
from pathlib import Path
from typing import Set

import pytest

from workers.content_generator import ContentGenerator
from workers.template_engine import TemplateEngine
from workers.template_loader import TemplateLoader

# Suppress "Template file missing" noise from TemplateLoader for missing profile files
logging.getLogger("workers.template_loader").setLevel(logging.ERROR)

# ============================================================================
# Constants
# ============================================================================

TEMPLATES_DIR = Path(__file__).parent.parent / "templates" / "default"

# Tags the template engine deliberately passes through (PDF renderer handles them)
FORMATTING_TAGS: Set[str] = {
    "right", "/right",
    "center", "/center",
    "left", "/left",
    "blue", "/blue",
    "br",
}

# Tags that may start with these prefixes (blank:0.5, etc.)
FORMATTING_PREFIXES = ("blank:",)

# All template files that content_generator renders
TEMPLATE_FILES = [
    "letter_1.txt",
    "letter_2.txt",
    "email_1.txt",
    "email_2.txt",
    "contact_short.txt",
    "contact_medium.txt",
    "contact_long.txt",
    "contact_max.txt",
]

# address.txt is rendered separately (by _build_address in pdf_generator)
ADDRESS_TEMPLATE = "address.txt"

# Realistic sample company from DB (all fields that DB provides)
SAMPLE_COMPANY = {
    "company_id": 42,
    "firma": "Müller GmbH & Co. KG",
    "ceo_name": "Max Müller",
    "ceo_gender": "Herr",
    "email": "max.mueller@example.de",
    "website": "https://www.mueller-gmbh.de",
    "strasse": "Hauptstraße 123",
    "plz": "01234",
    "ort": "Dresden",
    "city": "Dresden",
    "region": "Sachsen",
    "ki_url_text": (
        "Auf Ihrer Webseite präsentieren Sie sich als modernes Unternehmen "
        "mit Fokus auf Qualität und Kundenzufriedenheit."
    ),
}

SAMPLE_SETTINGS = {
    "days_before_letter1": 14,
    "days_before_letter2": 7,
    "terminlink": "https://calendly.com/example/30min",
    "work_hours_start": 9,
    "work_hours_end": 17,
}

SAMPLE_CAMPAIGN_DATES = {
    "letter_1_date": date(2026, 3, 1),
    "letter_2_date": date(2026, 3, 8),
}


# ============================================================================
# Helpers
# ============================================================================

def extract_variable_tags(text: str) -> Set[str]:
    """Extract {tags} that are NOT formatting directives."""
    all_tags = re.findall(r'\{([^{}]+)\}', text)
    variable_tags = set()
    for tag in all_tags:
        tag = tag.strip()
        # Skip filter expressions (variable|filter — the variable part is fine)
        bare = tag.split('|')[0].strip()
        # Skip formatting tags
        if bare in FORMATTING_TAGS:
            continue
        if any(bare.startswith(p) for p in FORMATTING_PREFIXES):
            continue
        # Skip conditional/loop keywords
        if bare.startswith(('if ', 'for ', 'endif', 'endfor')):
            continue
        variable_tags.add(bare)
    return variable_tags


def render_and_check(
    name: str,
    template_text: str,
    context: dict,
) -> list[str]:
    """Render template and return list of unresolved variable tags."""
    engine = TemplateEngine()
    rendered = engine.render(template_text, context)
    remaining = extract_variable_tags(rendered)
    # Filter out truly empty (engine may leave formatting tags — those are OK)
    return sorted(remaining)


# ============================================================================
# Tests
# ============================================================================

def _generator() -> ContentGenerator:
    """A generator on the bundled templates.

    Without a loader it reads <app data>/profiles: real firms' templates in a checkout.
    """
    loader = TemplateLoader(str(TEMPLATES_DIR.parent))
    return ContentGenerator(template_loader=loader, settings=SAMPLE_SETTINGS)


def _sample_context() -> dict:
    """Build the render context ContentGenerator produces for SAMPLE_COMPANY."""
    generator = _generator()
    send_date = datetime(2026, 3, 15, 10, 30)
    dates = generator._calculate_dates(send_date, campaign_dates=SAMPLE_CAMPAIGN_DATES)
    return generator._prepare_context(SAMPLE_COMPANY, dates)


@pytest.mark.parametrize("filename", TEMPLATE_FILES)
def test_all_template_tags_resolved(filename: str) -> None:
    """Render each template with realistic sample data: no variable {tag} remains."""
    path = TEMPLATES_DIR / filename
    assert path.exists(), f"{filename} not found"

    template_text = path.read_text(encoding="utf-8")
    assert render_and_check(filename, template_text, _sample_context()) == []


def test_address_template_tags_resolved() -> None:
    """
    address.txt uses {firma}, {ceo_gender}, {ceo_name}, {strasse}, {plz}, {ort}.
    These must all be present in company_data (pdf_generator passes them directly).
    """
    path = TEMPLATES_DIR / ADDRESS_TEMPLATE
    assert path.exists(), f"{ADDRESS_TEMPLATE} not found"

    template_text = path.read_text(encoding="utf-8")
    required_tags = extract_variable_tags(template_text)

    # pdf_generator passes company_data directly (no ContentGenerator step)
    missing = [tag for tag in required_tags if not SAMPLE_COMPANY.get(tag)]
    assert missing == [], f"tags missing from company_data: {missing}"

    # Also render to confirm
    assert render_and_check(ADDRESS_TEMPLATE, template_text, SAMPLE_COMPANY) == []


def test_context_contains_all_required_keys() -> None:
    """
    Cross-check: collect every tag from every template, then verify
    ContentGenerator._prepare_context() produces all of them.
    """
    context = _sample_context()

    all_required: Set[str] = set()
    for filename in TEMPLATE_FILES:
        path = TEMPLATES_DIR / filename
        assert path.exists(), f"{filename} not found"
        all_required |= extract_variable_tags(path.read_text(encoding="utf-8"))

    assert sorted(all_required - set(context.keys())) == []


@pytest.mark.parametrize(
    ("data", "expected"),
    [
        ({"ceo_gender": "Herr", "ceo_name": "Max Müller"}, "Sehr geehrter Herr Müller,"),
        ({"ceo_gender": "Frau", "ceo_name": "Anna Schmidt"}, "Sehr geehrte Frau Schmidt,"),
        ({"ceo_gender": "", "ceo_name": ""}, "Sehr geehrte Damen und Herren,"),
        ({"ceo_gender": "Herr", "ceo_name": ""}, "Sehr geehrte Damen und Herren,"),
        ({"ceo_gender": "", "ceo_name": "Solo"}, "Sehr geehrte Damen und Herren,"),
        ({"ceo_gender": "Herr", "ceo_name": "Dr. Karl Weber"}, "Sehr geehrter Herr Weber,"),
    ],
)
def test_anrede_line_format(data: dict, expected: str) -> None:
    """Verify greeting format for Herr / Frau / unknown."""
    generator = _generator()
    assert generator._format_anrede_line(data) == expected


@pytest.mark.parametrize(
    ("data", "expected"),
    [
        ({"ceo_gender": "Herr", "ceo_name": "Max Müller"}, "Herr Müller"),
        ({"ceo_gender": "Frau", "ceo_name": "Anna Schmidt"}, "Frau Schmidt"),
        ({"ceo_gender": "", "ceo_name": ""}, "Damen und Herren"),
    ],
)
def test_anrede_short_format(data: dict, expected: str) -> None:
    """Verify short greeting format."""
    generator = _generator()
    assert generator._format_anrede_short(data) == expected


# ============================================================================
# Backslashes in substituted values
#
# The replacement used to run result.replace(chr(92), chr(92)*2) "to prevent
# regex backreference errors". But this is re.sub's repl CALLABLE, and Python
# processes backslash escapes only when repl is a STRING - a callable's return
# value is inserted literally. So the escaping doubled every backslash that
# reached a template. 228 rows of the customer's 3.2M companies carry one,
# including real German place names written "Werder \ Havel".
# ============================================================================


def test_a_backslash_in_a_value_is_rendered_once():
    engine = TemplateEngine()
    for value in ("Werder \\ Havel", "C:\\Daten", "a\\\\b"):
        assert engine.render("{firma}", {"firma": value}) == value


def test_a_backslash_survives_a_template_with_other_text():
    engine = TemplateEngine()
    out = engine.render("Sehr geehrte Damen und Herren von {firma},",
                        {"firma": "Werder \\ Havel"})
    assert out == "Sehr geehrte Damen und Herren von Werder \\ Havel,"

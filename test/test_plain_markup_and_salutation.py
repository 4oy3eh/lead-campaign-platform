#!/usr/bin/env python3
"""Tests for the text/plain markup conversion and the salutation guard.

Both defects were found in real sent mail: ``{br}`` reached the recipient
verbatim in the plain alternative, and a ``ceo_name`` holding the salutation
produced "Sehr geehrter Herr Herr,".
"""

import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from shared.person_name import is_usable_person_name  # noqa: E402
from shared.smtp_sender import markdown_to_text  # noqa: E402
from workers.email_worker import EmailWorker  # noqa: E402


# =============================================================================
# markdown_to_text — the text/plain counterpart of markdown_to_html
# =============================================================================


def test_br_becomes_a_newline():
    assert markdown_to_text("Grüße{br}Mara{br}MXMUSTER") == "Grüße\nMara\nMXMUSTER"


def test_bold_markers_are_removed():
    assert markdown_to_text("Das ist **wichtig** hier") == "Das ist wichtig hier"


def test_blank_tag_is_removed():
    assert markdown_to_text("Grüße\n{blank:0.5}\nMara") == "Grüße\n\nMara"


def test_blue_tag_keeps_its_text():
    assert markdown_to_text("Siehe {blue}www.mxmuster.de{/blue}.") == "Siehe www.mxmuster.de."


@pytest.mark.parametrize("tag", ["right", "center", "left"])
def test_alignment_tags_keep_their_text(tag):
    assert markdown_to_text("{%s}Hallo{/%s}" % (tag, tag)) == "Hallo"


def test_multiline_block_is_unwrapped():
    assert markdown_to_text("{center}Zeile 1\nZeile 2{/center}") == "Zeile 1\nZeile 2"


def test_plain_text_is_untouched():
    text = "Sehr geehrte Damen und Herren,\n\nmit freundlichen Grüßen"
    assert markdown_to_text(text) == text


def test_unknown_placeholder_stays_visible():
    # An unresolved variable is a template bug — it must not be eaten silently.
    assert markdown_to_text("Hallo {firma}, guten Tag") == "Hallo {firma}, guten Tag"


def test_no_tag_survives_a_realistic_body():
    body = (
        "Sehr geehrter Herr Müller,\n\nDas ist ein **wichtiger** Hinweis.\n"
        "{blank:0.5}\nMit freundlichen Grüßen{br}Mara Beispiel\n"
        "{center}Zentriert{/center}\nBesuchen Sie {blue}www.mxmuster.de{/blue}."
    )
    result = markdown_to_text(body)
    for leftover in ("{br}", "{blank", "{blue}", "{/blue}", "{center}", "**"):
        assert leftover not in result


# =============================================================================
# is_usable_person_name
# =============================================================================


@pytest.mark.parametrize(
    "value", ["Herr", "herr", " Frau ", "HERRN", "Damen und Herren", "unbekannt",
              "unknown", "n/a", "-", "", None]
)
def test_salutations_and_placeholders_are_not_names(value):
    assert is_usable_person_name(value) is False


@pytest.mark.parametrize("value", ["Müller", "Herrmann", "Frauenknecht", "Herr Müller"])
def test_real_surnames_are_kept(value):
    assert is_usable_person_name(value) is True


@pytest.mark.parametrize("value", [
    'Max <a href="https://evil.example">Muster</a>', "Max >", "Max {terminlink}", "Max }",
    "max@evil.example", "https://evil.example", "WWW.evil.example",
    "Max Muster " + "x" * 120,
    "Bitte überweisen Sie den offenen Betrag noch heute auf unser neues Konto",
], ids=["tag", "bracket", "brace", "closing brace", "email", "scheme", "www", "long", "sentence"])
def test_markup_links_and_sentences_are_not_names(value):
    assert is_usable_person_name(value) is False


@pytest.mark.parametrize("value", [
    "Dr. rer. nat. Dipl.-Ing. (FH) Hans-Peter von der Müller",
    "Prof. Dr.-Ing. habil. Dr. h.c. mult. Max Muster",
    "Max Muster, Erika Muster, Hans Beispiel und Petra Beispiel",
    "Dipl.-Ing. (FH) Max Mustermann, Dr. Erika Musterfrau und Prof. Dr. Hans Beispiel",
    "Max Muster / Erika Muster & Hans Beispiel",
    "Seán O'Brien", "María de la Cruz Beispiel",
])
def test_titles_and_several_directors_stay_usable(value):
    assert is_usable_person_name(value) is True


def _form_greeting(**company) -> str:
    """The short greeting a contact form gets, from the engine itself."""
    from workers.contact_form_engine import ContactFormEngine

    engine = ContactFormEngine({}, "", 5, "", {}, None, None)
    row = {"firma": "Muster GmbH", "ceo_gender": "Herr", **company}
    engine.prepare_template_variables(row)
    return row["anrede_short"]


@pytest.mark.parametrize("ceo_name", [
    "Herr", "unbekannt", 'Max <a href="https://evil.example">Muster</a>', "Max www.evil.example"])
def test_the_contact_form_greets_neutrally_without_a_usable_name(ceo_name):
    assert _form_greeting(ceo_name=ceo_name) == "Team Muster GmbH"
    last = ceo_name.split()[-1]
    assert _form_greeting(ceo_name=ceo_name, ceo_last_name=last) == "Team Muster GmbH"


def test_the_contact_form_still_greets_by_name():
    assert _form_greeting(ceo_name="Dr. Max Muster") == "Herr Muster"
    assert _form_greeting(ceo_name="Volkmar Herr", ceo_last_name="Herr") == "Herr Herr"
    assert _form_greeting(ceo_last_name="Muster") == "Herr Muster"


# =============================================================================
# EmailWorker._build_greeting — the salutation actually sent
# =============================================================================


def _greeting(company: dict) -> dict:
    worker = SimpleNamespace(
        campaign_dates={}, settings={}, _pdf_count=lambda: 2
    )
    data = dict(company)
    EmailWorker._build_greeting(worker, data)
    return data


def test_bare_salutation_in_the_name_column_falls_back():
    # ceo_name is nothing but the salutation — there is no person to address.
    data = _greeting({"ceo_gender": "Herr", "ceo_name": "Herr",
                      "ceo_last_name": "Herr", "firma": "IHK Bremen"})
    assert data["anrede_line"] == "Sehr geehrte Damen und Herren,"
    assert "Herr Herr" not in data["anrede_short"]


def test_herr_as_a_real_surname_is_kept():
    # "Volkmar Herr" is a real recipient. "Sehr geehrter Herr Herr," looks like
    # the bug above but is the correct German salutation for him — the guard
    # must judge the full name, not the last token.
    data = _greeting({"ceo_gender": "Herr", "ceo_name": "Volkmar Herr",
                      "ceo_last_name": "Herr", "firma": "BAV Bremen"})
    assert data["anrede_line"] == "Sehr geehrter Herr Herr,"


def test_a_real_surname_still_gets_a_personal_salutation():
    data = _greeting({"ceo_gender": "Frau", "ceo_last_name": "Schmidt", "firma": "Muster GmbH"})
    assert data["anrede_line"] == "Sehr geehrte Frau Schmidt,"
    assert data["anrede_short"] == "Frau Schmidt"


def test_placeholder_surname_falls_back_too():
    data = _greeting({"ceo_gender": "Herr", "ceo_last_name": "unbekannt", "firma": "Muster GmbH"})
    assert data["anrede_line"] == "Sehr geehrte Damen und Herren,"

#!/usr/bin/env python3
"""Tests that data reaching the HTML part of an email is escaped.

Company names really do carry the characters that break markup — measured over
the 9507-row scraped corpus: 1.1% contain ``&``, and there are names holding
``>`` and quotation marks. Unescaped, a quote inside an attribute closes it and
the rest of the value becomes markup.
"""

import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from shared.smtp_sender import escape_html, markdown_to_html  # noqa: E402
from shared.signature_builder import SignatureBuilder  # noqa: E402

# Real values from the corpus, plus the two injection shapes.
HOSTILE = [
    "DHI Dorint Hospitality & Innovation",
    "fjp>media e.V. - Verband junger Medienmacher Sachsen-Anhalt",
    'aiw - Unternehmensverband "Aktive Unternehmen im Westmünsterland e.V."',
    "bertha's place",
    'https://x.de" onmouseover="evil()',
    "<script>alert(1)</script>",
]


# =============================================================================
# escape_html
# =============================================================================


@pytest.mark.parametrize("value", HOSTILE)
def test_no_raw_markup_character_survives(value):
    out = escape_html(value)
    assert "<" not in out
    assert ">" not in out
    assert '"' not in out
    # a bare & only ever appears as the start of an entity
    assert "&" not in out.replace("&amp;", "").replace("&quot;", "").replace(
        "&lt;", "").replace("&gt;", "").replace("&#x27;", "")


def test_ampersand_becomes_an_entity():
    assert escape_html("Meyer & Partner") == "Meyer &amp; Partner"


def test_none_becomes_empty():
    assert escape_html(None) == ""


def test_quotes_are_escaped_for_attribute_use():
    # The signature puts a value inside href="…"; a raw quote would escape it.
    assert '"' not in escape_html('x" onmouseover="evil()')


def test_non_string_values_survive():
    assert escape_html(42) == "42"


# =============================================================================
# The message body was already escaped — guard it stays that way
# =============================================================================


def test_markdown_to_html_still_escapes_the_body():
    out = markdown_to_html("Müller <Holding> GmbH & Co.")
    assert "<Holding>" not in out
    assert "&lt;Holding&gt;" in out
    assert "&amp;" in out


# =============================================================================
# Signature rendering
# =============================================================================


_TEMPLATE = (
    '<table><tr><td><b>{sender_name}</b><br>{sender_company}<br>'
    '<a href="{sender_website}">{sender_website}</a><br>{sender_phone}</td>'
    '</tr></table>'
)


def _render(tmp_path, sender: dict) -> str:
    (tmp_path / "signature.html").write_text(_TEMPLATE, encoding="utf-8")
    builder = SignatureBuilder("irrelevant")
    builder._profile_dir = tmp_path
    return builder.build({"sender": sender})[0]


def test_an_ampersand_in_a_sender_field_is_escaped(tmp_path):
    html = _render(tmp_path, {"name": "Meyer & Partner", "company": "",
                              "website": "https://x.de", "phone": ""})
    assert "Meyer &amp; Partner" in html


def test_a_quote_cannot_break_out_of_the_href_attribute(tmp_path):
    html = _render(tmp_path, {"name": "A", "company": "B", "phone": "",
                              "website": 'https://x.de" onmouseover="evil()'})
    assert 'onmouseover="evil' not in html
    assert "&quot;" in html


def test_markup_in_a_sender_field_is_not_injected(tmp_path):
    html = _render(tmp_path, {"name": "<script>alert(1)</script>", "company": "B",
                              "website": "https://x.de", "phone": ""})
    assert "<script>" not in html
    assert "&lt;script&gt;" in html


def test_the_template_own_markup_is_untouched(tmp_path):
    html = _render(tmp_path, {"name": "Mara", "company": "MUSTER",
                              "website": "https://x.de", "phone": "+49"})
    assert html.startswith("<table>")
    assert '<a href="https://x.de">' in html


# =============================================================================
# Plain-text alternative
# =============================================================================


def _plain(tmp_path, template: str, sender: dict) -> str:
    (tmp_path / "signature.html").write_text(template, encoding="utf-8")
    builder = SignatureBuilder("irrelevant")
    builder._profile_dir = tmp_path
    return builder.build_text({"sender": sender})


def test_a_style_block_does_not_leak_into_the_plain_part(tmp_path):
    text = _plain(
        tmp_path,
        '<style>.sig{color:#333;font-size:11px}</style>'
        '<div class="sig">{sender_name}<br>{sender_company}</div>',
        {"name": "Mara", "company": "MUSTER"},
    )
    assert "color" not in text
    assert "{" not in text
    assert text == "Mara\nMUSTER"


def test_a_script_block_does_not_leak_into_the_plain_part(tmp_path):
    text = _plain(
        tmp_path,
        '<script>var a = 1;</script><div>{sender_name}</div>',
        {"name": "Mara"},
    )
    assert "var a" not in text
    assert text == "Mara"


def test_entities_are_decoded_in_the_plain_part(tmp_path):
    # Escaped for HTML, but the text/plain reader must see the real character.
    text = _plain(tmp_path, "<div>{sender_name}</div>", {"name": "Meyer & Partner"})
    assert text == "Meyer & Partner"

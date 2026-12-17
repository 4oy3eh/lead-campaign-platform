#!/usr/bin/env python3
"""Regression tests for outgoing MIME structure and encoding.

Covers the deliverability defects fixed on 2026-08-04: base64 bodies, a missing
Date header, hidden white tracking text, unescaped HTML in the body, a plain
part without the signature, and a needless multipart/mixed layer.
"""

import email.utils
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import pytest  # noqa: E402

from shared.smtp_sender import (  # noqa: E402
    build_body_node,
    html_document,
    markdown_to_html,
    text_part,
)
from shared.signature_builder import SignatureBuilder  # noqa: E402

PLAIN = "Sehr geehrte Frau Marciniak,\n\nGrüße aus Köln"
HTML = "<html><body>Sehr geehrte Frau Marciniak, Grüße</body></html>"


# ── Transfer encoding ────────────────────────────────────────────────────────


@pytest.mark.parametrize("subtype", ["plain", "html"])
def test_body_parts_are_quoted_printable_not_base64(subtype):
    """Base64 bodies score as MIME_BASE64_TEXT and hide the text from scanners."""
    part = text_part(PLAIN, subtype)
    assert part["Content-Transfer-Encoding"] == "quoted-printable"
    assert part.get_content_type() == f"text/{subtype}"


def test_quoted_printable_keeps_ascii_legible():
    """German text is nearly pure ASCII — only umlauts should be encoded."""
    raw = text_part(PLAIN, "plain").as_string()
    assert "Sehr geehrte Frau Marciniak," in raw
    assert "Gr=C3=BC=C3=9Fe" in raw  # ü and ß encoded, rest untouched


def test_payload_round_trips_to_the_original_text():
    part = text_part(PLAIN, "plain")
    assert part.get_payload(decode=True).decode("utf-8") == PLAIN


# ── Body node shape ──────────────────────────────────────────────────────────


def test_without_inline_images_body_is_plain_alternative():
    node = build_body_node(PLAIN, HTML, [])
    assert node.get_content_type() == "multipart/alternative"
    assert [p.get_content_type() for p in node.get_payload()] == [
        "text/plain",
        "text/html",
    ]


def test_inline_images_are_wrapped_in_related_with_type_param():
    from email.mime.image import MIMEImage

    image = MIMEImage(b"\x89PNG\r\n\x1a\n" + b"\x00" * 16, _subtype="png")
    image.add_header("Content-ID", "<sig_img_1>")

    node = build_body_node(PLAIN, HTML, [image])
    assert node.get_content_type() == "multipart/related"
    # RFC 2387 — the root part must be declared.
    assert node.get_param("type") == "multipart/alternative"
    assert node.get_payload(0).get_content_type() == "multipart/alternative"
    assert node.get_payload(1).get_content_type() == "image/png"


def test_plain_alternative_always_comes_before_html():
    """RFC 2046: least-preferred alternative first, or clients show the wrong one."""
    node = build_body_node(PLAIN, HTML, [])
    assert node.get_payload(0).get_content_type() == "text/plain"


# ── HTML escaping ────────────────────────────────────────────────────────────


def test_angle_brackets_in_body_are_escaped_not_swallowed():
    """'Müller <Holding> GmbH' must survive into the rendered HTML."""
    out = markdown_to_html("Müller <Holding> GmbH")
    assert "&lt;Holding&gt;" in out
    assert "<Holding>" not in out


def test_ampersand_is_escaped():
    assert markdown_to_html("Schmidt & Söhne") == "Schmidt &amp; Söhne"


def test_escaping_does_not_break_the_markup_tags():
    out = markdown_to_html("**fett**{br}{blue}blau{/blue}")
    assert "<strong>fett</strong>" in out
    assert "<br/>" in out
    assert 'style="color: blue;"' in out


# ── HTML document wrapper ────────────────────────────────────────────────────


def test_html_document_declares_the_charset():
    """Outlook before 2010 reads the document meta, not just the MIME headers."""
    doc = html_document("<p>Grüße</p>")
    assert 'http-equiv="Content-Type"' in doc
    assert "charset=UTF-8" in doc
    assert doc.startswith("<html><head>")


def test_html_document_keeps_the_shared_body_style():
    doc = html_document("x")
    assert 'font-family:Arial,sans-serif;font-size:14px;line-height:1.6;' in doc
    assert doc.endswith("</body></html>")


def test_html_document_does_not_touch_the_inner_markup():
    inner = '<div dir="ltr">Hallo &amp; Grüße<br/>Zeile</div>'
    assert inner in html_document(inner)


# ── Signature parity between the two alternatives ────────────────────────────


def test_signature_html_flattens_to_plain_text():
    html_block = (
        "<table><tr><td>"
        "<strong>Anton Musterberg</strong><br>"
        "<span>Solvaris GmbH</span><br>"
        '<a href="mailto:a@b.de">a@b.de</a>'
        "</td></tr></table>"
    )
    assert SignatureBuilder._html_to_text(html_block) == (
        "Anton Musterberg\nSolvaris GmbH\na@b.de"
    )


def test_template_indentation_does_not_become_blank_lines():
    """Source newlines are layout; only <br> and block ends make real breaks."""
    html_block = "<table>\n  <tr>\n    <td>\n      Name<br>\n      Firma\n    </td>\n  </tr>\n</table>"
    assert SignatureBuilder._html_to_text(html_block) == "Name\nFirma"


def test_comments_and_images_leave_no_text_residue():
    html_block = '<!-- doc header -->\n<img src="cid:sig_img_1" alt="Logo">Name'
    assert SignatureBuilder._html_to_text(html_block) == "Name"


def test_entities_are_unescaped():
    assert SignatureBuilder._html_to_text("<p>A&nbsp;&amp;&nbsp;B</p>") == "A & B"


# ── Date header ──────────────────────────────────────────────────────────────


def test_formatdate_output_is_rfc5322_parseable():
    """MISSING_DATE (+1.4) and INVALID_DATE both cost score."""
    value = email.utils.formatdate(localtime=True)
    parsed = email.utils.parsedate_to_datetime(value)
    assert parsed.tzinfo is not None


# ── From header encoding ─────────────────────────────────────────────────────


@pytest.mark.parametrize(
    "name",
    ["Anton Müsterberg", "Musterberg, Anton", "Anton Musterberg"],
)
def test_formataddr_keeps_the_address_parseable(name):
    """An f-string here loses the address to the encoded-word or splits on the comma."""
    from email.mime.multipart import MIMEMultipart

    msg = MIMEMultipart("alternative")
    msg["From"] = email.utils.formataddr((name, "a@example.de"))
    rendered = [
        line for line in msg.as_string().splitlines() if line.startswith("From:")
    ][0]
    assert email.utils.parseaddr(rendered[len("From: "):])[1] == "a@example.de"

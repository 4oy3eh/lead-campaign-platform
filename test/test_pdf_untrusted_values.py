"""Values of a firm in the PDF letters: printed as text, never read as markup.

ReportLab reads a paragraph as markup, where ``<a href>`` makes a link and
``<img src>`` opens a connection. Company names, managing directors and
addresses come from websites and directories, the AI paragraph from a model
that read a website. These tests prove that the app prints such values
literally; they say nothing about what a model writes. The formatting of the
letter templates keeps working. Firms are synthetic, and any connection fails
the test.
"""

from __future__ import annotations

import socket
from datetime import date
from types import SimpleNamespace

import pytest
from pypdf import PdfReader

from test import test_letter_diagnostics as letters
from workers.content_generator import ContentGenerator
from workers.pdf_generator import PDFConfig, PDFContentRenderer, PDFGenerator, generate_pdf_letters
from workers.template_engine import TemplateEngine, escape_pdf_markup

LINK = 'Muster <a href="https://evil.example/pay">GmbH</a>'
IMAGE = 'Muster <img src="https://evil.example/pixel.png" width="1" height="1"/> GmbH'

#: A profile with a letterhead and the standard address.txt.
profile = letters.profile

#: A letter that uses every tag of the template toolbar, and the firm's values.
LETTER = ("{right}{datum_schreiben_1}{/right}\n{anrede_line}\n\n"
          "**Für {firma}**\n\n{ki_url_text}\n\n{center}{blue}{terminlink}{/blue}{/center}\n"
          "{blank:0.5}\nErika Musterfrau{br}Muster Beratung")


@pytest.fixture(autouse=True)
def connections(monkeypatch: pytest.MonkeyPatch) -> list:
    """Record and refuse every connection."""
    opened: list = []

    def refuse(*args: object, **_kwargs: object) -> None:
        opened.append(args)
        raise OSError("no connection in this test")

    monkeypatch.setattr(socket, "getaddrinfo", refuse)
    monkeypatch.setattr(socket.socket, "connect", refuse)
    return opened


def _letters(tmp_path, template: str = LETTER, **company: object) -> str:
    """Both letters through the content generator, as their text with single spaces."""
    loader = SimpleNamespace(active_set="testprofile", get_template=lambda name, _set=None: (
        template if name.startswith("letter_") else ""))
    row = {"company_id": 1, "firma": "Muster GmbH", "ceo_gender": "Herr",
           "ceo_name": "Max Mustermann", "strasse": "Hauptstr. 1", "plz": "44137",
           "ort": "Dortmund", **company}
    generator = ContentGenerator(loader, settings={"terminlink": "https://termin.example/?a=1&copy=2"})
    content = generator.generate_all(row, campaign_dates={
        "letter_1_date": date(2026, 12, 1), "letter_2_date": date(2026, 12, 8)})
    paths = generate_pdf_letters({**row, **content}, str(tmp_path / "out"),
                                 profile_name="testprofile")
    return " ".join(_text(path) for path in paths)


def _text(path: str) -> str:
    pages = PdfReader(path).pages
    assert not any("/Annots" in page for page in pages), "a link was drawn"
    text = " ".join(page.extract_text() for page in pages).replace("\xad", "").replace("-\n", "")
    return " ".join(text.split())


@pytest.mark.parametrize("field", ["firma", "ort", "strasse", "ki_url_text"])
@pytest.mark.parametrize("value", [LINK, IMAGE], ids=["link", "image"])
def test_markup_in_a_value_prints_literally(profile, tmp_path, connections, field, value):
    text = _letters(tmp_path, **{field: value})
    tag = value[value.index("<"):value.index(" ", value.index("<"))]
    assert tag in text
    assert "evil.example" in text
    assert connections == []


def test_the_letters_a_campaign_renders_again_with_its_paragraph(connections):
    """``EmailWorker`` renders the templates with ``{ki_url_text}`` once more."""
    from workers.email_worker import EmailWorker

    worker = SimpleNamespace(ai_enabled=True, _load_ai_templates=lambda: {
        "letter_1": "{ki_url_text}", "email_1": "{ki_url_text}"})
    company = {"ki_url_text": LINK}
    EmailWorker._render_ai_templates(worker, company)
    assert company["letter_1_body"] == escape_pdf_markup(LINK)
    assert company["email_1_body"] == LINK  # escaped with the whole mail body


def test_the_letters_of_a_follow_up(profile, tmp_path, make_config, connections):
    """A follow-up renders its letters again; a stored paragraph with markup is dropped."""
    from workers.followup_email_builder import generate_followup_pdfs

    loader = SimpleNamespace(active_set="testprofile",
                             get_template=lambda _name: "Ein Brief.\n\n{ki_url_text}")
    company = {"firma": IMAGE, "strasse": "Hauptstr. 1", "plz": "44137", "ort": "Dortmund",
               "ki_text": LINK, "letter_date_1": "01.12.2026", "letter_date_2": "08.12.2026"}
    paths = generate_followup_pdfs(company, str(tmp_path / "out"), {"terminlink": "x"},
                                   make_config({}), loader)
    text = " ".join(_text(path) for path in paths)
    assert text.count("<img src=") == 2 and text.count("Ein Brief.") == 2
    assert "<a href=" not in text
    assert connections == []


def test_markup_in_the_directors_name_is_no_addressee(profile, tmp_path, connections):
    """Such a value is no name (``shared.person_name``): the neutral forms stand there."""
    text = _letters(tmp_path, ceo_name='Max <img src="https://evil.example/p.png"/> Muster')
    assert "evil.example" not in text
    assert "z. Hd. der Geschäftsführung" in text
    assert "Sehr geehrte Damen und Herren," in text
    assert connections == []


def test_markup_in_a_fitted_address_line_prints_literally(profile, connections):
    """The line itself is escaped, whatever the name check let through."""
    generator = PDFGenerator(PDFConfig(profile_name="testprofile"))
    story = generator._create_letter_story([LINK, IMAGE, "A & B GmbH"], "Text.", 400)
    assert [paragraph.getPlainText() for paragraph in story[:3]] == [LINK, IMAGE, "A & B GmbH"]
    assert connections == []


def test_an_ampersand_prints_once(profile, tmp_path):
    text = _letters(tmp_path, firma="Müller & Söhne GmbH", ort="Dortmund &amp; Umland",
                    ki_url_text="Sie fertigen Fenster & Türen.")
    assert text.count("Müller & Söhne GmbH") == 4  # address and letter text, two letters
    assert "Müller &amp;" not in text
    assert "Dortmund &amp; Umland" in text  # what the database holds
    assert "Fenster & Türen" in text
    assert "https://termin.example/?a=1&copy=2" in text


def test_template_tags_in_a_value_print_literally(profile, tmp_path):
    text = _letters(tmp_path, ki_url_text="Sie bauen {blank:999} und {right}Häuser{/right}.")
    assert "Sie bauen {blank:999} und {right}Häuser{/right}." in text


def _markup(template: str, context: dict) -> list[str]:
    """What ReportLab gets to read for a letter *template*."""
    story: list = []
    renderer = PDFContentRenderer(PDFConfig())
    renderer.config.enable_hyphenation = False
    body = TemplateEngine().render_template("letter_1", template, context)
    texts: list[str] = []

    class Recorder(list):
        def append(self, item: object) -> None:
            for cell in getattr(item, "_cellvalues", [[item]])[0]:
                cell = cell[0] if isinstance(cell, list) else cell
                if hasattr(cell, "text"):
                    texts.append(cell.text)
            super().append(item)

    renderer.render_text_to_story(body, Recorder(story), 400)
    return texts


def test_the_formatting_of_the_template_is_unchanged(profile):
    context = {"firma": "A & B GmbH", "anrede_line": "Sehr geehrte Damen und Herren,",
               "ki_url_text": "Ein Absatz.", "terminlink": "https://termin.example",
               "datum_schreiben_1": date(2026, 12, 1)}
    assert _markup(LETTER, context) == [
        "01.12.2026", "Sehr geehrte Damen und Herren,", "<b>Für A&#32;&amp; B GmbH</b>",
        "Ein Absatz.", '<font color="blue">https://termin.example</font>',
        "Erika Musterfrau<br/>Muster Beratung"]


def test_markup_the_template_author_wrote_still_works(profile):
    """A template is the user's own text: ReportLab tags in it are left alone."""
    template = 'Mehr unter <a href="https://muster.example">{firma}</a>, <u>unverbindlich</u>.'
    assert _markup(template, {"firma": "A & B"}) == [
        'Mehr unter <a href="https://muster.example">A&#32;&amp; B</a>, <u>unverbindlich</u>.']


def test_only_letters_are_escaped():
    """Mails escape their whole body (``markdown_to_html``), contact forms send plain text."""
    engine = TemplateEngine()
    context = {"firma": "A & B <GmbH>", "items": ["<x>"]}
    for name in ("email_1", "email_2", "contact_max"):
        assert engine.render_template(name, "{firma}", context) == "A & B <GmbH>"
    template = "{for item in items}{item}{endfor} {firma|upper}{if firma} <b>ja</b>{endif}"
    assert engine.render_template("letter_2", template, context) == (
        "&lt;x&gt; A&#32;&amp; B&#32;&lt;GMBH&gt; <b>ja</b>")


def test_the_escaped_text():
    assert escape_pdf_markup("a & <b> {c} „d“ 'e'") == (
        "a&#32;&amp;&#32;&lt;b&gt;&#32;&#123;c&#125; „d“ 'e'")

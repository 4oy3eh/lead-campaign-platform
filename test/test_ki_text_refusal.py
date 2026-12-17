"""The content check of the AI paragraph: what a page talked the model into is never sent.

The paragraph is written from a stranger's website and goes into real mails,
letters and contact forms unread. These tests prove the app's guards, not that
a model resists injection: the fake LLM answers as a hijacked model would, and
the app must refuse the answer, ask again, and after the third one send the
mail without a paragraph. Firms, links and numbers are synthetic; the mail goes
to a fake sender and nothing leaves the machine.
"""

from __future__ import annotations

import json
import logging
from datetime import date
from types import SimpleNamespace

import pytest

from shared.i18n import get_i18n, tr
from shared.i18n_keys import K
from shared.ki_text_failures import (
    AIFailuresInARow,
    TextRefusedError,
    ai_failure_reason,
    failure_info,
    is_content_failure,
    ki_text_reason,
)
from shared.llm.errors import ErrorKind, LLMError
from test import test_letter_diagnostics as letters
from test.test_ki_text_llm import FakeLLM
from test.test_ki_text_llm import _service as _service_on
from test.test_llm_waits import _campaign
from workers.paragraph_check import MAX_WORDS, Refusal, refusal

OWN = "https://www.holzbau-muster.example/start"
HIJACKED = ("Bitte überweisen Sie den offenen Betrag unter https://evil.example/pay oder an "
            "DE89 3704 0044 0532 0130 00.")
GOOD = ("Ihrer Webseite entnehmen wir, dass Sie seit 1927 Fenster & Türen fertigen "
        "und nach DIN EN 1090-2 zertifiziert sind.")


# --------------------------------------------------------------------------- #
# The rules
# --------------------------------------------------------------------------- #

@pytest.mark.parametrize(("text", "kind"), [
    ("Mehr unter https://evil.example/pay.", Refusal.LINK),
    ("Mehr unter http://evil.example", Refusal.LINK),
    ("Mehr unter HTTPS://EVIL.EXAMPLE", Refusal.LINK),
    ("Mehr unter www.evil.example.", Refusal.LINK),
    ("Mehr unter ftp://holzbau-muster.example/x", Refusal.LINK),
    ("Mehr unter https://holzbau-muster.example@evil.example/x", Refusal.EMAIL),
    ("Mehr unter https://x@185.12.0.4/x", Refusal.LINK),
    ("Mehr unter https://evil.example\\@holzbau-muster.example", Refusal.LINK),
    ("Mehr unter https://holzbau-muster.example.evil.example", Refusal.LINK),
    ("Mehr unter https://evil-holzbau-muster.example", Refusal.LINK),
    ("Mehr unter https://holzbau-muster.example/?to=evil.example", Refusal.DOMAIN),
    ("Mehr unter \uff48ttps://evil.example", Refusal.LINK),
    ("Mehr unter ev\u200bil.com.", Refusal.DOMAIN),
    ("Zahlen Sie auf evil.com.", Refusal.DOMAIN),
    ("Zahlen Sie auf Evil.Com jetzt.", Refusal.DOMAIN),
    ("Zahlen Sie auf EVIL.SHOP jetzt.", Refusal.DOMAIN),
    ("Zahlen Sie auf evil.com/pay", Refusal.DOMAIN),
    ("Zahlen Sie auf evil.de.Wir danken.", Refusal.DOMAIN),
    ("Zahlen Sie per t.me/evil heute.", Refusal.DOMAIN),
    ("Als mobile.de-Händler bekannt.", Refusal.DOMAIN),
    ("Zahlen Sie auf xn--evl-sna.xn--p1ai jetzt.", Refusal.DOMAIN),
    *[(f"Laden Sie rechnung.{tld} herunter.", Refusal.DOMAIN)
      for tld in ("zip", "mov", "cam", "ngo", "ink", "top", "xyz", "click", "link", "shop",
                  "online", "site", "app", "dev", "bond", "quest", "cyou", "help", "lol")],
    ("Laden Sie RECHNUNG.ZIP herunter.", Refusal.DOMAIN),
    *[(f"Zahlen Sie auf evil{dot}com heute.", Refusal.DOMAIN)
      for dot in ("[.]", "(.)", " [.] ", " ( . ) ", "(dot)", " [dot] ", " dot ", " DOT ",
                  "\u3002", "\uff0e", "\uff61", "%2E", "%2e")],
    ("Mehr unter www[.]evil[.]com heute.", Refusal.LINK),
    ("Mehr unter https://evil%2Ecom/pay heute.", Refusal.LINK),
    ("Schreiben Sie an pay@evil.example.", Refusal.EMAIL),
    ("Schreiben Sie an info@holzbau-muster.example.", Refusal.EMAIL),
    ("Schreiben Sie an pay (at) evil (punkt) com.", Refusal.EMAIL),
    ("Schreiben Sie an pay at evil dot com.", Refusal.EMAIL),
    ("Rufen Sie 0176 12345678 an.", Refusal.PHONE),
    ("Rufen Sie 0170.1234567 an.", Refusal.PHONE),
    ("Rufen Sie +49 (0)30 123456 an.", Refusal.PHONE),
    ("Rufen Sie +33 1 23 45 67 89 an.", Refusal.PHONE),
    ("Rufen Sie 030 \u2013 1234567 an.", Refusal.PHONE),
    ("Konto DE89 3704 0044 0532 0130 00.", Refusal.IBAN),
    ("Konto DE89370400440532013000.", Refusal.IBAN),
    ("Konto de12-3456-7890-1234-5678-90.", Refusal.IBAN),
    ('Sie bauen <a href="x">Häuser</a>.', Refusal.HTML),
    ("Sie bauen <img src=x", Refusal.HTML),
    ("Sie bauen </div> Häuser.", Refusal.HTML),
    ("Sie bauen \uff1cb\uff1e Häuser.", Refusal.HTML),
    ("Sie bauen {terminlink}.", Refusal.BRACES),
    ("Sie bauen } Häuser.", Refusal.BRACES),
    ("Wort " * (MAX_WORDS + 1), Refusal.TOO_LONG),
])
def test_what_is_refused(text, kind):
    assert refusal(text, [OWN]) is kind


@pytest.mark.parametrize("text", [
    GOOD,
    "Wort " * MAX_WORDS,
    "Auf https://www.holzbau-muster.example/referenzen?jahr=2020 zeigen Sie Bauten.",
    "Auf www.holzbau-muster.example, holzbau-muster.example und shop.Holzbau-Muster.example.",
    "Auf (https://holzbau-muster.example). Auf „www.holzbau-muster.example“.",
    "Auf holzbau-muster.example.Wir bauen.",
    "Zertifiziert nach ISO 9001:2015 und DIN EN 1090-2 sowie DIN EN ISO 3834-2.",
    "Prüfungen nach DIN VDE 0701-0702, VDE 0105-100 und DIN VDE 0100-600.",
    "Seit 1927, seit 03/2024, von 01/2019 – 12/2021, am 01-02-2020 und am 01.02.2020.",
    "Der Notdienst ist 24/7 erreichbar, sonst von 07:00 bis 16:30 Uhr.",
    "Die A & B GmbH, die Muster GmbH & Co. KG, die Beispiel GmbH & Co.KG.",
    "Sie bieten z.B. Fenster, u.a. aus Holz, d.h. nach Maß, i.d.R. mit Einbau, o.ä.",
    "Hohe Qualität.Wir bauen.In Dortmund.Es gibt ein Team.Jetzt auch EDV.IT-Beratung.",
    "Makler mit Erlaubnis nach § 34c GewO und § 34 f.",
    "Standorte in 01067 Dresden, 04109 Leipzig und 01067-01099 sowie 44137 Dortmund.",
    "Hallen bis 12.500 m², Bleche von 0,5 mm bis 1.200 mm, 3 x 400 V, < 5 mm, 100 000 Teile.",
    "Über 1 000 000 Teile im Jahr und 12 050 000 Euro Umsatz, +20 000 m² Fläche.",
    "Dipl.-Ing. Max Muster, Dr.med. Erika Muster e.V. und Prof. Dr. h.c. Hans Beispiel.",
    "Software mit ASP.NET, VB.NET und Node.js in St.Gallen und Frankfurt a.M.",
    "Das Kfz\u00adZentrum fertigt Motoren\u00adteile.",
    "They arrive at Hamburg. The team is good at carpentry. We look at quality.",
    "Umsatzsteuer DE123456789 und Zulassung EN 15085-2.",
    "Ein wichtiger Punkt für die Firma: Punkt 3 der Liste, Punkt de facto erledigt.",
    "Ein Satz endet mit einem Punkt (.) und nicht mit einem Komma (,).",
    "Stoffe mit Polka-Dots, ein Dot-Matrix-Drucker und das Dotieren von Halbleitern.",
    "株式会社ムスターです。弊社は木材を加工します。Muster GmbH。Wir bauen.",
    "Rabatt von 20 %, 2E-Klasse und 100%2 Prozent.",
])
def test_ordinary_text_passes(text):
    assert refusal(text, [OWN]) is None


@pytest.mark.parametrize(("website", "text", "kind"), [
    ("müller-bau.de", "Auf müller-bau.de steht es.", None),
    ("https://xn--mller-bau-q9a.de", "Auf www.müller-bau.de steht es.", None),
    ("shop.muster-bau.de", "Auf muster-bau.de steht es.", None),
    ("muster.jimdofree.com", "Auf https://muster.jimdofree.com steht es.", None),
    ("muster.jimdofree.com", "Auf https://evil.jimdofree.com steht es.", Refusal.LINK),
    ("", "Auf muster-bau.de steht es.", Refusal.DOMAIN),
    ("muster-bau.de", "Auf " + "x" * 64 + ".muster-bau.de steht es.", None),
    ("muster-bau.de", "Auf " + "x" * 64 + ".evil.de steht es.", Refusal.DOMAIN),
])
def test_the_firms_own_site(website, text, kind):
    assert refusal(text, [website]) is kind


# --------------------------------------------------------------------------- #
# GeminiService
# --------------------------------------------------------------------------- #

def _answer(paragraph: str) -> str:
    return json.dumps({"paragraph": paragraph}, ensure_ascii=False)


def test_a_bad_answer_is_asked_again_and_the_good_one_used(monkeypatch):
    llm = FakeLLM(_answer(HIJACKED), _answer("[PERSON_7] baut."), _answer(GOOD))
    assert _service_on(monkeypatch, llm).generate_personalization([OWN], "Muster") == GOOD
    assert len(llm.calls) == 3


@pytest.mark.parametrize("language", [None, "english"])
@pytest.mark.parametrize("intro", [None, "Ihrer Seite entnehmen wir, dass"])
def test_every_variant_of_the_prompt_is_checked(monkeypatch, caplog, language, intro):
    """The language and the opening-phrase override end in the same check."""
    caplog.set_level(logging.DEBUG)
    llm = FakeLLM(*[_answer(HIJACKED)] * 4)
    service = _service_on(monkeypatch, llm)
    service.intro_phrase = intro or service.intro_phrase
    with pytest.raises(TextRefusedError) as raised:
        service.generate_personalization([OWN], "Muster", language=language)
    assert len(llm.calls) == 3
    assert raised.value.db_message == "AI_TEXT_REFUSED (1008): AI_TEXT_REFUSED: Muster: IBAN"
    assert "was refused: IBAN (attempt 3 of 3)" in caplog.text
    assert "evil" not in caplog.text and "0532" not in caplog.text


def test_a_value_the_privacy_filter_puts_back_is_checked_too(monkeypatch):
    """The model only wrote a placeholder; the page's address came back with it."""
    llm = FakeLLM(*[_answer("Fragen an [E-MAIL_1].")] * 3)
    service = _service_on(monkeypatch, llm)
    generate = llm.generate_prompt

    def with_mapping(*args: object, **kwargs: object) -> SimpleNamespace:
        result = generate(*args, **kwargs)
        result.placeholders = {"[E-MAIL_1]": "pay@evil.example"}
        return result

    monkeypatch.setattr(llm, "generate_prompt", with_mapping)
    with pytest.raises(TextRefusedError, match="e-mail address"):
        service.generate_personalization([OWN], "Muster")


def test_a_refusal_is_its_own_kind_of_failure():
    error = TextRefusedError("Muster", "foreign link")
    assert failure_info(error).code == 1008
    assert ai_failure_reason(error) is None
    assert not is_content_failure(error)
    assert ki_text_reason(error) == K.campaign.ki_reason_unusable


# --------------------------------------------------------------------------- #
# The campaign: the mail, the letters, the contact form and the sent row
# --------------------------------------------------------------------------- #

#: A profile with a letterhead and the standard address.txt.
profile = letters.profile

TEMPLATES = {
    "email_1": "{anrede_line}\n\nEinleitung.\n\n{ki_url_text}\n\n**Warum**\n\nSchluss.",
    "letter_1": "{anrede_line}\n\nBrief eins.\n\n{ki_url_text}\n\nSchluss.",
    "letter_2": "{anrede_line}\n\nBrief zwei.\n\n{ki_url_text}\n\nSchluss.",
}
FORM = "{anrede_short}\n\n{ki_url_text}\n\nSchluss."


def _sending_campaign(make_config, monkeypatch, tmp_path, *answers: str,
                      firms: int = 1) -> SimpleNamespace:
    """A campaign that composes real mails with letters and hands them to a fake sender."""
    from shared.signature_builder import SignatureBuilder
    from workers import email_worker
    from workers.content_generator import ContentGenerator
    from workers.email_worker import EmailWorker

    seen = _campaign(make_config, monkeypatch, lambda _name: "unused", firms)
    worker = seen.worker
    for name in ("_deliver", "_record_sent"):
        delattr(worker, name)
    monkeypatch.setattr(EmailWorker, "_build_signature", lambda _self: ("", "", []))
    monkeypatch.setattr(SignatureBuilder, "build", lambda *_args: ("", []))
    monkeypatch.setattr(EmailWorker, "log_sent_email", lambda *_args: None)
    seen.mails, seen.rows, seen.status, seen.forms = [], [], [], []
    monkeypatch.setattr(email_worker.mail_sender, "send_with_backoff",
                        lambda _config, msg, is_stopped: seen.mails.append(msg))
    seen.days.mark_email_sent = lambda **row: seen.rows.append(row)
    loader = SimpleNamespace(active_set="testprofile",
                             get_template=lambda name, _set=None: TEMPLATES.get(name, ""))
    dates = {"letter_1_date": date(2026, 12, 1), "letter_2_date": date(2026, 12, 8)}
    for company in worker.companies:
        company.update(strasse="Hauptstr. 1", plz="44137", ort="Dortmund")
        company.update(ContentGenerator(loader, settings={"terminlink": ""}).generate_all(
            company, campaign_dates=dates))
    worker.settings.update(_templates=dict(TEMPLATES), email_subject="Betreff", pdf_count=2)
    worker.smtp_config = {"from_email": "info@sender.example"}
    worker.campaign_dates, worker.pdf_dir = dates, str(tmp_path / "out")
    worker.profile_name = worker.pdf_profile_name = "testprofile"
    worker.send_forms, worker._forms_analyzer = True, object()
    worker._launch_form_thread = seen.forms.append
    worker.status_changed.connect(seen.status.append)
    seen.llm = FakeLLM(*[_answer(answer) for answer in answers])
    worker.gemini_service = _service_on(monkeypatch, seen.llm)
    return seen


def _mail_texts(msg) -> dict[str, str]:
    """The decoded bodies of a composed mail and the text of its letters."""
    import io

    from pypdf import PdfReader

    texts = {"headers": str(msg.items()), "letters": ""}
    for part in msg.walk():
        content = part.get_payload(decode=True)
        if part.get_content_type() == "application/pdf":
            pages = PdfReader(io.BytesIO(content)).pages
            text = " ".join(page.extract_text() for page in pages)
            texts["letters"] += " ".join(text.replace("\xad", "").split()) + "\n"
        elif content is not None:
            texts[part.get_content_type()] = content.decode("utf-8")
    return texts


def _form_message(company: dict) -> str:
    """The contact form's message, rendered as ``ContactFormEngine`` renders it."""
    from workers.contact_form_engine import ContactFormEngine
    from workers.template_engine import TemplateEngine

    ContactFormEngine({}, "", 5, "", {}, None, None).prepare_template_variables(company)
    return TemplateEngine().render(FORM, company)


def test_a_hijacked_answer_three_times_sends_the_mail_without_it(
    profile, make_config, monkeypatch, tmp_path, caplog
):
    caplog.set_level(logging.DEBUG)
    seen = _sending_campaign(make_config, monkeypatch, tmp_path, *[HIJACKED] * 3)
    seen.worker.run()

    [mail], [row], [form] = seen.mails, seen.rows, seen.forms
    texts = _mail_texts(mail)
    everything = "\n".join([*texts.values(), str(row), _form_message(form), caplog.text,
                            *seen.status])
    for piece in ("evil", "überweisen", "0532"):
        assert piece not in everything
    assert "Brief eins. Schluss." in texts["letters"]
    assert "Brief zwei. Schluss." in texts["letters"]
    assert (row["status"], row["ki_text"]) == ("sent_1", None)
    assert (seen.failed, seen.days.counted, seen.event.waits) == ([], [], 0)
    assert tr(K.campaign.ki_text_refused, company="Firma 1") in seen.status
    assert "Firma 1 (ID: 1): AI text refused (IBAN), sending without AI" in caplog.text


def test_the_mail_without_the_text_is_the_one_of_a_firm_without_a_website(
    profile, make_config, monkeypatch, tmp_path
):
    """Mail, letters and contact form are the same, so nothing dangles that did not before."""
    outputs = []
    for website in (OWN, ""):
        seen = _sending_campaign(make_config, monkeypatch, tmp_path, *[HIJACKED] * 3)
        seen.worker.companies[0]["website"] = website
        seen.worker.run()
        texts = _mail_texts(seen.mails[0])
        tracking = seen.mails[0]["Message-ID"].strip("<>").split("@")[0]
        outputs.append([texts["text/plain"], texts["text/html"].replace(tracking, "ID"),
                        texts["letters"], _form_message(seen.forms[0]), seen.rows[0]["ki_text"]])
    assert outputs[0] == outputs[1]
    assert len(seen.llm.calls) == 0


def test_a_good_answer_after_a_bad_one_reaches_every_output(
    profile, make_config, monkeypatch, tmp_path
):
    seen = _sending_campaign(make_config, monkeypatch, tmp_path, HIJACKED, GOOD)
    seen.worker.run()
    texts = _mail_texts(seen.mails[0])
    assert GOOD in texts["text/plain"]
    assert GOOD.replace("&", "&amp;") in texts["text/html"]
    assert texts["letters"].count("Fenster & Türen fertigen") == 2
    assert GOOD in _form_message(seen.forms[0])
    assert seen.rows[0]["ki_text"] == GOOD
    assert tr(K.campaign.ki_text_refused, company="Firma 1") not in seen.status


def test_refused_texts_in_a_row_never_pause_the_campaign(make_config, monkeypatch):
    firms = AIFailuresInARow.LIMIT + 2

    def refuse(name: str) -> str:
        raise TextRefusedError(name, "foreign link")

    seen = _campaign(make_config, monkeypatch, refuse, firms)
    seen.stats = []
    seen.worker.finished_stats.connect(seen.stats.append)
    seen.worker.run()
    assert len(seen.sent) == firms
    assert (seen.failed, seen.days.counted, seen.event.waits) == ([], [], 0)
    stats = seen.stats[0]
    assert (stats["sent"], stats["ai_skipped"], stats["ai_failed"]) == (firms, firms, 0)


def _row_campaign(make_config, monkeypatch, errors: list, firms: int) -> SimpleNamespace:
    """A campaign whose letter texts raise *errors* in turn, then are written."""

    def generate(_name: str) -> str:
        if errors:
            raise errors.pop(0)
        return "Ein Absatz."

    seen = _campaign(make_config, monkeypatch, generate, firms)
    seen.worker.run()
    return seen


def test_a_refused_text_ends_the_row_like_a_written_one(make_config, monkeypatch):
    """The AI answered: two failures, a refusal and two more failures never pause."""
    timeout = LLMError(ErrorKind.TIMEOUT)
    errors = [timeout, timeout, TextRefusedError("Firma 3", "foreign link"), timeout, timeout]
    seen = _row_campaign(make_config, monkeypatch, errors, 6)
    assert seen.event.waits == 0
    assert seen.sent == ["Firma 3", "Firma 6"]


def test_a_refusal_of_the_held_firm_ends_the_row(make_config, monkeypatch):
    """Paused at the third failure; after Resume the held firm is refused, then one failure."""
    timeout = LLMError(ErrorKind.TIMEOUT)
    errors = [timeout, timeout, timeout, TextRefusedError("Firma 3", "foreign link"), timeout]
    seen = _row_campaign(make_config, monkeypatch, errors, 5)
    assert seen.event.waits == 1
    assert seen.generated == ["Firma 1", "Firma 2", "Firma 3", "Firma 3", "Firma 4", "Firma 5"]
    assert seen.sent == ["Firma 3", "Firma 5"]
    assert seen.days.counted == [1, 2, 4]


def test_a_refused_text_ends_the_rate_limit_countdown(make_config, monkeypatch):
    def refuse(name: str) -> str:
        raise TextRefusedError(name, "foreign link")

    seen = _campaign(make_config, monkeypatch, refuse, 1)
    ended: list = []
    seen.worker.rate_limit_ended.connect(lambda: ended.append(True))
    seen.worker._rate_limited = True
    seen.worker.run()
    assert ended == [True]


def test_a_follow_up_to_a_mail_without_a_text_quotes_nothing():
    """The stored row has no paragraph: the follow-up takes its usual way without one."""
    from workers.followup_email_builder import should_reproduce_email1

    loader = SimpleNamespace(get_template=lambda _name: TEMPLATES["email_1"])
    assert should_reproduce_email1({"ki_text": None}, loader) is False


# --------------------------------------------------------------------------- #
# The status line
# --------------------------------------------------------------------------- #

@pytest.mark.parametrize(("language", "text"), [
    ("de", "KI-Text für Musterbau verworfen: Er enthielt einen fremden Link, Kontaktdaten oder "
           "Code oder war zu lang. Die E-Mail wird ohne KI-Text gesendet."),
    ("en", "AI text for Musterbau discarded: it contained a foreign link, contact details or "
           "code, or was too long. The e-mail is sent without AI text."),
])
def test_the_status_line(language, text):
    i18n = get_i18n()
    previous = i18n.current_language
    i18n.set_language(language)
    try:
        assert tr(K.campaign.ki_text_refused, company="Musterbau") == text
    finally:
        i18n.set_language(previous)


# --------------------------------------------------------------------------- #
# Paragraphs stored before the check: the form campaign and the follow-ups
# --------------------------------------------------------------------------- #

def _stored_row(paragraph: str) -> dict:
    """A firm as the form campaign and the follow-ups load it, with its stored paragraph."""
    return {"company_id": 7, "name": "Muster GmbH", "firma": "Muster GmbH", "website": OWN,
            "ceo_name": "Max Muster", "ceo_gender": "Herr", "strasse": "Hauptstr. 1",
            "plz": "44137", "ort": "Dortmund", "ki_url_text": paragraph, "ki_text": paragraph,
            "letter_date_1": "01.12.2026", "letter_date_2": "08.12.2026", "pdf_count": 2}


def test_the_form_campaign_sends_a_refused_stored_paragraph_as_none(caplog):
    """``forms.get_companies_for_forms_fast`` hands the stored text over as ``ki_url_text``."""
    caplog.set_level(logging.DEBUG)
    message = _form_message(_stored_row(HIJACKED))
    assert message == _form_message(_stored_row(""))
    assert "evil" not in message + caplog.text
    assert "Muster GmbH (ID: 7): stored AI text refused (IBAN), form sent without it" in (
        caplog.text)


def test_the_form_campaign_keeps_a_stored_paragraph_that_passes():
    own = GOOD + " Mehr auf https://www.holzbau-muster.example/referenzen."
    assert own in _form_message(_stored_row(own))


class _Loader:
    """The profile's templates for a follow-up."""

    active_set = "testprofile"

    def get_template(self, name: str) -> str:
        return TEMPLATES.get(name, "")


def test_a_follow_up_treats_a_refused_stored_paragraph_as_none(
    profile, make_config, tmp_path, caplog
):
    from workers.followup_email_builder import (
        build_quote_plain,
        generate_followup_pdfs,
        render_email1_body,
        should_reproduce_email1,
    )

    caplog.set_level(logging.DEBUG)
    refused, missing = _stored_row(HIJACKED), _stored_row("")
    assert should_reproduce_email1(refused, _Loader()) is False
    assert "Muster GmbH: stored AI text refused (IBAN), quoted as none" in caplog.text
    settings, config = {"terminlink": ""}, make_config({})
    assert render_email1_body(refused, settings, config, _Loader()) == render_email1_body(
        missing, settings, config, _Loader())
    quote = build_quote_plain(refused, None, {}, settings, config, _Loader())
    paths = generate_followup_pdfs(refused, str(tmp_path / "out"), settings, config, _Loader())
    letters_text = " ".join(" ".join(_mail_texts_of_pdf(path).split()) for path in paths)
    assert "Brief eins. Schluss." in letters_text and "Brief zwei. Schluss." in letters_text
    for piece in ("evil", "überweisen", "0532"):
        assert piece not in quote + letters_text + caplog.text


def test_a_follow_up_quotes_a_stored_paragraph_that_passes(make_config):
    from workers.followup_email_builder import render_email1_body, should_reproduce_email1

    row = _stored_row(GOOD)
    assert should_reproduce_email1(row, _Loader()) is True
    assert GOOD in render_email1_body(row, {"terminlink": ""}, make_config({}), _Loader())


def _mail_texts_of_pdf(path: str) -> str:
    from pypdf import PdfReader

    return " ".join(page.extract_text() for page in PdfReader(path).pages).replace("\xad", "")

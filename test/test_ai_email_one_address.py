"""An e-mail address the AI read off a page is stored and used as exactly one address.

The impressum answer comes from a stranger's website, and a page can steer
it: ``"info@firma.example, x@victim.example"`` would be stored as one value
and become two recipients in the ``To:`` header. These tests prove the app's
guards, not that a model resists injection: the fake answers are what a
hijacked model could return, and the app must keep the first well-formed
address and nothing else. Addresses are synthetic; nothing is sent.
"""

from __future__ import annotations

from email.mime.multipart import MIMEMultipart

import pytest

from enrichment.result_mapping import impressum_to_result
from shared.email_leads import first_address
from shared.smtp_sender import envelope_recipients
from workers.email_worker import EmailWorker


@pytest.mark.parametrize(("answer", "expected"), [
    ("info@firma.example", "info@firma.example"),
    ("info@firma.example, x@victim.example", "info@firma.example"),
    ("info@firma.example; x@victim.example", "info@firma.example"),
    ("info@firma.example x@victim.example", "info@firma.example"),
    ("info@firma.example\nx@victim.example", "info@firma.example"),
    ("Muster GmbH <info@firma.example>, <x@victim.example>", "info@firma.example"),
    ("mailto:info@firma.example", "info@firma.example"),
    ("info@firma.example.", "info@firma.example"),
    ("kontakt@müller-bau.example", "kontakt@müller-bau.example"),
    ("kontakt@MÜLLER-BAU.example", "kontakt@MÜLLER-BAU.example"),
    ("kontakt@xn--mller-bau-q9a.example", "kontakt@xn--mller-bau-q9a.example"),
    ("anna.muster@gmx.de", "anna.muster@gmx.de"),
    ("info.muster@t-online.de", "info.muster@t-online.de"),
    ("E-Mail: info@firma.example", "info@firma.example"),
    ("info(at)firma.example, x@victim.example", "x@victim.example"),
])
def test_the_first_well_formed_address_is_kept(answer, expected):
    assert first_address(answer) == expected


@pytest.mark.parametrize("answer", [
    "", None, 42, "keine Angabe", "info@", "@firma.example", "info@firma",
    "info@firma.example/x@victim.example", "info@@firma.example", "bild@2x.png",
    "info@-firma.example", "info@firma_x.example", "info@firma.e1",
    "a" * 250 + "@firma.example",
])
def test_no_well_formed_address_gives_none(answer):
    assert first_address(answer) == ""


# --------------------------------------------------------------------------- #
# The invariant: a single well-formed address comes back exactly as it is
# --------------------------------------------------------------------------- #

SINGLE = ["info@firma.example", "Info@Firma.example", "anna.muster@firma.example",
          "anna+news@firma.example", "o'brien@firma.example", "O'Brien@firma.example",
          "first-last@firma-bau.example", "info2024@firma2024.example", "a_b@firma.example",
          "müller@firma.example", "jörg.weiß@müller-bau.example", "ÖZTÜRK@firma.example",
          "kontakt@xn--mller-bau-q9a.example", "x{y}|z~@firma.example",
          "info@sub.firma.co.uk", "info.muster@t-online.de"]


@pytest.mark.parametrize("address", SINGLE)
@pytest.mark.parametrize("written", ["{}", "  {}  ", "mailto:{}", "<{}>", "Firma GmbH <{}>",
                                     '"Muster, Hans" <{}>', "'{}'", "{}."])
def test_a_single_address_comes_back_exactly(address, written):
    assert first_address(written.format(address)) == address


def _addresses_in_the_tests() -> list[str]:
    """Every address the test data holds that the import's validator accepts."""
    from pathlib import Path

    from shared.email_leads import _EMAIL_RE, is_valid_email

    found = set()
    for path in Path(__file__).parent.rglob("*.py"):
        for match in _EMAIL_RE.finditer(path.read_text(encoding="utf-8", errors="replace")):
            address = match.group(0).strip(".'`")
            # A top-level domain is letters: "firma.e1" and "185.12.0.4" name no mailbox.
            if is_valid_email(address.lower()) and address.rsplit(".", 1)[-1].isalpha():
                found.add(address)
    return sorted(found)


def test_no_address_of_the_test_data_is_changed_or_refused():
    addresses = _addresses_in_the_tests()
    assert len(addresses) > 200
    assert [a for a in addresses if first_address(a) != a] == []


def _stored_email(answer: object) -> tuple[dict, dict]:
    return impressum_to_result({"found": False, "email": answer}, 0.7)


def test_a_list_answer_stores_one_address():
    result, flags = _stored_email("Info@Firma.example, x@victim.example")
    assert result["email"] == "info@firma.example"
    assert flags["email_found"] is True


@pytest.mark.parametrize("answer", ["kontakt@müller-bau.example", "anna.muster@gmx.de"])
def test_umlaut_and_freemail_addresses_are_stored(answer):
    result, flags = _stored_email(answer)
    assert (result["email"], flags["email_found"]) == (answer, True)


@pytest.mark.parametrize("answer", ["x@", "kein Eintrag @ Seite", "info@firma", ["a@b.example"]])
def test_an_answer_without_an_address_stores_none(answer):
    result, flags = _stored_email(answer)
    assert "email" not in result and flags["email_found"] is False


# --------------------------------------------------------------------------- #
# The sending side: a row stored before this check
# --------------------------------------------------------------------------- #

def _compose(stored: str, test_mode: bool = False) -> dict:
    """Run compose_email with every step but the recipient stubbed out."""
    seen: dict = {}

    def build(_company, recipient, original, *_rest):
        seen["recipient"], seen["original"] = recipient, original
        msg = MIMEMultipart()
        msg["To"] = recipient
        seen["envelope"] = envelope_recipients(msg)
        return msg

    stub = type("Stub", (), dict(
        test_mode=test_mode, test_email="test@sender.example",
        settings={"email_subject": "s"},
        _get_letter_date_strings=lambda _self: ("02.11.2026", "16.11.2026"),
        _build_greeting=lambda _self, _company: None,
        _render_ai_templates=lambda _self, _company: None,
        _pdf_count=lambda _self: 0,
        _verify_body_is_sendable=lambda _self, *_a: None,
        _generate_pdfs=lambda _self, *_a: [],
        _build_mime=lambda _self, *args: build(*args),
    ))()
    company = {"email": stored, "email_1_body": "Text", "firma": "Firma", "company_id": 1}
    seen["outgoing"] = EmailWorker.compose_email(stub, company)
    return seen


def test_a_stored_list_mails_only_its_first_address():
    seen = _compose("info@firma.example, x@victim.example")
    assert seen["recipient"] == "info@firma.example"
    assert seen["envelope"] == ["info@firma.example"]
    assert seen["outgoing"].recipient_email == "info@firma.example"


def test_test_mode_still_mails_the_test_address():
    seen = _compose("info@firma.example, x@victim.example", test_mode=True)
    assert seen["envelope"] == ["test@sender.example"]
    assert seen["original"] == "info@firma.example"


def test_a_stored_value_without_an_address_is_not_mailed():
    with pytest.raises(ValueError, match="No email address"):
        _compose("info(at)firma.example")


# --------------------------------------------------------------------------- #
# One address per firm through the whole e-mail campaign
# --------------------------------------------------------------------------- #

def _listed_campaign(make_config, monkeypatch, tmp_path, accepts: bool) -> tuple:
    """A one-firm campaign whose stored e-mail is a list; the DNS check answers *accepts*."""
    from functools import partial
    from types import SimpleNamespace

    from test.test_email_worker_edges import _Run
    from workers import email_worker

    run = _Run(make_config, monkeypatch, tmp_path, firms=1)
    run.companies[0]["email"] = "info@firma1.example, x@victim.example"
    asked: list[str] = []
    monkeypatch.setattr(email_worker.mail_domain, "domain_accepts_mail",
                        lambda address: asked.append(address) or accepts)
    rows: list[dict] = []
    run.shared_db.sending = SimpleNamespace(mark_email_sent=lambda **row: rows.append(row))
    run.worker._skip_dead_domain = partial(EmailWorker._skip_dead_domain, run.worker)
    run.worker._save_failed = partial(EmailWorker._save_failed, run.worker)
    run.go()
    return run, asked, rows


def test_the_dead_domain_check_and_the_failed_row_name_the_first_address(
        make_config, monkeypatch, tmp_path):
    _run, asked, rows = _listed_campaign(make_config, monkeypatch, tmp_path, accepts=False)
    assert asked == ["info@firma1.example"]
    assert [row["recipient_email"] for row in rows] == ["info@firma1.example"]


def test_the_mail_and_its_record_name_the_first_address(make_config, monkeypatch, tmp_path):
    run, asked, _rows = _listed_campaign(make_config, monkeypatch, tmp_path, accepts=True)
    assert asked == ["info@firma1.example"]
    [(delivered, _bcc)] = run.calls["deliver"]
    [(recorded, _outgoing)] = run.calls["record"]
    assert recorded["email"] == "info@firma1.example"
    assert run.worker._outgoing_stand_in(recorded).recipient_email == "info@firma1.example"

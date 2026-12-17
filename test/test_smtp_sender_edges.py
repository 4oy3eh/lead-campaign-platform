"""Edges of shared.smtp_sender that mutation testing found unchecked.

See docs/mutation_2026-12.md. Every address is synthetic (``.example``).
"""

from __future__ import annotations

import smtplib
from email.mime.multipart import MIMEMultipart
from email.mime.text import MIMEText

import pytest

from shared import smtp_sender
from shared.smtp_sender import (
    build_body_node,
    envelope_recipients,
    flatten_for_wire,
    html_document,
    intended_recipients,
    markdown_to_html,
    normalize_bcc,
    verify_sender,
)

CONFIG = {"smtp_host": "mail.sender.example", "smtp_user": "login@sender.example",
          "smtp_password": "pw"}


# ============================================================================
# Addresses
# ============================================================================


@pytest.mark.parametrize("value, expected", [
    (["", "a@x.example"], ["a@x.example"]),
    ("nobody, a@x.example", ["a@x.example"]),
    ("a@x.example, A@x.example, b@x.example", ["a@x.example", "b@x.example"]),
    ("<Xena@x.example>", ["Xena@x.example"]),
], ids=["empty entry", "no address", "repeated", "angle brackets"])
def test_one_unusable_bcc_entry_does_not_drop_the_rest(value, expected):
    assert normalize_bcc(value) == expected


def test_an_empty_header_does_not_hide_the_next_one():
    msg = MIMEMultipart()
    msg["To"] = "undisclosed-recipients:;"
    msg["To"] = "a@x.example"
    assert envelope_recipients(msg) == ["a@x.example"]


def test_an_address_listed_twice_does_not_hide_the_next_one():
    msg = MIMEMultipart()
    msg["To"] = "a@x.example, a@x.example, b@x.example"
    assert envelope_recipients(msg) == ["a@x.example", "b@x.example"]


def test_the_firm_is_who_is_in_to_and_cc():
    msg = MIMEMultipart()
    msg["To"], msg["Cc"], msg["Bcc"] = "a@x.example", "c@x.example", "copy@sender.example"
    assert intended_recipients(msg) == ["a@x.example", "c@x.example"]


# ============================================================================
# The bytes on the wire
# ============================================================================


def test_no_bcc_of_any_kind_goes_on_the_wire():
    msg = MIMEMultipart()
    msg["To"], msg["Resent-Bcc"] = "a@x.example", "copy@sender.example"
    assert b"copy@sender.example" not in flatten_for_wire(msg)


def test_a_line_starting_with_from_is_not_mangled():
    msg = MIMEMultipart()
    msg["To"] = "a@x.example"
    msg.attach(MIMEText("Guten Tag\nFrom the start we build houses.\n"))
    wire = flatten_for_wire(msg)
    assert b"\r\nFrom the start" in wire
    assert b">From" not in wire


def test_the_plain_alternative_carries_the_plain_text():
    node = build_body_node("Guten Tag, Frau Muster", "<p>Guten Tag</p>")
    plain = node.get_payload()[0]
    assert plain.get_content_type() == "text/plain"
    assert plain.get_payload(decode=True).decode("utf-8") == "Guten Tag, Frau Muster"


def test_the_document_head_declares_utf8_and_nothing_else():
    assert html_document("x").startswith(
        '<html><head><meta http-equiv="Content-Type" content="text/html; charset=UTF-8">'
        '</head><body style="'
    )


def test_every_markup_tag_renders():
    out = markdown_to_html(
        "{right} R {/right}{center} C {/center}{left} L {/left}{blank:1}a{br}**b**\n\nc\nd"
    )
    assert out == (
        '<div style="text-align: right;">R</div>'
        '<div style="text-align: center;">C</div>'
        '<div style="text-align: left;">L</div>'
        '<div style="height: 38px;"></div>'
        'a<br/><strong>b</strong><br><br>c<br>d'
    )


def test_a_tag_may_span_lines():
    assert markdown_to_html("{right}a\nb{/right}{blue}c\nd{/blue}") == (
        '<div style="text-align: right;">a<br>b</div>'
        '<span style="color: blue;">c<br>d</span>'
    )


# ============================================================================
# Connecting and the sender probe
# ============================================================================


class _Session:
    """Stands in for smtplib.SMTP / SMTP_SSL; records how it was used."""

    made: list = []

    def __init__(self, host, port, timeout=None, context=None):
        self.calls = [("open", host, port, timeout)]
        self.answers = {"mail": (250, b"ok"), "rcpt": (250, b"ok")}
        _Session.made.append(self)

    def ehlo(self):
        self.calls.append(("ehlo",))

    def starttls(self, context=None):
        self.calls.append(("starttls",))

    def login(self, user, password):
        self.calls.append(("login", user, password))

    def mail(self, sender):
        self.calls.append(("mail", sender))
        return self.answers["mail"]

    def rcpt(self, recipient):
        self.calls.append(("rcpt", recipient))
        return self.answers["rcpt"]

    def rset(self):
        self.calls.append(("rset",))

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


@pytest.fixture
def sessions(monkeypatch):
    _Session.made = []
    monkeypatch.setattr(smtplib, "SMTP", _Session)
    monkeypatch.setattr(smtplib, "SMTP_SSL", _Session)
    return _Session.made


@pytest.mark.parametrize("port, expected_port, starttls", [
    (465, 465, False), (587, 587, True), (None, 587, True), (2525, 2525, True),
], ids=["465 ssl", "587", "no port", "other port"])
def test_the_session_opens_with_the_configured_port_and_login(sessions, port, expected_port,
                                                              starttls):
    config = dict(CONFIG) if port is None else {**CONFIG, "smtp_port": port}
    smtp_sender._connect_and_login(config)
    calls = sessions[0].calls
    assert calls[0] == ("open", "mail.sender.example", expected_port, 30)
    assert (("starttls",) in calls) is starttls
    assert calls[-1] == ("login", "login@sender.example", "pw")


def test_the_probe_names_the_profile_sender(sessions):
    verify_sender({**CONFIG, "from_email": "info@sender.example"})
    assert ("mail", "info@sender.example") in sessions[0].calls


def test_without_a_sender_address_the_probe_names_the_login(sessions):
    verify_sender(dict(CONFIG))
    assert ("mail", "login@sender.example") in sessions[0].calls


@pytest.mark.parametrize("stage", ["mail", "rcpt"])
def test_251_user_not_local_is_an_acceptance(monkeypatch, stage):
    session = _Session("mail.sender.example", 587)
    session.answers[stage] = (251, b"user not local; will forward")
    monkeypatch.setattr(smtp_sender, "_connect_and_login", lambda config: session)
    verify_sender(dict(CONFIG))
    assert session.calls[-1] == ("rset",)

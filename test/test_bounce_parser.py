#!/usr/bin/env python3
"""Unit tests for enrichment.bounce_parser (pure logic, no network).

Run:
    python -m pytest test/test_bounce_parser.py -v
"""

import email
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import pytest  # noqa: E402

from enrichment.bounce_parser import parse_bounce  # noqa: E402

TOKEN = "abc123-token"
CANDIDATE = "greta.sommer@muster-coaching.example"


def _msg(raw: str):
    return email.message_from_string(raw)


# ─── Standard RFC 3464 DSN — hard bounce (5.1.1) ──────────────────────────────

HARD_DSN = f"""\
From: MAILER-DAEMON@relay.junkmail.test
To: probe@junkmail.test
Subject: Undelivered Mail Returned to Sender
Content-Type: multipart/report; report-type=delivery-status; boundary="BND"

--BND
Content-Type: text/plain

This is the mail system at host relay.junkmail.test.
Your message could not be delivered.

--BND
Content-Type: message/delivery-status

Reporting-MTA: dns; relay.junkmail.test

Final-Recipient: rfc822; {CANDIDATE}
Action: failed
Status: 5.1.1
Diagnostic-Code: smtp; 550 5.1.1 user unknown

--BND
Content-Type: message/rfc822

From: probe@junkmail.test
To: {CANDIDATE}
Subject: Hello
X-Probe-Token: {TOKEN}
Message-ID: <probe-1@junkmail.test>

Probe body.
--BND--
"""


def test_hard_dsn():
    info = parse_bounce(_msg(HARD_DSN))
    assert info.is_bounce is True
    assert info.is_hard is True
    assert info.status == "5.1.1"
    assert info.token == TOKEN
    assert info.failed_recipient == CANDIDATE


# ─── Soft bounce (4.x.x temporary) ────────────────────────────────────────────

SOFT_DSN = f"""\
From: postmaster@relay.junkmail.test
Subject: Delivery Status Notification (Delay)
Content-Type: multipart/report; report-type=delivery-status; boundary="B2"

--B2
Content-Type: message/delivery-status

Final-Recipient: rfc822; {CANDIDATE}
Action: delayed
Status: 4.2.2
Diagnostic-Code: smtp; 452 4.2.2 mailbox full, try again later

--B2
Content-Type: message/rfc822

To: {CANDIDATE}
X-Probe-Token: {TOKEN}

body
--B2--
"""


def test_soft_dsn():
    info = parse_bounce(_msg(SOFT_DSN))
    assert info.is_bounce is True
    assert info.is_hard is False
    assert info.status == "4.2.2"
    assert info.token == TOKEN


# ─── Non-standard human-readable hard bounce (no DSN structure) ───────────────

PLAIN_HARD = f"""\
From: Mail Delivery Subsystem <mailer-daemon@relay.junkmail.test>
Subject: Returned mail: see transcript for details
Content-Type: text/plain

The following address failed permanently:

  <{CANDIDATE}>
  550 No such user here

----- Original message headers -----
X-Probe-Token: {TOKEN}
"""


def test_plain_hard_bounce():
    info = parse_bounce(_msg(PLAIN_HARD))
    assert info.is_bounce is True
    assert info.is_hard is True
    assert info.token == TOKEN
    assert info.failed_recipient == CANDIDATE


# ─── A normal, non-bounce email must not be misclassified ─────────────────────

NORMAL = f"""\
From: Greta Sommer <{CANDIDATE}>
To: probe@junkmail.test
Subject: Re: Hello
Content-Type: text/plain

Thanks for reaching out, here is my reply.
"""


def test_normal_email_not_bounce():
    info = parse_bounce(_msg(NORMAL))
    assert info.is_bounce is False
    assert info.is_hard is False


# ─── Bounce with no recoverable token still classifies hard/soft ──────────────

NO_TOKEN = f"""\
From: mailer-daemon@relay.junkmail.test
Subject: Undeliverable
Content-Type: multipart/report; report-type=delivery-status; boundary="B3"

--B3
Content-Type: message/delivery-status

Final-Recipient: rfc822; {CANDIDATE}
Action: failed
Status: 5.0.0

--B3--
"""


def test_bounce_without_token():
    info = parse_bounce(_msg(NO_TOKEN))
    assert info.is_bounce is True
    assert info.is_hard is True
    assert info.token is None
    assert info.failed_recipient == CANDIDATE


if __name__ == "__main__":
    sys.exit(pytest.main([__file__, "-v"]))

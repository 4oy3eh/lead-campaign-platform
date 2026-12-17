#!/usr/bin/env python3
"""The Test SMTP / Test IMAP probes.

Both used to run inline on the GUI thread and froze the window for as long as
the server took. They now go through AsyncRunner - which logs an exception and
emits NOTHING, so a probe that raises leaves the user with a button that does
nothing at all. Hence the rule these tests exist to pin: a probe never raises,
it returns a verdict.

Run:
    python -m pytest test/test_mailbox_probe.py -v
"""

import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import pytest  # noqa: E402

from shared.reply_mailbox import MailboxAccount  # noqa: E402
from workers.mailbox_probe_worker import probe_imap, probe_smtp  # noqa: E402


def _account() -> MailboxAccount:
    return MailboxAccount(host="mail.norvia.de", port=993, user="box@x.de",
                          password="pw", own=frozenset(), source="smtp")


# ---------------------------------------------------------------------------
# IMAP
# ---------------------------------------------------------------------------

def test_a_mailbox_that_cannot_be_opened_is_a_verdict_not_an_error():
    result = probe_imap(None)
    assert result.ok is False
    assert "not set up" in result.error


def test_an_imap_failure_comes_back_as_a_result(monkeypatch):
    import workers.mailbox_probe_worker as mod
    import workers.reply_scanner as scanner

    monkeypatch.setattr(scanner, "probe_mailbox",
                        lambda account, timeout=20: (_ for _ in ()).throw(
                            OSError("connection refused")))
    result = mod.probe_imap(_account())

    assert result.ok is False and "connection refused" in result.error


def test_a_successful_imap_probe_carries_what_a_scan_would_read(monkeypatch):
    import workers.reply_scanner as scanner

    info = {"folders": ["INBOX", "Junk"], "inbox_count": 4, "total": 4}
    monkeypatch.setattr(scanner, "probe_mailbox", lambda account, timeout=20: info)
    result = probe_imap(_account())

    assert result.ok and result.info == info


# ---------------------------------------------------------------------------
# SMTP
# ---------------------------------------------------------------------------

def test_a_rejected_sender_is_its_own_case(monkeypatch):
    """The customer's actual situation, and it needs its own wording.

    The relay answers MAIL FROM with 250 and only refuses at RCPT TO, so a
    probe that stopped earlier reported a false pass while every mail of the
    campaign was rejected.
    """
    import shared.smtp_sender as sender

    def _reject(cfg, probe=None):
        raise sender.SenderRejectedError("553 not owned by user")

    monkeypatch.setattr(sender, "verify_sender", _reject)
    result = probe_smtp({"smtp_host": "h"})

    assert result.ok is False and result.sender_rejected is True
    assert "not owned by user" in result.error


def test_a_connection_failure_is_not_a_rejected_sender(monkeypatch):
    import shared.smtp_sender as sender

    monkeypatch.setattr(sender, "verify_sender",
                        lambda cfg, probe=None: (_ for _ in ()).throw(TimeoutError("timed out")))
    result = probe_smtp({"smtp_host": "h"})

    assert result.ok is False and result.sender_rejected is False
    assert "timed out" in result.error


def test_a_working_sender_passes(monkeypatch):
    import shared.smtp_sender as sender

    monkeypatch.setattr(sender, "verify_sender", lambda cfg, probe=None: None)
    assert probe_smtp({"smtp_host": "h"}).ok is True


@pytest.mark.parametrize("probe,args", [(probe_smtp, ({},)), (probe_imap, (None,))])
def test_no_probe_ever_raises(probe, args):
    """AsyncRunner emits nothing on an exception, so raising is invisible."""
    assert probe(*args) is not None


if __name__ == "__main__":
    sys.exit(pytest.main([__file__, "-v"]))

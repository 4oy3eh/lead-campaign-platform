#!/usr/bin/env python3
"""Which mailbox a firm's replies are read from.

One ladder, resolved as one unit: the firm's own IMAP fields, else the app-wide
mailbox, else the sending account's own mailbox. The last rung is the customer's
normal case - every firm address is an alias forwarded into the relay mailbox -
and it is what the removed guard used to refuse.

This module replaced a ladder spread over `reply_mailbox_keys`,
`ImapSettings.from_config` and `own_addresses`. Every case below was first
asserted against BOTH implementations at once, and the old one was only deleted
once they agreed on all of them - including the awkward shapes it accepted
(legacy `username` key, display-named From, a login with no password of its own).

Run:
    python -m pytest test/test_reply_mailbox.py -v
"""

import os
import sys
from types import SimpleNamespace

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import pytest  # noqa: E402

from shared.app_config import AppConfig  # noqa: E402 -- needs the sys.path insert above
from shared.reply_mailbox import (  # noqa: E402
    group_by_account,
    mailbox_problem,
    resolve_for_profile,
)

RELAY = "mailing.mailbox@portal-service.example"
HOST = "mail.norvia.de"
FROM = "mara.beispiel@muster-beratung.example"
OWN_BOX = "antwort@muster-beratung.example"
ARCHIVE = "archiv@portal-service.example"


def _profile(**smtp_over) -> dict:
    """A customer profile: one relay login, its own From address."""
    smtp = {
        "host": HOST, "port": 587, "user": RELAY, "password": "relay-pw",
        "from_email": FROM, "imap_port": 993,
    }
    smtp.update(smtp_over)
    return {"smtp": smtp}


def _app(**mail) -> SimpleNamespace:
    """The app's config with this reply mailbox."""
    return SimpleNamespace(settings=AppConfig(mail=mail))


# ---------------------------------------------------------------------------
# The ladder
# ---------------------------------------------------------------------------

def test_nothing_configured_reads_the_sending_account():
    """The customer's case, and what the removed guard used to refuse."""
    account = resolve_for_profile(_profile())

    assert account is not None
    assert (account.host, account.port, account.user, account.password) == (
        HOST, 993, RELAY, "relay-pw",
    )
    assert account.source == "smtp"
    assert mailbox_problem(_profile()) is None


def test_the_app_wide_mailbox_answers_when_the_firm_names_none():
    account = resolve_for_profile(_profile(), _app(imap_user=ARCHIVE, imap_password="pw"))

    assert (account.user, account.password, account.source) == (ARCHIVE, "pw", "app")
    assert account.host == HOST, "no IMAP server named: the firm's own server"


def test_the_firm_beats_the_app():
    account = resolve_for_profile(
        _profile(imap_user=OWN_BOX, imap_password="own-pw"),
        _app(imap_user=ARCHIVE, imap_password="app-pw"),
    )
    assert (account.user, account.password, account.source) == (OWN_BOX, "own-pw", "firm")


def test_a_named_login_without_its_own_password_uses_the_smtp_one():
    """Long-documented: the Excel importer warns that this is what happens."""
    account = resolve_for_profile(
        _profile(imap_user=OWN_BOX), _app(imap_user=ARCHIVE, imap_password="app-pw"),
    )
    assert account.user == OWN_BOX
    assert account.password == "relay-pw", "never the OTHER mailbox's password"


def test_an_imap_host_without_a_login_is_ignored():
    """A known wart, kept deliberately: this step must not change behaviour.

    The ladder is chosen by ``imap_user``, and the chosen rung supplies the host
    too - so a firm that fills in only the IMAP server is silently read on its
    SMTP server instead. Nobody's profile does this today (every customer
    profile has all three fields empty), so the trap is inert; changing it is a
    behaviour change and belongs in its own step, not in a parity step.
    """
    account = resolve_for_profile(_profile(imap_host="imap.norvia.de"))
    assert (account.host, account.user) == (HOST, RELAY)


def test_an_imap_host_beside_a_login_does_move_the_server():
    account = resolve_for_profile(
        _profile(imap_host="imap.norvia.de", imap_user=OWN_BOX, imap_password="x"),
    )
    assert (account.host, account.user) == ("imap.norvia.de", OWN_BOX)


def test_own_covers_the_from_address_and_the_logins():
    account = resolve_for_profile(
        _profile(from_email=f"Mara <{FROM}>", imap_user=OWN_BOX, imap_password="x"),
    )
    assert account.own == {FROM, OWN_BOX, RELAY}


@pytest.mark.parametrize("smtp_over", [
    {"host": ""},
    {"user": "", "username": ""},
    {"password": ""},
])
def test_nothing_to_open_is_the_one_thing_that_blocks(smtp_over):
    profile = _profile(**smtp_over)
    assert resolve_for_profile(profile) is None
    assert "missing" in mailbox_problem(profile)


# ---------------------------------------------------------------------------
# Grouping
# ---------------------------------------------------------------------------

def test_the_customers_profiles_collapse_into_one_account():
    entries = [
        (f"Firma {i:03d}", f"uuid-{i:03d}", _profile(from_email=f"m@firma{i:03d}.de"))
        for i in range(94)
    ]
    groups = group_by_account(entries)

    assert len(groups) == 1, "one relay login means one connection per pass"
    group = groups[0]
    assert group.account.user == RELAY
    assert len(group.profiles) == 94 and len(group.db_keys) == 94
    # The union across the account: profile A's monitoring copy sits beside
    # profile B's answers and must not be read as one.
    assert {"m@firma000.de", "m@firma093.de", RELAY} <= group.account.own


def test_a_firm_with_its_own_mailbox_gets_its_own_group():
    entries = [
        ("Shared", "uuid-a", _profile(from_email="a@firma.de")),
        ("Own", "uuid-b", _profile(from_email="b@firma.de",
                                   imap_user=OWN_BOX, imap_password="own-pw")),
    ]
    groups = group_by_account(entries)

    assert [g.account.user for g in groups] == [RELAY, OWN_BOX]
    assert groups[0].db_keys == ("uuid-a",) and groups[1].db_keys == ("uuid-b",)


def test_a_profile_without_a_db_key_is_left_out():
    """Without the UUID there is no table to read or write."""
    entries = [
        ("Fine", "uuid-a", _profile()),
        ("No id", "", _profile(from_email="b@firma.de")),
        ("No mailbox", "uuid-c", _profile(password="")),
    ]
    groups = group_by_account(entries)
    assert len(groups) == 1 and groups[0].profiles == ("Fine",)


def test_the_same_login_in_another_case_is_the_same_account():
    entries = [
        ("Lower", "uuid-a", _profile()),
        ("Upper", "uuid-b", _profile(user=RELAY.upper(), host=HOST.upper())),
    ]
    assert len(group_by_account(entries)) == 1


if __name__ == "__main__":
    sys.exit(pytest.main([__file__, "-v"]))

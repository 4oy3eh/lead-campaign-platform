#!/usr/bin/env python3
"""Which mailbox a firm's replies are read from — the one place that decides.

There used to be four dict shapes for one mailbox (a profile's ``smtp``
section, the worker shape with ``smtp_*`` keys, a hybrid built only to render
one table cell, and a three-key fragment) and the consumers grew crutches to
accept them all: the host was picked from three key names, the login from four,
and "who are we" scanned five. Every one of those was a chance for two callers
to reach different answers — and two of them did, which is how the Followup
tab's buttons ended up reading different mailboxes.

This module answers the question once, from the profile and the app config, and
hands back one immutable object.

**The ladder**, resolved as ONE unit and never key by key:

1. the firm's own ``smtp.imap_user`` → its ``imap_host`` / ``imap_user`` /
   ``imap_password``;
2. else ``config["mail"]["imap_user"]`` → the app-wide trio;
3. else the firm's ``smtp.host`` / ``user`` / ``password``.

Key by key, a firm that fills in only its login would be handed the app-wide
*password* and try one mailbox's login with another's secret. The third rung is
the normal case for this customer: every firm address is an alias forwarded
into the sending account's own mailbox.

``imap_host`` empty at any layer means "the firm's SMTP host" — a mailbox on
the same server, not a different server.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Dict, Iterable, List, Optional, Tuple

from shared.app_config import AppConfig
from shared.campaign_settings import SILENT_BCC
from shared.smtp_sender import normalize_bcc

__all__ = [
    "MailboxAccount",
    "MailboxGroup",
    "group_by_account",
    "mailbox_problem",
    "resolve_for_profile",
]


@dataclass(frozen=True)
class MailboxAccount:
    """A mailbox a reply check can open, and who "we" are in it.

    Attributes:
        host: IMAP server.
        port: IMAP SSL port.
        user: IMAP login.
        password: IMAP password. Never stripped — a trailing space may be real.
        own: Addresses whose mail is OURS rather than an answer: the profile's
            From address, the logins and the Silent BCC addresses. Mail from one
            of these is a Sent or monitoring copy and can never be a reply, and
            a hard bounce naming one says nothing about the firm that was mailed.
        source: Which rung of the ladder answered — ``"firm"``, ``"app"`` or
            ``"smtp"``. For logs and for explaining the choice in the UI.
    """

    host: str
    port: int
    user: str
    password: str
    own: frozenset
    source: str

    def is_complete(self) -> bool:
        """True when there is enough to open a mailbox at all."""
        return bool(self.host and self.user and self.password)

    @property
    def key(self) -> Tuple[str, int, str]:
        """The identity of the mailbox: server, port and login."""
        return (self.host.lower(), self.port, self.user.lower())


@dataclass(frozen=True)
class MailboxGroup:
    """One mailbox and every profile whose replies arrive in it.

    Attributes:
        account: How to log in, and who "we" are across the whole group — the
            UNION of its profiles' addresses, because a monitoring copy of
            profile A's mail sits in the same mailbox as profile B's answers
            and must not be read as one.
        profiles: Display names, in input order. For logs and messages ONLY.
        db_keys: The same profiles as the DATABASE knows them — their stable
            UUIDs, which the per-profile tables are named after
            (``emails_sent_02f1d86b_…``). Every query and every status write
            uses these. Parallel to :attr:`profiles`.
    """

    account: MailboxAccount
    profiles: Tuple[str, ...]
    db_keys: Tuple[str, ...]


def _text(value: Any) -> str:
    return str(value or "").strip()


def resolve_for_profile(
    profile_data: Optional[dict],
    app_config: Any = None,
) -> Optional[MailboxAccount]:
    """Resolve the mailbox this profile's replies are read from.

    Args:
        profile_data: The firm's ``profile.json`` contents, or any dict with an
            ``smtp`` section (``ProfileManager.load_profile``'s shape).
        app_config: The app's ConfigManager, for the app-wide override.

    Returns:
        The account to open, or None when no layer can open one — which is the
        single condition that stops a follow-up. See :func:`mailbox_problem`
        for the reason as text.
    """
    smtp = (profile_data or {}).get("smtp") or {}
    settings = app_config.settings if app_config is not None else AppConfig()
    app = settings.mail

    firm_user = _text(smtp.get("imap_user"))
    app_user = _text(app.imap_user)
    if firm_user:
        source, user = "firm", firm_user
        host = _text(smtp.get("imap_host"))
        password = str(smtp.get("imap_password") or "")
    elif app_user:
        source, user = "app", app_user
        host = _text(app.imap_host)
        password = app.imap_password
    else:
        source = "smtp"
        user = _text(smtp.get("user")) or _text(smtp.get("username"))
        host = ""
        password = str(smtp.get("password") or "")

    # A named mailbox with no password of its own falls back to the SMTP one.
    # Usually right (same account family, same server) and long documented:
    # the Excel importer warns "the SMTP password would be tried instead" when
    # a row sets imap_user without imap_password. Dropping it would turn that
    # warning into a silent "reply mailbox not set up".
    password = password or str(smtp.get("password") or "")

    # An empty IMAP server at any layer means the firm's own SMTP server: the
    # reply mailbox lives beside the sending account, not on another host.
    host = host or _text(smtp.get("host"))
    try:
        port = int(smtp.get("imap_port") or 993)
    except (TypeError, ValueError):
        port = 993

    own = {
        address.lower()
        for address in (
            _extract_address(smtp.get("from_email")),
            user.lower(),
            _text(smtp.get("user")).lower(),
            *normalize_bcc(SILENT_BCC.resolve(
                profile=profile_data or {}, config=settings,
            )),
        )
        if address and "@" in address
    }

    account = MailboxAccount(
        host=host, port=port, user=user, password=password,
        own=frozenset(own), source=source,
    )
    return account if account.is_complete() else None


def _extract_address(raw: Any) -> str:
    """The bare address out of a possibly display-named header value."""
    import email.utils

    return email.utils.parseaddr(str(raw or ""))[1].strip().lower()


def mailbox_problem(
    profile_data: Optional[dict],
    app_config: Any = None,
) -> Optional[str]:
    """Why this profile's replies cannot be checked, or None.

    This is the one decision taken before a follow-up: a check that cannot run
    must stop the send, because "nobody answered" and "nobody looked" are
    indistinguishable to everything downstream.

    It returns TEXT, not a boolean, because the reason is shown to the user in
    three places and persisted as a scheduled follow-up's failure reason.

    Args:
        profile_data: The firm's ``profile.json`` contents.
        app_config: The app's ConfigManager.

    Returns:
        None when a mailbox can be opened, else the reason it cannot.
    """
    if resolve_for_profile(profile_data, app_config) is not None:
        return None
    return "reply mailbox not set up: IMAP server, user or password missing"


def group_by_account(
    entries: Iterable[Tuple[str, str, Optional[dict]]],
    app_config: Any = None,
) -> List[MailboxGroup]:
    """Collapse profiles into one entry per mailbox.

    Two profiles share a mailbox when server, port and login match. The first
    one's password wins: a second password for the same login is a
    configuration error either way, and trying both would only lock the
    account.

    Args:
        entries: ``(display_name, db_key, profile_data)``. A profile with no
            usable mailbox, or with no ``db_key`` (without the UUID there is no
            table to read or write), is left out.
        app_config: The app's ConfigManager.

    Returns:
        One :class:`MailboxGroup` per distinct mailbox, in first-seen order.
    """
    order: List[Tuple[str, int, str]] = []
    accounts: Dict[Tuple[str, int, str], MailboxAccount] = {}
    profiles: Dict[Tuple[str, int, str], List[str]] = {}
    db_keys: Dict[Tuple[str, int, str], List[str]] = {}
    own: Dict[Tuple[str, int, str], set] = {}

    for name, db_key, profile_data in entries:
        account = resolve_for_profile(profile_data, app_config)
        if account is None or not db_key:
            continue
        key = account.key
        if key not in accounts:
            order.append(key)
            accounts[key] = account
            profiles[key] = []
            db_keys[key] = []
            own[key] = set()
        profiles[key].append(name)
        db_keys[key].append(db_key)
        own[key].update(account.own)

    return [
        MailboxGroup(
            account=MailboxAccount(
                host=accounts[key].host,
                port=accounts[key].port,
                user=accounts[key].user,
                password=accounts[key].password,
                own=frozenset(own[key]),
                source=accounts[key].source,
            ),
            profiles=tuple(profiles[key]),
            db_keys=tuple(db_keys[key]),
        )
        for key in order
    ]

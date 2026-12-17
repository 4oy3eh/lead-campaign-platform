#!/usr/bin/env python3
"""Probe an SMTP account and print the server's raw answer to every step.

Why this exists: a campaign log says a send failed, not what the provider
objected to. This walks one SMTP transaction by hand — EHLO, STARTTLS, LOGIN,
MAIL FROM, RCPT TO — printing each reply verbatim, and stops before DATA. No
mail is ever sent, so it is safe to run against a live account using a real
customer address as the target.

When RCPT TO is refused it retries the same recipient with the authenticated
mailbox as the sender. If that one is accepted, the account simply may not send
as ``from_email`` — the most common cause of a refused recipient on German
shared hosting, and one the campaign log cannot show.

With ``--backend ses`` it instead interrogates Amazon SES, which has no SMTP
dialogue to walk: it prints the raw ``GetAccount`` and ``GetEmailIdentity``
responses, which answer the three questions that actually decide whether a
campaign can go out — is the account allowed to send, is this profile's sender
a verified identity, and does the sandbox still restrict who may receive.
Nothing is sent there either.

Standalone by design: no PyQt6, no project imports, so it runs on a customer
machine that has nothing but Python installed. The SES mode needs boto3, which
``requirements.txt`` already pins, and says so plainly if it is absent.

Usage:
    python diagnose_smtp.py --profile-json ".../profiles/<firm>/profile.json" --to kunde@example.de
    python diagnose_smtp.py --host mail.example.de --port 587 --user box@example.de
        --password secret --from info@example.de --to kunde@example.de
    python diagnose_smtp.py --backend ses --config-json ".../config.json"
        --from info@example.de --to kunde@example.de
"""

from __future__ import annotations

import argparse
import json
import os
import smtplib
import ssl
import sys
from typing import Optional


def load_profile_smtp(path: str) -> dict:
    """Read the ``smtp`` block out of a profile.json.

    Args:
        path: Path to a profile.json written by ProfileManager, or to the
            profile folder holding it — a folder is what one has at hand
            (``<app folder>/profiles/<firm>``), and opening one would
            otherwise fail with a bare "Permission denied".

    Returns:
        Mapping with the profile's host/port/user/password/from_email keys.

    Raises:
        SystemExit: The file is missing, unreadable, or has no smtp block.
    """
    if os.path.isdir(path):
        path = os.path.join(path, 'profile.json')
    try:
        with open(path, encoding='utf-8') as handle:
            data = json.load(handle)
    except (OSError, json.JSONDecodeError) as err:
        sys.exit(f"Cannot read {path}: {err}")

    smtp = data.get('smtp') or {}
    if not smtp.get('host'):
        sys.exit(f"No smtp.host in {path}")
    return smtp


def connect(host: str, port: int, verbose: bool) -> smtplib.SMTP:
    """Open a connection, applying the TLS mode that *port* implies.

    Args:
        host: SMTP host name.
        port: 465 for implicit TLS, anything else for STARTTLS.
        verbose: Echo the full protocol dialogue.

    Returns:
        A connected, TLS-protected client that has not authenticated yet.
    """
    # Checks the certificate, like the app: an untrusted one raises here.
    context = ssl.create_default_context()
    if port == 465:
        server = smtplib.SMTP_SSL(host, port, timeout=30, context=context)
        if verbose:
            server.set_debuglevel(1)
        print(f"  connected (implicit TLS) -> {server.ehlo()}")
        return server

    server = smtplib.SMTP(host, port, timeout=30)
    if verbose:
        server.set_debuglevel(1)
    print(f"  connected -> {server.ehlo()}")
    print(f"  STARTTLS  -> {server.starttls(context=context)}")
    print(f"  EHLO      -> {server.ehlo()}")
    return server


def probe(server: smtplib.SMTP, sender: str, recipient: str) -> tuple[int, bytes]:
    """Run MAIL FROM + RCPT TO for one sender/recipient pair.

    The transaction is reset afterwards, so the connection can carry another
    probe and nothing is ever queued for delivery.

    Args:
        server: Authenticated client.
        sender: Envelope sender to announce.
        recipient: Envelope recipient to test.

    Returns:
        The server's ``(code, reply)`` for RCPT TO — code 0 when MAIL FROM was
        refused first, in which case the reply is that refusal.
    """
    code, reply = server.mail(sender)
    print(f"  MAIL FROM:<{sender}> -> {code} {reply.decode('utf-8', 'replace')}")
    if code not in (250, 251):
        server.rset()
        return 0, reply

    code, reply = server.rcpt(recipient)
    print(f"  RCPT TO:<{recipient}> -> {code} {reply.decode('utf-8', 'replace')}")
    server.rset()
    return code, reply


def load_delivery(path: Optional[str]) -> dict:
    """Read the ``delivery`` block out of config.json.

    Args:
        path: Path to config.json, or to the folder holding it. ``None`` tries
            ./config.json next to this script, which is where it sits in a
            customer install.

    Returns:
        The delivery mapping, or an empty one when there is no file to read.
        Missing settings are reported later by name, together with the ones
        passed as flags, rather than failing here.
    """
    if path and os.path.isdir(path):
        path = os.path.join(path, 'config.json')
    if not path:
        path = os.path.join(os.path.dirname(os.path.abspath(__file__)), 'config.json')
    try:
        with open(path, encoding='utf-8') as handle:
            data = json.load(handle)
    except (OSError, json.JSONDecodeError) as err:
        print(f"Note: cannot read {path}: {err}")
        return {}
    return data.get('delivery') or {}


def diagnose_ses(region: str, key_id: str, secret: str,
                 sender: str, recipient: str) -> int:
    """Ask Amazon SES whether *sender* could send to *recipient*.

    Prints every response verbatim, in the same spirit as the SMTP mode
    printing every server reply: the point of this tool is to show what the
    provider actually said, not a summary of it.

    Args:
        region: AWS region the identities live in. Identities are per region,
            so a domain verified in one does not count in another.
        key_id: AWS access key id.
        secret: AWS secret access key.
        sender: The From address to check.
        recipient: The address the campaign would write to. While the account
            is in the sandbox this must be a verified identity too.

    Returns:
        0 when SES would accept the send, 1 otherwise.
    """
    try:
        import boto3
        from botocore.exceptions import ClientError
    except ImportError as err:
        sys.exit(
            f"boto3 is not installed ({err}).\n"
            f"Run: python -m pip install -r requirements.txt"
        )

    client = boto3.client(
        'sesv2', region_name=region,
        aws_access_key_id=key_id, aws_secret_access_key=secret,
    )

    def show(title: str, payload) -> None:
        print(f"  {title}")
        for line in json.dumps(payload, indent=2, default=str).splitlines():
            print(f"    {line}")

    try:
        account = client.get_account()
        account.pop('ResponseMetadata', None)
    except ClientError as err:
        print(f"\nFAIL  GetAccount refused: {err}")
        print("      Wrong key, wrong region, or the key may not call SES.")
        return 1
    show("GetAccount ->", account)

    ok = True
    if not account.get('SendingEnabled', False):
        print("\nFAIL  Sending is disabled for this account.")
        ok = False
    sandbox = not account.get('ProductionAccessEnabled', False)
    if sandbox:
        print("\nNOTE  The account is in the SANDBOX: only verified recipients,")
        print("      200 mails per 24 h. Request production access.")

    domain = sender.rsplit('@', 1)[-1].lower()
    identities = [sender.lower(), domain]
    if sandbox:
        identities += [recipient.lower(), recipient.rsplit('@', 1)[-1].lower()]

    verified = set()
    for identity in dict.fromkeys(identities):
        try:
            info = client.get_email_identity(EmailIdentity=identity)
            info.pop('ResponseMetadata', None)
            show(f"GetEmailIdentity({identity}) ->", info)
            if info.get('VerifiedForSendingStatus'):
                verified.add(identity)
        except ClientError as err:
            code = (err.response.get('Error') or {}).get('Code', '')
            if code == 'NotFoundException':
                print(f"  GetEmailIdentity({identity}) -> not an identity here")
            else:
                print(f"  GetEmailIdentity({identity}) -> {code}: {err}")

    if verified & {sender.lower(), domain}:
        print(f"\nOK    SES accepts {sender} as sender.")
    else:
        print(f"\nFAIL  Neither {sender} nor {domain} is verified for sending")
        print("      in this region. Add the domain in SES and publish its")
        print("      three DKIM CNAME records.")
        ok = False

    if sandbox and not (verified & {recipient.lower(),
                                    recipient.rsplit('@', 1)[-1].lower()}):
        print(f"FAIL  Sandbox: {recipient} is not verified, so it would be refused.")
        ok = False

    return 0 if ok else 1


def main() -> int:
    """Parse arguments, run the probes, and print a verdict.

    Returns:
        0 when the recipient was accepted, 1 otherwise.
    """
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument('--profile-json', help='profile.json to read the SMTP settings from')
    parser.add_argument('--host')
    parser.add_argument('--port', type=int)
    parser.add_argument('--user')
    parser.add_argument('--password')
    parser.add_argument('--from', dest='from_email',
                        help='Sender address (the profile\'s from_email)')
    parser.add_argument('--to', required=True,
                        help='Recipient to test - nothing is sent to it')
    parser.add_argument('-v', '--verbose', action='store_true',
                        help='Print the raw SMTP dialogue')
    parser.add_argument('--backend', choices=('smtp', 'ses', 'ses_api'),
                        help='Which transport to diagnose. Both "ses" and the '
                             'config spelling "ses_api" are accepted, so the '
                             'tool and config.json cannot disagree. Default: '
                             'whatever config.json selects under '
                             'delivery.backend')
    parser.add_argument('--config-json',
                        help='config.json to read the delivery settings from')
    parser.add_argument('--region', help='AWS region (SES mode)')
    parser.add_argument('--aws-key', help='AWS access key id (SES mode)')
    parser.add_argument('--aws-secret', help='AWS secret access key (SES mode)')
    args = parser.parse_args()

    delivery = load_delivery(args.config_json)
    backend = (args.backend or str(delivery.get('backend') or 'smtp')).lower()
    backend = 'ses' if backend.startswith('ses') else 'smtp'

    smtp: dict = load_profile_smtp(args.profile_json) if args.profile_json else {}

    if backend == 'ses':
        region = args.region or delivery.get('aws_region') or ''
        key_id = args.aws_key or delivery.get('aws_access_key_id') or ''
        secret = args.aws_secret or delivery.get('aws_secret_access_key') or ''
        ses_sender = args.from_email or smtp.get('from_email') or ''
        missing_ses = [
            name for name, value in (
                ('region', region), ('aws-key', key_id),
                ('aws-secret', secret), ('from', ses_sender),
            )
            if not value
        ]
        if missing_ses:
            sys.exit(
                f"Missing setting(s): {', '.join(missing_ses)} - "
                f"pass them as flags, or use --config-json and --profile-json"
            )
        print("Backend: Amazon SES (API)")
        print(f"Region : {region}")
        print(f"Sender : {ses_sender}")
        print(f"Target : {args.to}")
        print()
        return diagnose_ses(region, key_id, secret, ses_sender, args.to)

    host: Optional[str] = args.host or smtp.get('host')
    port: int = args.port or int(smtp.get('port') or 587)
    user: Optional[str] = args.user or smtp.get('user') or smtp.get('username')
    password: Optional[str] = args.password or smtp.get('password')
    sender: Optional[str] = args.from_email or smtp.get('from_email') or user

    missing = [
        name for name, value in (
            ('host', host), ('user', user), ('password', password), ('from', sender),
        )
        if not value
    ]
    if missing:
        sys.exit(
            f"Missing setting(s): {', '.join(missing)} - "
            f"pass them as flags or use --profile-json"
        )

    same = "same as login" if sender == user else "DIFFERS from login"
    print(f"Host   : {host}:{port}")
    print(f"Login  : {user}")
    print(f"Sender : {sender}  ({same})")
    print(f"Target : {args.to}")
    print()

    try:
        server = connect(host, port, args.verbose)
    except (OSError, smtplib.SMTPException) as err:
        print(f"\nFAIL  Cannot reach the server: {type(err).__name__}: {err}")
        return 1

    try:
        try:
            print(f"  LOGIN     -> {server.login(user, password)}")
        except smtplib.SMTPException as err:
            print(f"\nFAIL  Login refused: {type(err).__name__}: {err}")
            print("      Wrong user or password, or the provider blocks this login.")
            return 1

        print("\nProbe 1 - sender as configured in the profile:")
        code, reply = probe(server, sender, args.to)
        if code in (250, 251):
            print("\nOK    The server accepts this recipient, so the failure is not at")
            print("      RCPT TO. Look at the message itself - size, attachments, a")
            print("      content filter, or a rejection issued after DATA.")
            return 0

        print(f"\nFAIL  Recipient refused: {reply.decode('utf-8', 'replace')}")

        if sender == user:
            print("      The sender already equals the login, so this is a recipient or")
            print("      relay policy at the provider. Quote the RCPT TO line to their")
            print("      support - it names the reason.")
            return 1

        print("\nProbe 2 - same recipient, sending as the authenticated mailbox:")
        code2, _ = probe(server, user, args.to)
        if code2 in (250, 251):
            print(f"\nCAUSE The account may not send as {sender!r}.")
            print(f"      Either set from_email to {user!r} in the firm's SMTP settings,")
            print(f"      or have the provider authorise {sender!r} as its alias.")
        else:
            print("\nCAUSE Both senders are refused, so the sender is not the problem -")
            print("      it is a recipient or relay restriction. Quote the RCPT TO line")
            print("      to the provider's support.")
        return 1
    finally:
        try:
            server.quit()
        except smtplib.SMTPException:
            pass


if __name__ == '__main__':
    sys.exit(main())

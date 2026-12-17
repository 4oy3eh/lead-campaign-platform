#!/usr/bin/env python3
"""The campaign settings that more than one layer can answer.

Each entry states, once, where the setting lives and which layer wins. The
ladders these replace were written out at every call site and had drifted;
see :mod:`shared.scoped_setting` for what went wrong and why "unset" is a
per-setting decision rather than a rule.

Add a setting here rather than writing another ``a or b or default``.
"""

from __future__ import annotations

import logging
import re
from typing import Any

from shared.ki_intro import DEFAULT_KI_INTRO
from shared.lead_mode import DEFAULT_LEAD_MODE
from shared.lead_mode import normalize as normalize_lead_mode
from shared.scoped_setting import (
    ScopedSetting,
    SettingsRegistry,
    absent_only,
    absent_or_none,
)
from shared.smtp_sender import normalize_bcc

logger = logging.getLogger(__name__)

#: Used when neither the run nor the firm names one.
DEFAULT_EMAIL_SUBJECT = "Zusammenarbeit und Vereinbarung eines Zoom-Meetings"

#: The transports that can put a mail on the wire.
BACKEND_SMTP = "smtp"
BACKEND_SES = "ses_api"
MAIL_BACKENDS = (BACKEND_SMTP, BACKEND_SES)

#: Spellings of "Amazon SES" that must NOT be read as "use the old relay".
#: Compared after stripping everything but letters and digits, so ``ses-api``,
#: ``Amazon SES`` and ``aws_ses`` all land here. ``diagnose_smtp.py`` takes
#: ``--backend ses`` on its command line, which is exactly the near-miss
#: somebody copies into ``config.json``.
_SES_SPELLINGS = frozenset({
    "ses", "sesapi", "sesv2", "aws", "awsses", "amazonses", "amazonsesapi",
})


def normalize_mail_backend(value: Any) -> str:
    """Return a backend name this app can actually dispatch on.

    Resolution is deliberately **asymmetric**, and the asymmetry is the whole
    point:

    - A recognisable spelling of Amazon SES resolves to SES. Reading a
      near-miss as "SMTP" would route a whole campaign through the relay that
      refuses 86 of the 88 sender domains, and it would do it silently — the
      sends fail one firm at a time with ``553 … not owned by user``, which
      looks like a provider problem rather than a one-word config typo.
    - Anything genuinely unrecognised degrades to SMTP with a warning rather
      than raising. A corrupted value must never leave the app unable to send
      at all, and SMTP is the backend every profile already has credentials
      for.

    Args:
        value: Whatever the config holds — typically a string, possibly None.

    Returns:
        ``"smtp"`` or ``"ses_api"``.
    """
    name = str(value or "").strip().lower()
    if name in MAIL_BACKENDS:
        return name

    squashed = re.sub(r"[^a-z0-9]", "", name)
    if squashed in _SES_SPELLINGS:
        logger.warning(
            f"Delivery backend {value!r} read as Amazon SES. Write "
            f"{BACKEND_SES!r} in config.json to say so unambiguously."
        )
        return BACKEND_SES
    if name and squashed != BACKEND_SMTP:
        logger.warning(
            f"Unknown delivery backend {value!r} — sending over SMTP instead. "
            f"Expected one of: {', '.join(MAIL_BACKENDS)}"
        )
    return BACKEND_SMTP


REGISTRY = SettingsRegistry()

#: Subject of the campaign e-mail. The app layer is deliberately absent: a
#: subject belongs to the firm that sends it, and ``config.campaign`` holds a
#: mirror of whichever profile happens to be active.
EMAIL_SUBJECT = REGISTRY.add(ScopedSetting(
    name="email_subject",
    run_key="email_subject",
    profile_path=("campaign", "email_subject"),
    config_path=None,
    default=DEFAULT_EMAIL_SUBJECT,
))

#: Booking link. Resolved by KEY PRESENCE: an empty link is a legitimate
#: choice and new profiles are created carrying one, so falling through on an
#: empty string reached the ACTIVE profile's link and put one firm's booking
#: page into another firm's letter. App layer absent, for the same reason as
#: the subject.
TERMINLINK = REGISTRY.add(ScopedSetting(
    name="terminlink",
    run_key="terminlink",
    profile_path=("campaign", "terminlink"),
    config_path=None,
    default="",
    is_unset=absent_only,
    normalize=lambda v: v or "",
))

#: How many PDF letters to attach (0, 1 or 2). Resolved on ``is None``: zero
#: means "attach none" and must not fall through to the firm's default of two.
PDF_COUNT = REGISTRY.add(ScopedSetting(
    name="pdf_count",
    run_key="pdf_count",
    profile_path=("campaign", "pdf_count"),
    config_path=("campaign", "pdf_count"),
    default=2,
    is_unset=absent_or_none,
))

#: Which kind of lead the firm works with. ``normalize`` never raises and
#: degrades anything unknown to the strict default, so a corrupted value can
#: only ever be more careful than the user asked for.
LEAD_MODE = REGISTRY.add(ScopedSetting(
    name="lead_mode",
    run_key="lead_mode",
    profile_path=("campaign", "lead_mode"),
    config_path=("campaign", "lead_mode"),
    default=DEFAULT_LEAD_MODE,
    normalize=normalize_lead_mode,
))

#: Monitoring copy of every outgoing mail. A firm with its own list overrides
#: the app-wide one; an empty list inherits it. A run never carries this.
SILENT_BCC = REGISTRY.add(ScopedSetting(
    name="silent_bcc",
    profile_path=("smtp", "silent_bcc"),
    config_path=("monitoring", "silent_bcc"),
    default=[],
    normalize=normalize_bcc,
))

#: Opening phrase of the AI paragraph (see :mod:`shared.ki_intro`).
KI_INTRO_PHRASE = REGISTRY.add(ScopedSetting(
    name="ki_intro_phrase",
    profile_path=("ki_intro_phrase",),
    config_path=("gemini", "intro_phrase"),
    default=DEFAULT_KI_INTRO,
    normalize=lambda v: (v or "").strip() or DEFAULT_KI_INTRO,
))

#: Where generated PDF letters are written. App-wide only.
PDF_DIRECTORY = REGISTRY.add(ScopedSetting(
    name="pdf_directory",
    config_path=("output", "pdf_directory"),
    default="data/pdfs",
))

#: Which transport sends the mail. App-wide only, on purpose: one switch moves
#: every profile, which is what the customer asked for. A firm layer would also
#: be meaningless here, because the AWS credentials authorise the account and
#: are shared by all profiles anyway.
MAIL_BACKEND = REGISTRY.add(ScopedSetting(
    name="mail_backend",
    config_path=("delivery", "backend"),
    default=BACKEND_SMTP,
    normalize=normalize_mail_backend,
))


def delivery_credentials(app_config: Any) -> dict:
    """Read the Amazon SES credentials as ONE unit.

    Not four :class:`ScopedSetting` entries, for the reason spelled out in
    :mod:`shared.reply_mailbox`: resolved key by key, a half-filled layer hands
    out one account's key id with another account's secret, and all AWS says
    about that is "signature does not match". Either the whole set comes from
    the config or none of it does.

    Args:
        app_config: The app's ConfigManager.

    Returns:
        Dict with ``aws_region``, ``aws_access_key_id``,
        ``aws_secret_access_key`` and ``aws_configuration_set``. Values are
        stripped; absent ones are empty strings rather than None, so a caller
        can test completeness with ``all(...)``.
    """
    section = app_config.settings.delivery
    return {
        key: getattr(section, key).strip()
        for key in ("aws_region", "aws_access_key_id", "aws_secret_access_key",
                    "aws_configuration_set")
    }

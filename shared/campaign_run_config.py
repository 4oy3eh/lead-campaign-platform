#!/usr/bin/env python3
"""
CampaignRunConfig — frozen snapshot of all settings for a single campaign run.

Built once at launch/queue time from a specific profile. Workers receive this
object and never read from live config managers, so mid-session profile switches
cannot affect a campaign that has already been started or scheduled.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Optional

from shared.paths import get_app_data_dir
from shared.campaign_settings import (
    DEFAULT_EMAIL_SUBJECT as _DEFAULT_EMAIL_SUBJECT,
)
from shared.campaign_settings import (
    BACKEND_SES,
    EMAIL_SUBJECT,
    LEAD_MODE,
    MAIL_BACKEND,
    PDF_COUNT,
    PDF_DIRECTORY,
    SILENT_BCC,
    TERMINLINK,
    delivery_credentials,
)
from shared.ki_intro import CONFIG_KEY as KI_INTRO_CONFIG_KEY
from shared.lead_mode import DEFAULT_LEAD_MODE, allows_contact_forms

logger = logging.getLogger(__name__)

# Last-resort subject when neither the frozen snapshot nor the firm profile
# carries one.  Firm-specific values always win; global config is not consulted.
#: Re-exported: several modules import it from here. Declared with the
#: setting it belongs to, in shared/campaign_settings.py.
DEFAULT_EMAIL_SUBJECT = _DEFAULT_EMAIL_SUBJECT


@dataclass
class CampaignRunConfig:
    """Immutable snapshot of all configuration needed to run one campaign.

    Identity fields use profile_id (UUID) for DB routing and profile_name
    (human-readable directory name) for template/resource path resolution.
    Per-profile data is resolved at build time; global infrastructure settings
    (test_mode, pdf_dir, silent_bcc) are also captured once and frozen.
    """

    # --- Identity ---
    profile_id: str    # UUID for per-profile DB table routing
    profile_name: str  # Human-readable name for template / PDF resource paths

    # --- SMTP (fully resolved from profile) ---
    smtp: dict

    # --- Email content (from profile campaign section) ---
    email_subject: str
    terminlink: str
    campaign_settings: dict  # timing, delays, letter_*_days_before, etc.
    campaign_dates: dict     # {'letter_1_date': date, 'letter_2_date': date}

    # --- Contact forms (sender from profile; timing from global config) ---
    contact_forms_sender: dict    # name, email, phone, company, website
    contact_forms_timeout: int
    contact_forms_subject: str
    contact_forms_delay: int      # delay_between_forms; ignored in fast_mode

    # --- Gemini (per-profile key merged over global config) ---
    gemini_config: dict

    # --- Global infrastructure (not per-profile) ---
    # test_mode/test_email are frozen at schedule time for scheduled campaigns
    # (see resolve_test_mode) and read live for immediate ones.
    test_mode: bool
    test_email: str
    pdf_dir: str
    silent_bcc: list = field(default_factory=list)

    # --- Flags ---
    send_forms: bool = False

    # --- Lead mode of the firm, frozen at build (shared/lead_mode.py) ---
    # A campaign queued in one mode must finish in that mode even if the
    # profile is switched meanwhile, exactly like test_mode. In 'email_only'
    # the worker generates no KI-Text and submits no contact forms.
    lead_mode: str = DEFAULT_LEAD_MODE

    # --- Static per-firm attachments (absolute library paths, frozen at build) ---
    # Attached to every initial campaign email (email_1) after the PDF letters.
    static_attachments: list = field(default_factory=list)

    # --- Template snapshot (scheduled campaigns only) ---
    # Path to campaign_snapshots/<campaign_id>/ dir with frozen binary assets.
    # None for immediate (non-scheduled) campaigns → workers use live profile dir.
    snapshot_dir: Optional[str] = None


def resolve_pdf_dir(config: Any) -> str:
    """Return an absolute PDF output directory path.

    Resolves relative paths (e.g. ``"data/pdfs"``) against the portable app
    data directory so PDFs always land next to the .exe, regardless of CWD.
    Absolute paths are returned unchanged.

    The single implementation: this existed three times, in this module, in
    ``main_window`` and in ``FollowupScheduledWorker``, each reading the key
    its own way.

    Args:
        config: The app's ConfigManager.

    Returns:
        An absolute path, as a string.
    """
    raw = PDF_DIRECTORY.resolve(config=config.settings)
    p = Path(raw)
    return str(p if p.is_absolute() else get_app_data_dir() / p)


def resolve_test_mode(campaign_settings: dict, config_manager: Any) -> tuple[bool, str]:
    """Return the (test_mode, test_email) pair this run must use.

    Scheduled campaigns freeze both values into ``campaign_settings`` when the
    user schedules them, because the run happens hours or days later and the
    global switch may have been flipped meanwhile.  Freezing protects both
    directions: a campaign planned in Test Mode must never go out to real
    recipients, and a production campaign must never be silently diverted to
    the test address.

    Immediate campaigns carry no frozen key and read the live setting, which
    is what the user just saw in the UI.

    Args:
        campaign_settings: Per-run settings; may hold frozen ``test_mode`` /
            ``test_email`` keys.
        config_manager: ConfigManager for the live fallback.

    Returns:
        Tuple of (test_mode enabled, test recipient address).
    """
    live_mode = config_manager.settings.test_mode.enabled
    live_email = config_manager.settings.test_mode.test_email

    frozen = campaign_settings.get("test_mode")
    if frozen is None:
        return live_mode, live_email

    test_mode = bool(frozen)
    test_email = campaign_settings.get("test_email") or live_email
    if test_mode != live_mode:
        logger.warning(
            "Campaign runs with frozen test_mode=%s while the global setting is "
            "now %s — honoring the value captured when it was scheduled.",
            test_mode,
            live_mode,
        )
    return test_mode, test_email


def build_smtp_config(profile_data: dict, config_manager: Any) -> dict:
    """Map a profile's ``smtp`` section to the worker-facing ``smtp_*`` shape.

    For SENDING only. Where that profile's replies are read from is answered by
    ``shared.reply_mailbox.resolve_for_profile`` from the same profile dict.

    Workers and ``shared.smtp_sender.smtp_send`` expect keys ``smtp_host``,
    ``smtp_user`` etc., while profile.json stores ``host``, ``user`` etc.

    Args:
        profile_data: Result of ``ProfileManager.load_profile()``.
        config_manager: ConfigManager (for the global silent_bcc fallback).

    Returns:
        SMTP config dict ready to pass to email/followup workers.
    """
    smtp_raw = profile_data.get("smtp", {})
    return {
        "smtp_host": smtp_raw.get("host"),
        "smtp_port": smtp_raw.get("port"),
        "smtp_user": smtp_raw.get("user") or smtp_raw.get("username"),
        "smtp_password": smtp_raw.get("password"),
        "from_email": smtp_raw.get("from_email"),
        "from_name": smtp_raw.get("from_name"),
        "silent_bcc": SILENT_BCC.resolve(
            profile=profile_data, config=config_manager.settings
        ),
        # Which transport actually sends, plus what Amazon SES needs to do it.
        # App-wide, never per profile: an AWS key authorises the account rather
        # than a mailbox, so all profiles share one set and one switch moves
        # them together. Under "ses_api" the smtp_* keys above go unused for
        # sending but stay in use as the reply mailbox — see
        # shared.reply_mailbox, rung 3.
        "backend": MAIL_BACKEND.resolve(config=config_manager.settings),
        **delivery_credentials(config_manager),
    }


def build_campaign_run_config(
    profile_name: str,
    profile_manager: Any,
    config_manager: Any,
    campaign_settings: dict,
    campaign_dates: dict,
    send_forms: bool,
    snapshot_dir: Optional[str] = None,
) -> CampaignRunConfig:
    """Build a fully-resolved CampaignRunConfig from a named profile.

    Reads profile.json once, then falls back to global config only for
    settings that are genuinely not per-profile (test_mode, pdf_dir, etc.).

    Args:
        profile_name: Human-readable profile directory name.
        profile_manager: ProfileManager instance.
        config_manager: ConfigManager instance.
        campaign_settings: Timing/delay settings dict (letter_*_days_before, etc.).
        campaign_dates: {'letter_1_date': date, 'letter_2_date': date}.
        send_forms: Whether to submit contact forms alongside emails.

    Returns:
        Fully populated CampaignRunConfig ready to pass to the orchestrator.

    Raises:
        ProfileUnreadable: The run must not start.
    """
    profile_id = profile_manager.get_profile_id(profile_name)
    profile_data = profile_manager.load_profile_for_sending(profile_name)

    # SMTP — always from the campaign's own profile
    smtp_config = build_smtp_config(profile_data, config_manager)

    # Run (frozen at schedule time) → firm (profile.json) → app (config.json)
    # → default. Each setting declares its own layers and its own idea of
    # "unset" in shared/campaign_settings.py, because they genuinely differ:
    # an empty terminlink is an answer, a pdf_count of 0 is an answer, and
    # neither the subject nor the booking link may ever be taken from the app
    # layer, which mirrors whichever profile happens to be active.
    app_config = config_manager.settings
    layers = {"run": campaign_settings, "profile": profile_data, "config": app_config}

    email_subject = EMAIL_SUBJECT.resolve(**layers)
    terminlink = TERMINLINK.resolve(**layers)
    pdf_count = PDF_COUNT.resolve(**layers)
    lead_mode = LEAD_MODE.resolve(**layers)
    # A contact form is a page on the company website, so a firm that does not
    # work with websites cannot submit one. Forced here rather than in the UI
    # alone: this is the one place every launch path passes through.
    send_forms = bool(send_forms) and allows_contact_forms(lead_mode)

    # Enrich campaign_settings with profile-specific values so callers don't
    # need to merge separately.  The resolved values go LAST: the dict and the
    # dataclass fields must agree, otherwise the PDF generator (which reads the
    # dict) and the email body (which reads the fields) can disagree on the
    # subject or the terminlink of the very same run.
    enriched_settings = {
        **campaign_settings,
        "email_subject": email_subject,
        "terminlink": terminlink,
        "pdf_count": pdf_count,
        "lead_mode": lead_mode,
    }

    # Static per-firm attachments — resolve the profile's chosen library files
    # to absolute paths now, so the set is frozen for this run (scheduled too).
    static_attachments = profile_manager.get_attachment_paths(profile_name)

    # Contact-form sender — from the profile's "sender" section (same data
    # that apply_profile() writes into contact_forms.sender in global config).
    contact_sender = profile_data.get("sender", {})

    # Contact-form timing — these are global (not per-profile) config values.
    forms_timeout = app_config.contact_forms.request_timeout
    forms_subject = app_config.contact_forms.form_subject
    forms_delay = app_config.contact_forms.delay_between_forms

    # Test vs production — frozen value for scheduled runs, live for immediate
    test_mode, test_email = resolve_test_mode(campaign_settings, config_manager)
    # A form goes to the firm itself, never to the test address. Forced here
    # like the lead mode above: a scheduled row may ask for forms without a
    # frozen test_mode, and then the live switch decides.
    if send_forms and test_mode:
        logger.info(f"Test Mode: contact forms are off for the run of '{profile_name}'")
        send_forms = False

    # Gemini — the prompt files and the phrase. The keys are not part of a
    # run: every run uses the process-wide LLM entry list, where an old
    # per-profile key is one more entry (ProfileManager.profile_gemini_keys).
    gemini_config = app_config.gemini.model_dump()

    # KI-Text opening phrase: a phrase set on the profile wins over the
    # global one, an unset profile follows the global.
    intro_phrase = profile_manager.get_ki_intro_phrase(profile_name)
    if intro_phrase:
        gemini_config[KI_INTRO_CONFIG_KEY] = intro_phrase

    logger.debug(
        f"CampaignRunConfig built for '{profile_name}': "
        f"subject={email_subject!r}, terminlink={terminlink!r}"
    )
    # INFO, not debug: providers reject a MAIL FROM the authenticated mailbox
    # does not own, and the log has to show both halves of that pair for the
    # rejection to be readable at all. Customer logs run at INFO.
    #
    # Which halves matter depends on the backend. SES authorises a verified
    # identity and never sees the SMTP login, so logging that login there
    # would point at the wrong thing entirely when a send is refused.
    if smtp_config.get("backend") == BACKEND_SES:
        logger.info(
            f"Delivery for '{profile_name}': Amazon SES in "
            f"{smtp_config.get('aws_region') or '(no region)'} "
            f"from={smtp_config.get('from_email')!r}"
        )
    else:
        logger.info(
            f"Delivery for '{profile_name}': SMTP "
            f"from={smtp_config.get('from_email')!r} via user={smtp_config.get('smtp_user')!r} "
            f"on {smtp_config.get('smtp_host')}:{smtp_config.get('smtp_port')}"
        )

    return CampaignRunConfig(
        profile_id=profile_id,
        profile_name=profile_name,
        smtp=smtp_config,
        email_subject=email_subject,
        terminlink=terminlink,
        campaign_settings=enriched_settings,
        campaign_dates=campaign_dates,
        contact_forms_sender=contact_sender,
        contact_forms_timeout=forms_timeout,
        contact_forms_subject=forms_subject,
        contact_forms_delay=forms_delay,
        gemini_config=gemini_config,
        test_mode=test_mode,
        test_email=test_email,
        pdf_dir=resolve_pdf_dir(config_manager),
        silent_bcc=SILENT_BCC.resolve(profile=profile_data, config=app_config),
        send_forms=send_forms,
        lead_mode=lead_mode,
        static_attachments=static_attachments,
        snapshot_dir=snapshot_dir,
    )

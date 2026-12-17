"""Every setting in config.json: its type and its default, one model per section.

Pure data, no file access: ``config_manager.ConfigManager`` loads and saves
the file and passes it through :class:`AppConfig`. The models check types
only. Ranges and allowed names are checked where a setting is used, so a new
model name or backend never needs a change here.
"""

from __future__ import annotations

import uuid
from collections.abc import Iterable
from typing import Any

from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    ValidationError,
    ValidationInfo,
    field_validator,
)

from shared.ki_intro import DEFAULT_KI_INTRO
from shared.lead_mode import DEFAULT_LEAD_MODE
from shared.llm.catalog import default_model


class ConfigSection(BaseModel):
    """Base of all sections.

    Unknown keys are kept, so a file written by a newer version survives a
    save. They cannot be assigned from code and never appear in ``repr()``,
    because nothing says which of them are secret. ``null`` means the default.

    A section is one object for the lifetime of the config, so code may hold
    on to it: assigning a section updates the existing one. Every change swaps
    a complete dict in, so a thread that reads meanwhile never sees half of it.
    """

    model_config = ConfigDict(
        extra="allow",
        validate_assignment=True,
        coerce_numbers_to_str=True,
        hide_input_in_errors=True,
    )

    @field_validator("*", mode="before")
    @classmethod
    def _null_is_the_default(cls, value: Any, info: ValidationInfo) -> Any:
        if value is None:
            return cls.model_fields[info.field_name].get_default(call_default_factory=True)
        return value

    def __setattr__(self, name: str, value: Any) -> None:
        """Assign a declared setting; a typo must not create a new one."""
        if name not in type(self).model_fields:
            raise AttributeError(f"{type(self).__name__} has no setting {name!r}")
        section = self.__dict__.get(name)
        if isinstance(section, ConfigSection):
            section._take_over(getattr(type(self).model_validate({name: value}), name))
        else:
            super().__setattr__(name, value)

    def _extras(self) -> dict[str, Any]:
        """The unknown keys of the file.

        pydantic types ``model_extra`` as optional because it is None for a
        model without ``extra="allow"``; every section allows extras.
        """
        extras = self.model_extra
        assert extras is not None, "ConfigSection sets extra='allow'"
        return extras

    def _take_over(self, other: ConfigSection) -> None:
        """Become equal to *other*, keeping the identity of every subsection."""
        values = dict(other.__dict__)
        for name, value in values.items():
            if isinstance(value, ConfigSection):
                values[name] = self.__dict__[name]
                values[name]._take_over(value)
        object.__setattr__(self, "__dict__", values)
        object.__setattr__(self, "__pydantic_extra__", dict(other._extras()))

    def child(self, name: str) -> Any:
        """A setting or an unknown key of the file; None when there is neither."""
        return getattr(self, name) if name in type(self).model_fields else self._extras().get(name)

    def put(self, name: str, value: Any) -> None:
        """Set a setting or, unlike assignment, an unknown key.

        Raises:
            ValidationError: *value* has the wrong type for a declared setting.
        """
        if name in type(self).model_fields:
            setattr(self, name, value)
        else:
            object.__setattr__(self, "__pydantic_extra__", {**self._extras(), name: value})

    def __repr_args__(self) -> Iterable[tuple[str | None, Any]]:
        """The declared, non-secret settings."""
        declared = type(self).model_fields
        return [(name, value) for name, value in super().__repr_args__() if name in declared]


class SmtpConfig(ConfigSection):
    """Mirror of the active profile's mailbox (``ProfileManager.apply_profile``)."""

    host: str = ""
    port: int = 587
    imap_port: int = 993
    user: str = ""
    password: str = Field("", repr=False)
    from_email: str = ""
    from_name: str = ""
    #: A list, or one string with separators (shared.smtp_sender.normalize_bcc).
    silent_bcc: list[str] | str = []
    # The firm's own reply mailbox (shared.reply_mailbox).
    imap_host: str = ""
    imap_user: str = ""
    imap_password: str = Field("", repr=False)


class CampaignConfig(ConfigSection):
    """Sending schedule and letters, partly mirrored from the active profile."""

    delay_between_emails: int = 120
    work_hours_start: int = 9
    work_hours_end: int = 17
    letter_1_days_before: int = 14
    letter_2_days_before: int = 7
    followup_reminder_days: int = 7
    email_subject: str = "Zusammenarbeit und Vereinbarung eines Zoom-Meetings"
    terminlink: str = ""
    pdf_count: int = 2
    #: See shared.lead_mode.
    lead_mode: str = DEFAULT_LEAD_MODE
    send_forms_enabled: bool = True
    #: ISO dates the user picked by hand; None follows ``letter_*_days_before``.
    letter_1_date: str | None = None
    letter_2_date: str | None = None


class DatabaseConfig(ConfigSection):
    """PostgreSQL connection."""

    postgres_host: str = "localhost"
    postgres_port: int = 5432
    postgres_database: str = "lead_campaign"
    postgres_user: str = "postgres"
    postgres_password: str = Field("", repr=False)


class OutputConfig(ConfigSection):
    """Where generated files go."""

    pdf_directory: str = "data/pdfs"


class TestModeConfig(ConfigSection):
    """Redirects every mail to one address. On unless the file says otherwise."""

    enabled: bool = True
    test_email: str = ""


def _new_entry_id() -> str:
    return str(uuid.uuid4())


class LlmEntry(ConfigSection):
    """One entry of the AI list: provider, key, model and the user's name for it."""

    #: Stable id of the entry in the settings (a UUID); never the key.
    id: str = Field(default_factory=_new_entry_id)
    #: ``"gemini"``, ``"openai"`` or ``"claude"``.
    provider: str = "gemini"
    api_key: str = Field("", repr=False)
    #: A model id of the catalog (shared.llm.catalog) or a newer one typed in.
    model: str = ""
    label: str = ""


class LlmConfig(ConfigSection):
    """The ordered AI entry list (shared.llm.failover), the request timeout, the privacy filter."""

    entries: list[LlmEntry] = []
    #: Seconds one AI request may take.
    timeout: int = 60
    #: Remove names, email addresses and phone numbers from website text
    #: before every AI request (shared.llm.pii). Off: nothing is removed.
    privacy_filter: bool = True


class GeminiConfig(ConfigSection):
    """AI paragraph and enrichment batches (the keys live in ``llm.entries``)."""

    prompt_file: str = "prompts/ki_personalization.txt"
    language_override_file: str = "prompts/ki_language_override.txt"
    intro_override_file: str = "prompts/ki_intro_override.txt"
    intro_phrase: str = DEFAULT_KI_INTRO
    requests_per_minute: int = 0
    parallel_workers: int = 8
    batch_auto_enabled: bool = False
    batch_limit: int = 20000
    batch_scrape_workers: int = 24
    batch_chunk_requests: int = 150
    batch_chunk_mb: int = 4


class WzConfig(ConfigSection):
    """WZ 2025 and contacts pipeline (AI Enricher tab)."""

    #: "standard" (``judge_model`` and prompt V4) or "short" (the compact
    #: prompt on the model of batch.JUDGE_PROFILES["short"]).
    judge_profile: str = "standard"
    #: Won the blind Overture check against 2.5-flash-lite 27 to 17 of 60
    #: disputed sites.
    judge_model: str = "gemini-3.1-flash-lite"
    thinking_level: str = "minimal"
    max_output_tokens: int = 2048
    top_k: int = 10
    contacts: bool = True
    contacts_model: str = default_model("gemini")
    budget_usd: float = 50.0
    #: The Gemini key's tier (1, 2, 3), which caps the batch queue, or "auto":
    #: start at Tier 1 and find the real tier (Google upgrades the account by
    #: itself: Tier 2 at $100 paid + 3 days, Tier 3 at $1,000 + 30).
    batch_tier: int | str = "auto"
    crawl_chunk: int = 2000
    crawl_workers: int = 6
    #: Reload the campaign data once the running analysis filled this many
    #: companies, or after ``refresh_minutes`` when it filled any.
    refresh_after_companies: int = 10000
    refresh_minutes: float = 30
    #: How often the WZ codes may be read again while the analysis runs.
    codes_refresh_minutes: float = 10
    #: The one-time notice that profiles restricted by the retired AI
    #: categories now select every industry (shared.retired_ai_categories).
    retired_ai_warning_shown: bool = False


class FormSenderConfig(ConfigSection):
    """Who a contact form is sent by; mirror of the active profile."""

    name: str = ""
    email: str = ""
    phone: str = ""
    company: str = ""
    website: str = ""


class ContactFormsConfig(ConfigSection):
    """Submitting contact forms on company websites."""

    delay_between_forms: int = 120
    request_timeout: int = 30
    form_subject: str = "Anfrage / Kontakt"
    sender: FormSenderConfig = Field(default_factory=FormSenderConfig)


class UiConfig(ConfigSection):
    """Look and language."""

    #: "de" or "en"; None follows the operating system.
    language: str | None = None
    theme: str = "dark"


class CompanyConfig(ConfigSection):
    """Mirror of the active profile's window title."""

    app_title: str = "Lead Campaign Platform"


class MonitoringConfig(ConfigSection):
    """Copies of outgoing mail for firms without a ``silent_bcc`` of their own."""

    silent_bcc: list[str] | str = []


class MailConfig(ConfigSection):
    """App-wide reply mailbox and the periodic reply watch.

    The mailbox is an optional override of where the firms' answers are read
    from (shared.reply_mailbox). Empty is the normal case: the SMTP login's
    own mailbox. Kept out of ``smtp``, which is overwritten on every profile
    switch.
    """

    imap_host: str = ""
    imap_user: str = ""
    imap_password: str = Field("", repr=False)
    watch_enabled: bool = True
    watch_interval_minutes: int = 15


class DeliveryConfig(ConfigSection):
    """Which transport sends the mail, and the Amazon SES account.

    App-wide: an AWS key authorises the account, not a mailbox. Under
    "ses_api" each profile's SMTP login stays in use as its reply mailbox.
    An unknown backend name means SMTP
    (shared.campaign_settings.normalize_mail_backend).
    """

    backend: str = "smtp"
    aws_region: str = ""
    aws_access_key_id: str = Field("", repr=False)
    aws_secret_access_key: str = Field("", repr=False)
    #: Optional SES configuration set; keeps the metrics of several senders
    #: on one account apart.
    aws_configuration_set: str = ""
    #: Hard bounces that stop every mail session, and how many sends the share
    #: needs before it means anything (controllers.ses_account_guard).
    bounce_pause_percent: float = 4
    bounce_pause_min_sent: int = 50


class PdfConfig(ConfigSection):
    """Letter margins; mirror of the active profile."""

    margin_left_mm: float = 25.0
    margin_right_mm: float = 20.0
    margin_top_p1_mm: float = 50.0
    margin_top_p2_mm: float = 25.0
    margin_bottom_mm: float = 28.0
    address_gap_mm: float = 28.0


class EnrichmentConfig(ConfigSection):
    """AI enrichment."""

    recheck_days: int = 120


class FollowupConfig(ConfigSection):
    """Scheduled followups."""

    #: Latest clock time a scheduled followup may still go out (HH:MM).
    latest_send_time: str = "18:00"
    #: The brake. False stops every followup send app-wide, including ones
    #: already scheduled: the scheduler stops offering them and stops marking
    #: the ones whose window passed as missed, so nothing is consumed while it
    #: is off and everything resumes when it is switched back on.
    sending_enabled: bool = True


class DiscoveryConfig(ConfigSection):
    """Company discovery."""

    model: str = "gemini-pro-latest"
    llm_timeout: int = 180
    thinking_budget: int = 512
    fetch_timeout: int = 15
    parallel_fetch: int = 8
    enrich_parallel: int = 4


class EmailImportConfig(ConfigSection):
    """Website lookups of the e-mail lead import."""

    fetch_timeout: int = 15
    parallel_fetch: int = 8


class ExtractorConfig(ConfigSection):
    """Website text extraction (enrichment.site_extractor.models.ExtractConfig)."""

    use_playwright: bool = False
    fetch_timeout: int = 20
    signal_threshold_words: int = 5
    render_threshold_words: int = 15
    max_target_pages: int = 4
    max_leistungen_words: int = 800
    max_section_chars: int = 6000
    cache_ttl_days: int = 30
    drop_home_when_covered: bool = False


class FormsAutoStopConfig(ConfigSection):
    """State of the contact forms' daily auto-stop."""

    #: ISO date of the last stop, so a restart does not fire it again.
    triggered_date: str = ""


class AppConfig(ConfigSection):
    """The whole config.json."""

    smtp: SmtpConfig = Field(default_factory=SmtpConfig)
    campaign: CampaignConfig = Field(default_factory=CampaignConfig)
    database: DatabaseConfig = Field(default_factory=DatabaseConfig)
    output: OutputConfig = Field(default_factory=OutputConfig)
    test_mode: TestModeConfig = Field(default_factory=TestModeConfig)
    llm: LlmConfig = Field(default_factory=LlmConfig)
    gemini: GeminiConfig = Field(default_factory=GeminiConfig)
    wz: WzConfig = Field(default_factory=WzConfig)
    contact_forms: ContactFormsConfig = Field(default_factory=ContactFormsConfig)
    ui: UiConfig = Field(default_factory=UiConfig)
    company: CompanyConfig = Field(default_factory=CompanyConfig)
    monitoring: MonitoringConfig = Field(default_factory=MonitoringConfig)
    mail: MailConfig = Field(default_factory=MailConfig)
    delivery: DeliveryConfig = Field(default_factory=DeliveryConfig)
    pdf: PdfConfig = Field(default_factory=PdfConfig)
    enrichment: EnrichmentConfig = Field(default_factory=EnrichmentConfig)
    followup: FollowupConfig = Field(default_factory=FollowupConfig)
    discovery: DiscoveryConfig = Field(default_factory=DiscoveryConfig)
    email_import: EmailImportConfig = Field(default_factory=EmailImportConfig)
    extractor: ExtractorConfig = Field(default_factory=ExtractorConfig)
    #: Saved campaign filters, keyed by profile UUID.
    email_filters: dict[str, Any] = {}
    #: Legacy: the filters of a profile that never saved its own (SendingTab).
    email_filter: dict[str, Any] = {}
    forms_auto_stop: FormsAutoStopConfig = Field(default_factory=FormsAutoStopConfig)
    first_run_completed: bool = False
    active_profile: str = "default"


#: What a setting must hold, by the first word of pydantic's error type
#: (``int_parsing``, ``model_type``, ...).
_EXPECTED = {
    "int": "integer",
    "float": "number",
    "bool": "boolean",
    "string": "text",
    "list": "list",
    "dict": "section",
    "model": "section",
}
#: For a setting with two types pydantic appends the type it tried to the path.
_UNION_MEMBERS = ("int", "str", "list[str]")


def wrong_types(error: ValidationError) -> dict[str, str]:
    """Name the settings an :class:`AppConfig` refused, never their values.

    Args:
        error: From ``AppConfig.model_validate``.

    Returns:
        Key path (``"smtp.port"``; empty for the whole file) to the expected
        kind: ``integer``, ``number``, ``boolean``, ``text``, ``list`` or
        ``section``.
    """
    found: dict[str, str] = {}
    for item in error.errors(include_input=False, include_url=False, include_context=False):
        key = ".".join(str(part) for part in item["loc"] if part not in _UNION_MEMBERS)
        found.setdefault(key, _EXPECTED[item["type"].split("_")[0]])
    return found

#!/usr/bin/env python3
"""Tests for the per-profile lead mode (shared/lead_mode.py) and its effects.

Three layers, none of which need Qt or a database:

1. the accessor itself — every unknown value must degrade to the strict default;
2. the filter engine — the relaxed mode may only ever ADD companies, and the
   rule cache must notice the switch;
3. the campaign snapshot — a queued run keeps the mode it was created with, and
   contact forms are impossible without websites.

Run:
    python -m pytest test/test_lead_mode.py -v
"""

import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import pytest  # noqa: E402

from database.columnar_store import CompanyColumnStore  # noqa: E402
from database.filter_engine import (  # noqa: E402
    CompanyRecord,
    EngineParams,
    FilterEngine,
    _rule_params_hash,
)
from database.filter_params import CampaignFilterParams  # noqa: E402
from shared.lead_mode import (  # noqa: E402
    DEFAULT_LEAD_MODE,
    LEAD_MODE_EMAIL_ONLY,
    LEAD_MODE_WEBSITE,
    allows_contact_forms,
    allows_ki_text,
    from_profile,
    is_email_only,
    is_valid,
    normalize,
    requires_website,
)
from shared.person_name import gendered_salutation  # noqa: E402


# =============================================================================
# The accessor
# =============================================================================

@pytest.mark.parametrize("value", [
    None, "", "  ", "nonsense", "Website ", True, False, 0, 1, [], {},
])
def test_unknown_values_fall_back_to_the_strict_default(value):
    # A corrupt or mistyped value must never be the one that starts mailing
    # companies nobody looked at.
    assert normalize(value) == DEFAULT_LEAD_MODE == LEAD_MODE_WEBSITE


@pytest.mark.parametrize("value,expected", [
    ("website", LEAD_MODE_WEBSITE),
    ("email_only", LEAD_MODE_EMAIL_ONLY),
    ("EMAIL_ONLY", LEAD_MODE_EMAIL_ONLY),
    ("  email_only  ", LEAD_MODE_EMAIL_ONLY),
])
def test_known_values_survive_normalisation(value, expected):
    assert normalize(value) == expected


def test_is_valid_is_strict_where_normalize_is_forgiving():
    # The importer uses is_valid() to complain; everything else uses
    # normalize() to stay safe.
    assert is_valid("email_only")
    assert not is_valid("Website (normal)")
    assert not is_valid(None)


def test_capabilities_follow_the_mode():
    assert requires_website(LEAD_MODE_WEBSITE)
    assert allows_ki_text(LEAD_MODE_WEBSITE)
    assert allows_contact_forms(LEAD_MODE_WEBSITE)

    assert not requires_website(LEAD_MODE_EMAIL_ONLY)
    assert not allows_ki_text(LEAD_MODE_EMAIL_ONLY)
    assert not allows_contact_forms(LEAD_MODE_EMAIL_ONLY)
    assert is_email_only(LEAD_MODE_EMAIL_ONLY)


def test_from_profile_handles_a_profile_written_before_the_setting_existed():
    assert from_profile({}) == LEAD_MODE_WEBSITE
    assert from_profile({"campaign": {}}) == LEAD_MODE_WEBSITE
    assert from_profile({"campaign": {"lead_mode": "email_only"}}) == LEAD_MODE_EMAIL_ONLY


# =============================================================================
# The filter engine
# =============================================================================

def _record(company_id: int, *, email="a@b.de", website="https://b.de",
            junk=False) -> CompanyRecord:
    """Return a minimal record; only the fields the base rule reads vary."""
    return CompanyRecord(
        id=company_id, email=email, website=website,
        ceo_name="Anna Schmidt", ceo_gender="Frau", country="DE",
        plz="10115", city="Berlin", industry="Beratung",
        industry_ai_category="", industry_ai_subcategory="",
        phone="", address_key=f"10115|berlin|weg{company_id}", source="test",
        junk=junk, has_form_ready=False, name=f"Firma {company_id}",
    )


class _FakeDB:
    """Duck-typed DB manager over in-memory records."""

    def __init__(self, records):
        self._records = {r.id: r for r in records}

    @property
    def filter_data(self):
        """This fake also plays the ``db.filter_data`` repository."""
        return self

    def load_filter_data(self):
        return dict(self._records)

    def load_filter_data_columnar(self):
        return CompanyColumnStore.from_records(self.load_filter_data())

    def load_sent_history(self, profile_id):
        return {}

    def load_sent_history_all_profiles(self):
        return {}


def _engine(records) -> FilterEngine:
    engine = FilterEngine()
    engine.load(_FakeDB(records), profile_id="p1")
    return engine


def _params(require_website: bool) -> EngineParams:
    return EngineParams(
        campaign_type='email', profile_id='p1',
        require_ceo=False, require_website=require_website,
        exclude_contacted_months=None,
    )


_MIXED = [
    _record(1),                                   # website + email
    _record(2, website=""),                       # e-mail only
    _record(3, website="", email=""),             # unusable either way
    _record(4, website="", junk=True),            # junk stays out
]


def test_website_is_required_by_default():
    engine = _engine(_MIXED)
    engine.recompute_all(_params(require_website=True))
    assert set(engine.get_included()) == {1}


def test_email_only_mode_admits_companies_without_a_website():
    engine = _engine(_MIXED)
    engine.recompute_all(_params(require_website=False))
    assert set(engine.get_included()) == {1, 2}


def test_email_only_mode_still_needs_an_email():
    engine = _engine(_MIXED)
    engine.recompute_all(_params(require_website=False))
    assert 3 not in engine.get_included()


def test_junk_websites_stay_excluded_in_both_modes():
    # Dropping the website REQUIREMENT is not the same as trusting a domain
    # already judged an aggregator: its mailbox is not the company's.
    engine = _engine(_MIXED)
    engine.recompute_all(_params(require_website=False))
    assert 4 not in engine.get_included()


def test_the_relaxed_mode_never_removes_a_company():
    engine = _engine(_MIXED)
    engine.recompute_all(_params(require_website=True))
    strict = set(engine.get_included())
    engine.recompute_all(_params(require_website=False))
    relaxed = set(engine.get_included())
    assert strict <= relaxed


def test_switching_the_mode_on_one_engine_changes_the_result():
    # The base rule used to hash to an empty key, so the second recompute
    # served the first mask from cache and the screen never moved.
    engine = _engine(_MIXED)
    engine.recompute_all(_params(require_website=True))
    before = engine.count()
    engine.recompute_all(_params(require_website=False))
    assert engine.count() > before


def test_the_base_rule_cache_key_depends_on_the_mode():
    assert (
        _rule_params_hash('base_email', _params(require_website=True))
        != _rule_params_hash('base_email', _params(require_website=False))
    )


def test_the_flag_travels_from_the_filter_dict_into_the_engine():
    # get_filters() feeds both the counter and Load; a dropped key there
    # would make Load return a different set than the count promised.
    params = EngineParams.from_filter_widget(
        {"require_website": False}, campaign_type='email', profile_id='p1'
    )
    assert params.require_website is False
    assert EngineParams.from_filter_widget(
        {}, campaign_type='email', profile_id='p1'
    ).require_website is True


def test_the_sql_filter_params_carry_the_flag_too():
    assert CampaignFilterParams.from_filters_dict({}).require_website is True
    assert CampaignFilterParams.from_filters_dict(
        {"require_website": False}
    ).require_website is False


# =============================================================================
# The campaign snapshot
# =============================================================================

def _run_config(profile_campaign: dict, campaign_settings: dict, send_forms: bool):
    """Build a run config, reusing the fixtures of the run-config test module."""
    from shared.campaign_run_config import build_campaign_run_config
    from test.test_campaign_run_config import (
        DATES,
        GLOBAL_CONFIG,
        PROFILE,
        FakeConfigManager,
        FakeProfileManager,
    )

    profile = {**PROFILE, "campaign": {**PROFILE["campaign"], **profile_campaign}}
    # Test Mode would turn the forms off too (test_test_mode_forms.py).
    return build_campaign_run_config(
        profile_name="Firma",
        profile_manager=FakeProfileManager(profile),
        config_manager=FakeConfigManager({**GLOBAL_CONFIG, "test_mode": {"enabled": False}}),
        campaign_settings=campaign_settings,
        campaign_dates=DATES,
        send_forms=send_forms,
    )


def test_the_run_takes_the_mode_from_the_profile():
    cfg = _run_config({"lead_mode": "email_only"}, {}, send_forms=False)
    assert cfg.lead_mode == LEAD_MODE_EMAIL_ONLY
    assert cfg.campaign_settings["lead_mode"] == LEAD_MODE_EMAIL_ONLY


def test_a_frozen_mode_outlives_a_profile_switch():
    # The campaign was queued in e-mail-only mode; the profile has since been
    # set back. The run must still be the one that was scheduled.
    cfg = _run_config(
        {"lead_mode": "website"}, {"lead_mode": "email_only"}, send_forms=False
    )
    assert cfg.lead_mode == LEAD_MODE_EMAIL_ONLY


def test_contact_forms_are_impossible_without_websites():
    cfg = _run_config({"lead_mode": "email_only"}, {}, send_forms=True)
    assert cfg.send_forms is False


def test_contact_forms_survive_in_the_normal_mode():
    cfg = _run_config({"lead_mode": "website"}, {}, send_forms=True)
    assert cfg.send_forms is True


def test_a_profile_without_the_key_runs_in_the_strict_mode():
    from test.test_campaign_run_config import PROFILE

    profile = {**PROFILE, "campaign": dict(PROFILE["campaign"])}
    profile["campaign"].pop("lead_mode", None)
    from shared.campaign_run_config import build_campaign_run_config
    from test.test_campaign_run_config import (
        DATES,
        GLOBAL_CONFIG,
        FakeConfigManager,
        FakeProfileManager,
    )

    cfg = build_campaign_run_config(
        profile_name="Firma",
        profile_manager=FakeProfileManager(profile),
        config_manager=FakeConfigManager({**GLOBAL_CONFIG, "test_mode": {"enabled": False}}),
        campaign_settings={},
        campaign_dates=DATES,
        send_forms=True,
    )
    assert cfg.lead_mode == LEAD_MODE_WEBSITE
    assert cfg.send_forms is True


# =============================================================================
# Salutation: an unknown gender is never guessed
# =============================================================================

@pytest.mark.parametrize("gender,expected", [
    ("Herr", "Sehr geehrter Herr"),
    ("Frau", "Sehr geehrte Frau"),
    ("", None),
    (None, None),
    ("divers", None),
    ("m", None),
])
def test_gendered_salutation_only_answers_for_the_two_stored_values(gender, expected):
    assert gendered_salutation(gender) == expected


def _greeting(company: dict) -> dict:
    """Run EmailWorker._build_greeting unbound over a plain dict."""
    from types import SimpleNamespace

    from workers.email_worker import EmailWorker

    worker = SimpleNamespace(campaign_dates={}, settings={}, _pdf_count=lambda: 2)
    EmailWorker._build_greeting(worker, company)
    return company


def test_a_known_name_without_a_gender_is_addressed_neutrally():
    # Reachable whenever require_ceo is off — the norm in e-mail-only mode.
    # Guessing "Herr" here calls every woman with an unfilled gender a man.
    company = _greeting({"ceo_name": "Kim Schmidt", "ceo_last_name": "Schmidt",
                         "firma": "Muster GmbH"})
    assert company["anrede_line"] == "Sehr geehrte Damen und Herren,"
    assert "Herr" not in company["anrede_short"]


def test_a_known_name_with_a_gender_is_still_addressed_by_name():
    company = _greeting({"ceo_name": "Anna Schmidt", "ceo_last_name": "Schmidt",
                         "ceo_gender": "Frau", "firma": "Muster GmbH"})
    assert company["anrede_line"] == "Sehr geehrte Frau Schmidt,"
    assert company["anrede_short"] == "Frau Schmidt"


# =============================================================================
# The pre-launch summary (counts over THIS run, not over the database)
# =============================================================================

def _summarise(companies, templates=None):
    from ui.dialogs.email_only_warning_dialog import summarise_email_only_run

    return summarise_email_only_run(companies, templates)


def test_the_summary_counts_what_each_company_lacks():
    summary = _summarise([
        {"website": "https://a.de", "ceo_name": "Anna Schmidt",
         "ceo_gender": "Frau", "strasse": "Weg 1", "plz": "10115", "ort": "Berlin"},
        {"website": "", "ceo_name": "", "ceo_gender": "",
         "strasse": "", "plz": "", "ort": ""},
        {"website": "https://c.de", "ceo_name": "Kim Schmidt",
         "ceo_gender": "", "strasse": "Weg 3", "plz": "10115", "ort": "Berlin"},
    ])
    assert summary.total == 3
    assert summary.no_website == 1
    # The complete row does not count; the nameless one and the one whose
    # gender is missing both get the neutral salutation.
    assert summary.neutral_salutation == 2
    assert summary.incomplete_address == 1


def test_the_summary_names_templates_that_contradict_the_mode():
    summary = _summarise([], {
        "email_1": "Hallo {ki_url_text}",
        "email_2": "Hallo",
        "letter_1": "Text {ki_url_text:EN}",
    })
    assert summary.ki_templates == ["email_1", "letter_1"]
    # email_1 is the one that also costs the follow-up its quote and PDFs.
    assert summary.followup_affected is True


def test_a_clean_template_set_raises_no_template_warning():
    summary = _summarise([], {"email_1": "Hallo", "letter_1": "Text"})
    assert summary.ki_templates == []
    assert summary.followup_affected is False

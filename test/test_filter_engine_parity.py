"""Parity tests: columnar FilterEngine vs the frozen set-based legacy engine.

The legacy engine (``test/legacy_filter_engine.py``, snapshot of the
pre-columnar ``database/filter_engine.py``) defines the expected semantics.
For randomized datasets and a wide grid of filter parameters, both engines
must agree on:

- ``count()``
- ``get_included()`` (exact ID lists)
- ``raw_excluded(rule)`` and ``marginal(rule)`` for every rule
- ``count_matching_plz()``

Known intentional divergences (asserted separately):

- reserved_ids / sent-history entries pointing at IDs absent from the
  companies table: the legacy engine counted such phantom IDs in
  ``marginal()``; the columnar engine ignores rows that do not exist.
  ``count()`` and ``get_included()`` were never affected either way.
"""
from __future__ import annotations

import random
from datetime import datetime, timedelta

import pytest

from database.columnar_store import CompanyColumnStore
from database.dedup_settings import DeduplicationSettings
from database.filter_engine import (
    CompanyRecord,
    EngineParams,
    FilterEngine,
)
from test.legacy_filter_engine import (
    EngineParams as LegacyParams,
    FilterEngine as LegacyEngine,
)

ALL_RULE_NAMES = [
    "base_email", "base_forms", "require_ceo", "skip_this", "skip_any",
    "geo", "industry_exclude", "same_website", "same_email", "same_ceo",
    "same_phone", "same_address", "reserved_ids",
]

_CITIES = [
    "Berlin", "München", "Hamburg", "Köln", "Frankfurt am Main",
    "Stuttgart", "Düsseldorf", "Wien", "Zürich", "",
]
_COUNTRIES = ["DE", "AT", "CH", "de", ""]
_INDUSTRIES = [
    "Bau", "Handwerk & Bau", "IT-Dienstleistungen", "Test GmbH Industrie",
    "Gastronomie", "Maschinenbau", "",
]
_AI_CATS = ["Handwerk", "IT & Software", "Bauwesen", ""]
_AI_SUBS = ["Dachdecker", "Webentwicklung", "Sanitär", ""]
_SOURCES = ["osm_de", "osm_at", "manual", "web_scrape", ""]
_CEOS = [
    "Hans Müller", "hans müller", " Hans Müller ", "Symeon Tsachouridis",
    "Anna Schmidt", "unavailable", "Unbekannt", "unknown", "",
]
_STREETS = [
    "Hauptstraße 1", "Bahnhofstr. 12", "Lange Reihe 99 Hinterhof",
    "Am Markt 3", "",
]
_PLZ = ["10115", "10117", "20095", "80331", "1010", "8001", ""]


def _make_records(seed: int, n: int = 3000) -> dict[int, CompanyRecord]:
    """Generate a randomized company dataset with heavy duplication."""
    rng = random.Random(seed)
    records: dict[int, CompanyRecord] = {}
    for i in range(n):
        cid = i * 3 + rng.randint(0, 1)  # non-contiguous, still unique & ascending
        # Shared pools force dedup groups across all key types.
        website = rng.choice([f"https://firma{rng.randint(0, n // 4)}.de", ""])
        email_base = f"info@firma{rng.randint(0, n // 3)}.de"
        email = rng.choice([email_base, email_base.upper(), "", ""])
        phone = rng.choice([f"+49 30 {rng.randint(100, 400)}", ""])
        city = rng.choice(_CITIES)
        plz = rng.choice(_PLZ)
        street = rng.choice(_STREETS)
        # Same normalisation as the DB managers' load_filter_data().
        address_key = (
            f"{plz}|{city.lower()[:20]}|{street.lower()[:20]}"
            if (plz or city) else ""
        )
        records[cid] = CompanyRecord(
            id=cid,
            email=email.strip(),
            website=website,
            ceo_name=rng.choice(_CEOS).strip(),
            ceo_gender=rng.choice(["M", "F", ""]),
            country=rng.choice(_COUNTRIES),
            plz=plz,
            city=city,
            industry=rng.choice(_INDUSTRIES),
            industry_ai_category=rng.choice(_AI_CATS),
            industry_ai_subcategory=rng.choice(_AI_SUBS),
            phone=phone,
            address_key=address_key,
            source=rng.choice(_SOURCES),
            junk=rng.random() < 0.1,
            has_form_ready=rng.random() < 0.3,
        )
    return records


def _make_sent(
    rng: random.Random, ids: list[int], share: float
) -> dict[int, datetime]:
    """Sent history over existing IDs with a spread of ages + datetime.min."""
    now = datetime.now()
    sent: dict[int, datetime] = {}
    for cid in rng.sample(ids, int(len(ids) * share)):
        bucket = rng.random()
        if bucket < 0.05:
            sent[cid] = datetime.min  # legacy sentinel for "date unknown"
        elif bucket < 0.4:
            sent[cid] = now - timedelta(days=rng.randint(0, 25))
        elif bucket < 0.8:
            sent[cid] = now - timedelta(days=rng.randint(40, 200))
        else:
            sent[cid] = now - timedelta(days=rng.randint(300, 1200))
    return sent


class FakeDB:
    """Duck-typed DB manager over in-memory records (legacy load path)."""

    def __init__(self, records, sent_this, sent_all) -> None:
        self._records = records
        self._sent_this = sent_this
        self._sent_all = sent_all

    @property
    def filter_data(self):
        """This fake also plays the ``db.filter_data`` repository."""
        return self

    def load_filter_data(self):
        return dict(self._records)

    def load_filter_data_columnar(self):
        return CompanyColumnStore.from_records(self.load_filter_data())

    def load_sent_history(self, profile_id):
        return dict(self._sent_this)

    def load_sent_history_all_profiles(self):
        return dict(self._sent_all)


def _build_pair(seed: int):
    """Return (legacy_engine, new_engine, ids) loaded from the same dataset."""
    records = _make_records(seed)
    ids = sorted(records)
    rng = random.Random(seed + 1)
    sent_this = _make_sent(rng, ids, 0.15)
    sent_all = {**_make_sent(rng, ids, 0.25), **sent_this}
    db = FakeDB(records, sent_this, sent_all)

    legacy = LegacyEngine()
    legacy.load(db, "profile-x")
    new = FilterEngine()
    new.load(db, "profile-x")
    assert legacy.is_loaded and new.is_loaded
    return legacy, new, ids


def _dedup(**kwargs) -> DeduplicationSettings:
    """Build dedup settings for a parity run.

    ``same_organisation`` defaults OFF here even though it ships ON: the
    legacy reference engine predates the rule, so leaving it enabled would
    compare the new engine against a rule the reference cannot evaluate.
    The rule's own coverage lives in ``test_org_key.py`` and
    ``test_store_snapshot.py``. Pass it explicitly to override.
    """
    kwargs.setdefault("same_organisation", False)
    return DeduplicationSettings(**kwargs)


def _dedup_variants() -> list[DeduplicationSettings | None]:
    return [
        None,
        _dedup(same_website=True),
        _dedup(same_website=False, same_email_months=0),
        _dedup(same_website=False, same_email_months=3),
        _dedup(same_website=False, same_ceo_months=0),
        _dedup(same_website=False, same_phone=True),
        _dedup(same_website=False, same_address_weeks=0),
        _dedup(same_website=False, same_address_weeks=6),
        _dedup(
            same_website=True, same_email_months=0, same_ceo_months=2,
            same_phone=True, same_address_weeks=4,
        ),
    ]


def _curated_params(ids: list[int]) -> list[dict]:
    """Hand-picked parameter sets covering every rule and edge."""
    reserved = frozenset(ids[10:60])
    cases: list[dict] = [
        # Everything off — count must equal total.
        dict(campaign_type="email", require_ceo=False,
             exclude_contacted_months=None),
        # Defaults.
        dict(campaign_type="email"),
        dict(campaign_type="forms"),
        # Sent-history exclusions.
        dict(exclude_contacted_months=0),
        dict(exclude_contacted_months=3),
        dict(exclude_contacted_months=None, exclude_contacted_any_months=0),
        dict(exclude_contacted_any_months=6),
        # Geo/industry, umlauts, case, wildcards, exact matches.
        dict(filter_countries=["DE"]),
        dict(filter_countries=["DE", "AT"]),
        dict(filter_plz_list=["10115"]),
        dict(filter_plz_list=["101__", "2%"]),
        dict(filter_plz_list=["10115", "8%"]),
        dict(filter_city_tags=["%berlin%"]),
        dict(filter_city_tags=["%münchen%", "Hamburg"]),
        dict(filter_industry_tags=["%bau%"]),
        dict(filter_industry_exclude_tags=["%test%"]),
        dict(filter_industry_tags=["%bau%"],
             filter_industry_exclude_tags=["%maschinen%"]),
        dict(filter_source_tags=["osm%"]),
        dict(filter_countries=["DE"], filter_plz_list=["1%"],
             filter_city_tags=["%berlin%"], filter_industry_tags=["%bau%"]),
        # Reserved IDs (subset of dataset).
        dict(reserved_ids=reserved),
        # Forms campaign with everything on.
        dict(campaign_type="forms", exclude_contacted_months=0,
             exclude_contacted_any_months=12, filter_countries=["DE"],
             reserved_ids=reserved),
    ]
    for dedup in _dedup_variants():
        cases.append(dict(dedup=dedup))
        cases.append(dict(campaign_type="forms", dedup=dedup))
    cases.append(dict(
        campaign_type="email", exclude_contacted_months=1,
        exclude_contacted_any_months=2, filter_countries=["DE", "CH"],
        filter_plz_list=["1%"], filter_city_tags=["%ü%"],
        filter_industry_tags=["%a%"], filter_industry_exclude_tags=["%gmbh%"],
        filter_source_tags=["%osm%"], reserved_ids=reserved,
        dedup=_dedup(
            same_website=True, same_email_months=0, same_ceo_months=0,
            same_phone=True, same_address_weeks=0,
        ),
    ))
    return cases


def _random_params(rng: random.Random, ids: list[int]) -> dict:
    """One random parameter combination."""
    kw: dict = dict(
        campaign_type=rng.choice(["email", "forms"]),
        require_ceo=rng.random() < 0.5,
        exclude_contacted_months=rng.choice([None, 0, 1, 6]),
        exclude_contacted_any_months=rng.choice([None, 0, 2]),
        filter_countries=rng.choice([[], ["DE"], ["AT", "CH"]]),
        filter_plz_list=rng.choice([[], ["10115"], ["1011_"], ["2%", "80331"]]),
        filter_city_tags=rng.choice([[], ["%berlin%"], ["%ü%"], ["Wien"]]),
        filter_industry_tags=rng.choice([[], ["%bau%"], ["%it%"]]),
        filter_industry_exclude_tags=rng.choice([[], ["%test%"], ["%bau%"]]),
        filter_source_tags=rng.choice([[], ["osm%"], ["manual"]]),
        dedup=rng.choice(_dedup_variants()),
    )
    if rng.random() < 0.3:
        start = rng.randint(0, len(ids) - 100)
        kw["reserved_ids"] = frozenset(ids[start:start + rng.randint(1, 80)])
    return kw


def _assert_parity(legacy: LegacyEngine, new: FilterEngine, kw: dict) -> None:
    legacy.recompute_all(LegacyParams(**kw))
    new.recompute_all(EngineParams(**kw))

    assert new.total_companies == legacy.total_companies
    assert new.count() == legacy.count(), f"count mismatch for {kw}"
    assert new.get_included() == legacy.get_included(), f"included mismatch for {kw}"
    for rule in ALL_RULE_NAMES:
        assert new.raw_excluded(rule) == legacy.raw_excluded(rule), (
            f"raw_excluded({rule}) mismatch for {kw}"
        )
        assert new.marginal(rule) == legacy.marginal(rule), (
            f"marginal({rule}) mismatch for {kw}"
        )
    plz_list = kw.get("filter_plz_list") or []
    if plz_list:
        assert new.count_matching_plz(plz_list) == legacy.count_matching_plz(plz_list)


@pytest.mark.parametrize("seed", [7, 42, 20260711])
def test_parity_curated(seed: int) -> None:
    """Both engines agree on every curated parameter set."""
    legacy, new, ids = _build_pair(seed)
    for kw in _curated_params(ids):
        _assert_parity(legacy, new, kw)


@pytest.mark.parametrize("seed", [7, 42, 20260711])
def test_parity_randomized(seed: int) -> None:
    """Both engines agree on 40 random parameter combinations."""
    legacy, new, ids = _build_pair(seed)
    rng = random.Random(seed * 31 + 5)
    for _ in range(40):
        _assert_parity(legacy, new, _random_params(rng, ids))


def test_empty_dataset() -> None:
    """Engine behaves gracefully with zero companies."""
    db = FakeDB({}, {}, {})
    new = FilterEngine()
    new.load(db, "p")
    new.recompute_all(EngineParams())
    assert new.count() == 0
    assert new.get_included() == []
    assert new.total_companies == 0


def test_unloaded_engine() -> None:
    """Engine before load() returns safe empties (widget calls it early)."""
    new = FilterEngine()
    assert new.count() == 0
    assert new.get_included() == []
    assert new.marginal("require_ceo") == 0
    assert new.raw_excluded("require_ceo") is None
    assert new.count_matching_plz(["1%"]) == 0


def test_external_cache_clear_recovers() -> None:
    """main_window clears engine._cache directly; counts must self-heal."""
    _, new, _ = _build_pair(7)
    params = EngineParams()
    new.recompute_all(params)
    before = new.count()
    assert before > 0
    new._cache = {}  # what main_window.on_manual_refresh does
    new.recompute_all(params)
    assert new.count() == before


def test_foreign_reserved_ids_do_not_affect_count() -> None:
    """Reserved IDs absent from the dataset: count/included unaffected.

    (Legacy counted phantoms in marginal('reserved_ids'); the columnar
    engine ignores them — intentional divergence, count parity holds.)
    """
    legacy, new, ids = _build_pair(42)
    foreign = frozenset([10**9 + i for i in range(50)])
    kw = dict(reserved_ids=frozenset(ids[:20]) | foreign)
    legacy.recompute_all(LegacyParams(**kw))
    new.recompute_all(EngineParams(**kw))
    assert new.count() == legacy.count()
    assert new.get_included() == legacy.get_included()
    # New engine reports only really-existing reserved rows.
    assert new.raw_excluded("reserved_ids") == 20


def test_same_row_double_address_key() -> None:
    """A company whose two address keys collide must not exclude itself."""
    # plz == city[:20].lower() makes "street|plz" == "street|city" — the
    # single company in the group must survive (legacy behaviour).
    rec = CompanyRecord(
        id=1, email="a@b.de", website="https://x.de", ceo_name="Max Muster",
        ceo_gender="M", country="DE", plz="12345", city="12345",
        industry="Bau", industry_ai_category="", industry_ai_subcategory="",
        phone="1", address_key="12345|12345|hauptstr. 1", source="osm",
        junk=False, has_form_ready=True,
    )
    db = FakeDB({1: rec}, {}, {})
    new = FilterEngine()
    new.load(db, "p")
    new.recompute_all(EngineParams(
        require_ceo=False, exclude_contacted_months=None,
        dedup=_dedup(same_website=False, same_address_weeks=0),
    ))
    assert new.get_included() == [1]

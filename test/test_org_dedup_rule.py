#!/usr/bin/env python3
"""Tests for SameOrganisationDedup and ManualExcludedIDsRule.

The parity suite deliberately runs with ``same_organisation=False`` (the
legacy reference engine predates the rule), so the rule's behaviour is
covered here instead. Scenarios mirror real rows from the Verband export.
"""
from __future__ import annotations

import os
import sys

import numpy as np
import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from database.columnar_store import StoreBuilder  # noqa: E402
from database.dedup_settings import DeduplicationSettings  # noqa: E402
from database.filter_engine import (  # noqa: E402
    EngineParams,
    FilterContext,
    ManualExcludedIDsRule,
    SameOrganisationDedup,
)


def _store(rows: list[tuple[int, str, str, str]]):
    """Build a store from ``(id, name, website, email)`` tuples."""
    builder = StoreBuilder()
    for cid, name, website, email in rows:
        builder._add(
            cid=cid, email=email, website=website, ceo_name="Max Muster",
            ceo_gender="Herr", country="DE", plz="10115", city="Berlin",
            industry="", phone="", junk=False,
            source="", addr_part="", has_form=True, name=name,
        )
    return builder.finalize()


def _ctx(store) -> FilterContext:
    empty = np.full(store.n, np.nan, dtype=np.float64)
    return FilterContext(store=store, sent_this={}, sent_all={},
                         sent_this_ts=empty, sent_all_ts=empty)


def _excluded_ids(store, mask: np.ndarray) -> set[int]:
    return set(store.ids[mask].tolist())


def _run(rows, campaign_type: str = "email", enabled: bool = True):
    store = _store(rows)
    params = EngineParams(
        campaign_type=campaign_type,
        dedup=DeduplicationSettings(same_organisation=enabled),
    )
    return store, SameOrganisationDedup().compute(_ctx(store), params)


class TestSameOrganisationDedup:
    def test_disabled_excludes_nothing(self):
        rows = [(1, "DGH - Landesverband Bayern", "https://verband-bayern.example", "a@verband-bayern.example"),
                (2, "DGH - Landesverband Hessen", "https://verband-hessen.example", "a@verband-hessen.example")]
        store, mask = _run(rows, enabled=False)
        assert not mask.any()

    def test_branches_collapse_to_lowest_id(self):
        """Distinct hostname and mailbox per branch — same_website cannot see these."""
        rows = [
            (5, "Deutsches Grünes Hilfswerk (DGH) - Landesverband Brandenburg e.V.",
             "https://verband-brandenburg.example", "info@verband-brandenburg.example"),
            (9, "Deutsches Grünes Hilfswerk (DGH) - Kreisverband Segeberg e.V.",
             "https://verband-segeberg.example", "info@verband-segeberg.example"),
            (12, "Deutsches Grünes Hilfswerk (DGH) - Landesverband Hamburg e.V.",
             "https://verband-hamburg.example", "info@verband-hamburg.example"),
        ]
        store, mask = _run(rows)
        assert _excluded_ids(store, mask) == {9, 12}

    def test_subdomains_collapse(self):
        rows = [(1, "DJMV Berlin", "https://berlin.jugendverband.example", "a@jugendverband.example"),
                (2, "DJMV Saarland", "https://saarland.jugendverband.example", "b@jugendverband.example")]
        store, mask = _run(rows)
        assert _excluded_ids(store, mask) == {2}

    def test_unrelated_societies_survive(self):
        """The failure mode a first-N-words rule cannot avoid."""
        rows = [
            (1, "Deutsche Gesellschaft für Musterkunde e.V.",
             "https://musterkunde-gesellschaft.example", "info@musterkunde-gesellschaft.example"),
            (2, "Deutsche Gesellschaft für Beispielkunde e.V.",
             "https://beispielkunde-gesellschaft.example", "info@beispielkunde-gesellschaft.example"),
            (3, "Deutsche Gesellschaft für Probekunde e.V.",
             "https://probekunde-gesellschaft.example", "info@probekunde-gesellschaft.example"),
        ]
        store, mask = _run(rows)
        assert not mask.any()

    def test_freemail_does_not_group(self):
        """Two Verbände on t-online.de are not one organisation."""
        rows = [(1, "Verein Alpha Nord", "https://alpha-verein.de", "max.muster@t-online.de"),
                (2, "Verein Beta Sued", "https://beta-verein.de", "erika.muster@t-online.de")]
        store, mask = _run(rows)
        assert not mask.any()

    def test_shared_web_host_does_not_group(self):
        rows = [(1, "Verein Alpha Nord", "https://alpha.wordpress.com", "a@alpha-x.de"),
                (2, "Verein Beta Sued", "https://beta.wordpress.com", "b@beta-x.de")]
        store, mask = _run(rows)
        assert not mask.any()

    def test_email_campaign_prefers_row_with_email(self):
        """The survivor must be usable: a row with no email cannot be mailed."""
        rows = [(1, "Bund Deutscher Sowieso - Zentrale", "https://bund-sowieso.example", ""),
                (7, "Bund Deutscher Sowieso - Landesverband Bayern",
                 "https://bund-sowieso.example", "info@bund-sowieso.example")]
        store, mask = _run(rows, campaign_type="email")
        assert _excluded_ids(store, mask) == {1}

    def test_empty_store(self):
        store, mask = _run([])
        assert mask.shape == (0,)

    def test_winner_avoids_rows_other_rules_exclude(self):
        """The survivor must be a row the rest of the filters keep.

        Regression for a family vanishing entirely: on live data one Verband
        group's lowest-ID row was an ``osm`` record that the campaign's
        ``source`` filter then dropped, taking all 19 ``verbaende.com`` rows
        with it. Rows already excluded elsewhere must sort last.
        """
        rows = [
            (1, "Deutscher Musterbund e.V.", "https://musterbund.example", "a@musterbund.example"),
            (2, "Deutscher Musterbund e.V. - Landesverband Bayern",
             "https://musterbund-bayern.example", "b@musterbund-bayern.example"),
            (3, "Deutscher Musterbund e.V. - Landesverband Hessen",
             "https://musterbund-hessen.example", "c@musterbund-hessen.example"),
        ]
        store = _store(rows)
        ctx = _ctx(store)
        params = EngineParams(campaign_type="email",
                              dedup=DeduplicationSettings(same_organisation=True))

        # Without context the lowest ID wins, as before.
        assert _excluded_ids(store, SameOrganisationDedup().compute(ctx, params)) == {2, 3}

        # Once row 1 is excluded by another rule, the group must fall back to
        # row 2 rather than losing every member.
        ctx.excluded_elsewhere = store.mask_for_ids([1])
        excluded = _excluded_ids(store, SameOrganisationDedup().compute(ctx, params))
        assert excluded == {1, 3}, "row 2 should survive as the representative"

    def test_all_rows_blocked_still_keeps_one(self):
        """When nothing survives elsewhere the rule must not add its own loss."""
        rows = [(1, "Deutscher Musterbund e.V.", "https://musterbund.example", "a@musterbund.example"),
                (2, "Deutscher Musterbund e.V. - Landesverband Bayern",
                 "https://musterbund2.example", "b@musterbund2.example")]
        store = _store(rows)
        ctx = _ctx(store)
        ctx.excluded_elsewhere = store.mask_for_ids([1, 2])
        params = EngineParams(campaign_type="email",
                              dedup=DeduplicationSettings(same_organisation=True))
        mask = SameOrganisationDedup().compute(ctx, params)
        assert _excluded_ids(store, mask) == {2}   # still exactly one winner


class TestManualExcludedIDsRule:
    @pytest.mark.parametrize("ids,expected", [
        (frozenset(), set()),
        (frozenset({2}), {2}),
        (frozenset({1, 3}), {1, 3}),
        (frozenset({999}), set()),          # unknown IDs are ignored
    ])
    def test_masks_requested_ids(self, ids, expected):
        store = _store([(i, f"Verband Nummer {i}", f"https://v{i}.de", f"a@v{i}.de")
                        for i in (1, 2, 3)])
        params = EngineParams(manual_excluded_ids=ids)
        mask = ManualExcludedIDsRule().compute(_ctx(store), params)
        assert _excluded_ids(store, mask) == expected

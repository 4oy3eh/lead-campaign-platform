#!/usr/bin/env python3
"""The WZ pipeline: crawl portions alternate with batch submissions.

Runs against a throwaway PostgreSQL database (skipped when none is
reachable) with the fake Gemini batch server and crawler of
``test_wz_batch``: no network, no money.
"""
from __future__ import annotations

import dataclasses
import json
import threading
from collections import Counter
from types import SimpleNamespace

import pytest

from database.wz import WzStore
from enrichment.site_extractor.models import CompactSiteDoc, content_hash
from enrichment.wz_classifier.pipeline import (
    PipelineOptions,
    format_pipeline,
    run_pipeline,
)
from enrichment.wz_classifier.selection import WZSelection
from shared.app_config import AppConfig
from test.test_wz_batch import (
    BATCH_SETTINGS,
    CODES,
    CONTACTS_BATCH,
    FAST,
    RESOURCES,
    BothServer,
    FakeClient,
    RecordingEvent,
    _fresh,
    both,
    run_row,
)


@pytest.fixture(scope="module")
def pipeline_database(pg_module_database):
    """This module's own throwaway database, or a skip without a server."""
    return pg_module_database()


@pytest.fixture()
def db(pipeline_database):
    manager = _fresh(pipeline_database)
    yield manager
    manager.disconnect()


@pytest.fixture()
def wz(db):
    """The WZ store on the test's connection."""
    return WzStore(db)


def _companies(db, websites, source: str = "overture", ceo: str = "") -> None:
    cur = db.conn.cursor()
    for website in websites:
        cur.execute("INSERT INTO companies (name, website, source, ceo_name) "
                    "VALUES (%s, %s, %s, %s)", (f"Firma {website}", website,
                                                source, ceo))
    db.conn.commit()
    cur.close()


class FakeCrawler:
    """Crawls instantly; records calls and how many jobs Google had by then."""

    def __init__(self, server, dead: frozenset = frozenset()) -> None:
        self.server, self.dead = server, dead
        self.calls: list[str] = []
        self.jobs_seen: list[int] = []
        self.lock = threading.Lock()

    def __call__(self, website: str, config) -> CompactSiteDoc:
        with self.lock:
            self.calls.append(website)
            self.jobs_seen.append(len(self.server.jobs))
        if website in self.dead:
            return CompactSiteDoc(website=website, status="dead",
                                  fetch_method="http",
                                  content_hash=content_hash(""))
        code = CODES[len(website) % len(CODES)]
        text = f"Elektroinstallation in Köln. WZCODE={code} SITE={website}"
        return CompactSiteDoc(website=website, assembled_text=text, status="ok",
                              impressum=f"Inhaberin: Anna {website[:2].upper()}",
                              content_hash=content_hash(text), language="de",
                              signal_score=len(text.split()))


def _run(db, client, crawler, *, sites=None, chunk: int = 2,
         budget: float = 5.0, stop_event=None, contacts: bool = True,
         **kwargs):
    selection = WZSelection(websites=tuple(sites)) if sites else WZSelection()
    options = PipelineOptions(selection=selection, budget_usd=budget,
                              contacts=contacts, crawl_chunk=chunk,
                              crawl_workers=1, poll_interval=0, seed=1)
    return run_pipeline(db, BATCH_SETTINGS, RESOURCES, client, options,
                        contacts_settings=CONTACTS_BATCH, policy=FAST,
                        host="test-pc", crawl_fn=crawler,
                        stop_event=stop_event or RecordingEvent(), **kwargs)


def test_jobs_go_to_gemini_before_the_crawl_ends(db):
    sites = [f"p{i}.de" for i in range(6)]
    _companies(db, sites)
    client = FakeClient(BothServer(complete_after=1), behaviour=both)
    crawler = FakeCrawler(client.server)

    summary = _run(db, client, crawler)

    assert summary.status == "completed", format_pipeline(summary)
    assert sorted(crawler.calls) == sorted(sites)
    assert crawler.jobs_seen[-1] > 0  # the last portion crawled after a submit
    assert (summary.coded + summary.refused, summary.contacts_read) == (6, 6)
    run = run_row(db, summary.run_id)
    assert run["published"] and run["status"] == "completed"
    cur = db.conn.cursor()
    cur.execute("SELECT count(*) FROM companies WHERE ceo_name LIKE 'Anna %%'")
    assert cur.fetchone()[0] == 6  # contacts filled the empty CEO fields
    cur.close()
    assert summary.companies_updated == 6


def test_dead_sites_are_crawled_once_more_after_the_pass(db):
    sites = ["d1.de", "ok1.de", "ok2.de"]
    _companies(db, sites)
    client = FakeClient(BothServer(complete_after=1), behaviour=both)
    crawler = FakeCrawler(client.server, dead=frozenset({"d1.de"}))

    summary = _run(db, client, crawler, contacts=False)

    assert summary.status == "completed", format_pipeline(summary)
    assert Counter(crawler.calls) == {"d1.de": 2, "ok1.de": 1, "ok2.de": 1}
    assert summary.retried == 1
    assert crawler.calls.index("d1.de", 1) > crawler.calls.index("ok2.de")


def test_directory_and_platform_websites_are_flagged_not_crawled(db):
    sites = ["https://de.wikipedia.org/wiki/Englischer_Garten", "real.de"]
    _companies(db, sites)
    client = FakeClient(BothServer(complete_after=1), behaviour=both)
    crawler = FakeCrawler(client.server)

    summary = _run(db, client, crawler, contacts=False)

    assert crawler.calls == ["real.de"]
    assert summary.junk_sites == 1
    cur = db.conn.cursor()
    cur.execute("SELECT junk_website FROM companies WHERE website = %s",
                (sites[0],))
    assert cur.fetchone()[0] is True
    cur.close()


class StopAfterCrawls(RecordingEvent):
    """Sets itself once the crawler has crawled *n* websites."""

    def __init__(self, crawler: FakeCrawler, n: int) -> None:
        super().__init__()
        self.crawler, self.n = crawler, n

    def is_set(self) -> bool:
        if len(self.crawler.calls) >= self.n:
            self.set()
        return super().is_set()


def test_a_stop_and_a_restart_send_no_document_twice(db):
    sites = [f"r{i}.de" for i in range(6)]
    _companies(db, sites)
    server = BothServer(complete_after=1)
    client = FakeClient(server, behaviour=both)
    crawler = FakeCrawler(server)

    first = _run(db, client, crawler, stop_event=StopAfterCrawls(crawler, 2),
                 contacts=False)
    assert first.status == "stopped" and len(crawler.calls) < len(sites)
    second = _run(db, client, crawler, contacts=False)

    assert second.status == "completed", format_pipeline(second)
    assert sorted(crawler.calls) == sorted(sites)
    sent = Counter(line["key"] for name in server.jobs
                   for line in server.input_lines(name))
    assert sum(sent.values()) == len(sites) and max(sent.values()) == 1


def test_a_spent_budget_stops_the_paid_part_but_not_the_crawl(db):
    sites = [f"b{i}.de" for i in range(4)]
    _companies(db, sites)
    client = FakeClient(BothServer(complete_after=1), behaviour=both)
    crawler = FakeCrawler(client.server)

    summary = _run(db, client, crawler, budget=0.000001, contacts=False)

    assert summary.status == "stopped" and "budget" in summary.reason
    assert sorted(crawler.calls) == sorted(sites)  # crawling is free
    assert client.server.jobs == {}


def test_the_filter_keeps_the_pipeline_to_its_websites(db):
    _companies(db, ["in.de"])
    _companies(db, ["out.de"], source="osm")
    client = FakeClient(BothServer(complete_after=1), behaviour=both)
    crawler = FakeCrawler(client.server)
    options = PipelineOptions(
        selection=WZSelection.from_filter(sources=["overture"]),
        budget_usd=5.0, contacts=False, crawl_chunk=5, crawl_workers=1,
        poll_interval=0)

    summary = run_pipeline(db, BATCH_SETTINGS, RESOURCES, client, options,
                           policy=FAST, host="test-pc", crawl_fn=crawler,
                           stop_event=RecordingEvent())

    assert summary.status == "completed"
    assert crawler.calls == ["in.de"]


def test_the_pipeline_refuses_interactive_settings():
    from enrichment.wz_classifier.batch import JudgeSettings
    from enrichment.wz_classifier.pipeline import Pipeline

    with pytest.raises(ValueError, match="batch"):
        Pipeline(None, JudgeSettings(model="gemini-2.5-flash-lite", thinking_budget=0),
                 RESOURCES, FakeClient(), PipelineOptions(selection=WZSelection()))


def test_run_stage_all_until_done_is_the_pipeline(db):
    from enrichment.wz_classifier import batch
    from test.test_wz_batch import sample_of

    sites = [f"c{i}.de" for i in range(3)]
    _companies(db, sites + ["other.de"])
    client = FakeClient(BothServer(complete_after=1), behaviour=both)
    crawler = FakeCrawler(client.server)
    options = batch.BatchOptions(scope="all_sites", stage="all", until_done=True,
                                 contacts=True, budget_usd=5.0, poll_interval=0,
                                 crawl_workers=1)

    result = batch.run_batch(db, options, BATCH_SETTINGS, resources=RESOURCES,
                             client=client, crawl_fn=crawler, policy=FAST,
                             host="test-pc", sample=sample_of(sites, "all_sites"),
                             stop_event=RecordingEvent(),
                             contacts_settings=CONTACTS_BATCH)

    assert result.crawl is None and result.until_done is None
    assert result.pipeline.status == "completed"
    assert sorted(crawler.calls) == sites  # the sample, not other.de
    assert result.pipeline.contacts_read == 3
    assert batch._run_exit_code(result) == 0


class NetworkCrawler(FakeCrawler):
    """Sites in *dead* fail at the network level, as an unreachable host does.

    While *outage* is above zero every crawl fails that way and counts it down:
    the line itself is down.
    """

    def __init__(self, server, dead: frozenset = frozenset(), outage: int = 0):
        super().__init__(server, dead=dead)
        self.outage = outage

    def __call__(self, website: str, config) -> CompactSiteDoc:
        with self.lock:
            down = self.outage > 0
            self.outage -= down
        if down or website in self.dead:
            with self.lock:
                self.calls.append(website)
            return CompactSiteDoc(website=website, status="dead",
                                  fetch_method="http:connection",
                                  content_hash=content_hash(""))
        return super().__call__(website, config)


def _statuses(db, sites) -> Counter:
    cur = db.conn.cursor()
    cur.execute("SELECT status FROM site_crawl_cache WHERE website = ANY(%s)",
                (list(sites),))
    statuses = Counter(status for (status,) in cur.fetchall())
    cur.close()
    return statuses


def test_dead_sites_failing_together_are_recorded_when_the_internet_works(db):
    """Live check 2026-10-12: retrying 68 dead sites tripped the breaker."""
    dead = [f"dead{i}.de" for i in range(24)]
    live = ["live1.de", "live2.de"]
    _companies(db, dead + live)
    client = FakeClient(BothServer(complete_after=1), behaviour=both)
    crawler = NetworkCrawler(client.server, dead=frozenset(dead))

    summary = _run(db, client, crawler, chunk=30, contacts=False,
                   network_probe=lambda: True)

    assert summary.status == "completed", format_pipeline(summary)
    assert _statuses(db, dead + live) == {"dead": 24, "ok": 2}
    assert summary.retried == 24


def test_a_network_outage_pauses_and_the_crawl_goes_on(db):
    sites = [f"netz{i}-firma.de" for i in range(25)]
    _companies(db, sites)
    client = FakeClient(BothServer(complete_after=1), behaviour=both)
    crawler = NetworkCrawler(client.server, outage=25)
    probes = iter([False, True, True, True])
    stop = RecordingEvent()

    summary = _run(db, client, crawler, chunk=30, contacts=False,
                   stop_event=stop, network_probe=lambda: next(probes))

    assert summary.status == "completed", format_pipeline(summary)
    assert _statuses(db, sites) == {"ok": 25}  # none recorded dead
    assert any("crawling again in 1 min" in m for m in summary.messages)


# =========================================================================
# Usage tiers and the spend cap
# =========================================================================

def _tiny_tier_one(monkeypatch, tier_one: int = 1):
    """Tier 1 holds *tier_one* tokens (one line at a time), Tier 2 and 3 all."""
    from enrichment.wz_classifier import pipeline

    caps = {1: tier_one, 2: 10**9, 3: 10**12}
    monkeypatch.setattr(pipeline, "enqueued_cap", lambda model, tier: caps[tier])


def _tier_run(db, server, crawler, **kwargs):
    selection = WZSelection()
    options = PipelineOptions(selection=selection, budget_usd=5.0, contacts=False,
                              crawl_chunk=10, crawl_workers=1, poll_interval=0,
                              tier=1, auto_tier=True, tier_probe_interval=0)
    return run_pipeline(db, BATCH_SETTINGS, RESOURCES, FakeClient(server, both),
                        options, policy=FAST, host="test-pc", crawl_fn=crawler,
                        **kwargs)


def test_an_auto_tier_finds_the_upgraded_queue(db, monkeypatch):
    _tiny_tier_one(monkeypatch)
    sites = [f"t{i}-firma.de" for i in range(6)]
    _companies(db, sites)
    server = BothServer(queue_limit_lines=10, complete_after=1)  # really Tier 2

    summary = _tier_run(db, server, FakeCrawler(server),
                        stop_event=RecordingEvent())

    assert summary.status == "completed", format_pipeline(summary)
    assert summary.tier == 2
    assert any("the key is at Tier 2" in m for m in summary.messages)


def test_a_refused_probe_goes_back_to_the_tier_before(db, monkeypatch):
    # Google's real limit (3 lines, ~18k tokens) is Tier 1's documented one.
    _tiny_tier_one(monkeypatch, tier_one=20_000)
    sites = [f"u{i}-firma.de" for i in range(6)]
    _companies(db, sites)
    server = BothServer(queue_limit_lines=3, complete_after=1)  # still Tier 1

    summary = _tier_run(db, server, FakeCrawler(server),
                        stop_event=RecordingEvent())

    assert summary.status == "completed", format_pipeline(summary)
    assert summary.tier == 1
    assert any("back to Tier 1" in m for m in summary.messages)
    assert summary.coded + summary.refused == 6


class StopAfterWaits(RecordingEvent):
    """Sets itself once *n* waits longer than a second were asked for."""

    def __init__(self, n: int) -> None:
        super().__init__()
        self.n = n

    def wait(self, timeout=None):
        super().wait(timeout)
        if sum(1 for w in self.waits if w > 1) >= self.n:
            self.set()
        return self.is_set()


def test_a_spent_monthly_cap_pauses_instead_of_ending_the_run(db):
    sites = [f"s{i}-firma.de" for i in range(3)]
    _companies(db, sites)
    server = BothServer(queue_limit_lines=0)  # Google refuses every job
    stop = StopAfterWaits(3)

    summary = _run(db, FakeClient(server, both), FakeCrawler(server),
                   contacts=False, stop_event=stop)

    assert summary.status == "stopped" and summary.reason == "interrupted"
    assert [w for w in stop.waits if w > 1] == [60.0, 120.0, 240.0]  # doubling
    assert any("monthly spend cap" in m for m in summary.messages)


def _app_config(**wz):
    """The app's config with these ``wz`` settings."""
    return SimpleNamespace(settings=AppConfig.model_validate({"wz": wz}))


def test_the_app_judge_profile_setting():
    """standard runs on wz.judge_model; short runs on 2.5-flash-lite."""
    from enrichment.wz_classifier.pipeline import app_judge_settings

    standard = app_judge_settings(_app_config())  # the default
    assert (standard.profile, standard.model) == ("standard", "gemini-3.1-flash-lite")
    assert standard.thinking_level == "minimal"
    short = app_judge_settings(_app_config(judge_profile="short"))
    assert (short.profile, short.model) == ("short", "gemini-2.5-flash-lite")
    assert (short.thinking_budget, short.temperature) == (0, 0.0)
    assert short.mode == "batch"
    with pytest.raises(ValueError, match="judge_profile"):
        app_judge_settings(_app_config(judge_profile="long"))


def test_the_app_tier_setting():
    from enrichment.wz_classifier.batch import enqueued_cap
    from enrichment.wz_classifier.pipeline import app_pipeline_options

    auto = app_pipeline_options(_app_config(), WZSelection(), 5.0)  # the default
    assert (auto.tier, auto.auto_tier) == (1, True)
    fixed = app_pipeline_options(_app_config(batch_tier=2), WZSelection(), 5.0)
    assert (fixed.tier, fixed.auto_tier) == (2, False)
    with pytest.raises(ValueError):
        app_pipeline_options(_app_config(batch_tier=4), WZSelection(), 5.0)
    assert enqueued_cap("gemini-3.1-flash-lite", 1) == 10_000_000
    assert enqueued_cap("gemini-2.5-flash-lite", 2) == 500_000_000
    assert enqueued_cap("gemini-2.5-flash", 1) == 3_000_000
    assert enqueued_cap("some-new-model", 2) == 400_000_000  # the smallest known


def test_a_key_whose_real_queue_is_smaller_still_makes_progress(db, monkeypatch):
    """Other jobs on the key: Google takes less than the tier's documented room."""
    from enrichment.wz_classifier import pipeline

    monkeypatch.setattr(pipeline, "enqueued_cap", lambda model, tier: 10**9)
    sites = [f"k{i}-firma.de" for i in range(6)]
    _companies(db, sites)
    server = BothServer(queue_limit_lines=2, complete_after=1)
    options = PipelineOptions(selection=WZSelection(), budget_usd=5.0,
                              contacts=False, crawl_chunk=10, crawl_workers=1,
                              poll_interval=0, tier=2)

    summary = run_pipeline(db, BATCH_SETTINGS, RESOURCES, FakeClient(server, both),
                           options, policy=FAST, host="test-pc",
                           crawl_fn=FakeCrawler(server),
                           stop_event=RecordingEvent())

    assert summary.status == "completed", format_pipeline(summary)
    assert summary.coded + summary.refused == 6


def test_weeks_of_refusals_keep_the_pause_at_its_ceiling():
    from enrichment.wz_classifier.pipeline import QUOTA_PAUSE_MAX, Pipeline

    stop = RecordingEvent()
    pipeline = Pipeline(None, BATCH_SETTINGS, RESOURCES, FakeClient(),
                        PipelineOptions(selection=WZSelection(), contacts=False),
                        stop_event=stop)
    pipeline.quota_pauses = pipeline.network_pauses = 5_000
    pipeline._wait_for_quota()
    pipeline._wait_for_network("down")
    assert stop.waits == [QUOTA_PAUSE_MAX, 1_800.0]


# =========================================================================
# A new classifier (new run) in the app's mode never pays twice
# =========================================================================

#: Another classifier: same model, another run identity (as after a judge
#: profile switch or an update shipping a new prompt / index / catalog).
NEW_CLASSIFIER = dataclasses.replace(BATCH_SETTINGS, variant="v2")


def _app_run(db, client, crawler, settings, sites, *, skip: bool = True,
             contacts: bool = True, stop_event=None):
    options = PipelineOptions(selection=WZSelection(websites=tuple(sites)),
                              budget_usd=5.0, contacts=contacts, crawl_chunk=2,
                              crawl_workers=1, poll_interval=0, seed=1,
                              skip_classified=skip)
    return run_pipeline(db, settings, RESOURCES, client, options,
                        contacts_settings=CONTACTS_BATCH, policy=FAST,
                        host="test-pc", crawl_fn=crawler,
                        stop_event=stop_event or RecordingEvent())


def _judge_lines(server) -> Counter:
    return Counter(line["key"] for name in server.jobs
                   for line in server.input_lines(name)
                   if "IMPRESSUM-AUSZUG" not in json.dumps(line))


def test_a_new_classifier_in_the_app_mode_skips_what_is_classified(db):
    sites = [f"k{i}.de" for i in range(4)]
    _companies(db, sites)
    server = BothServer(complete_after=1)
    client = FakeClient(server, behaviour=both)
    crawler = FakeCrawler(server)
    first = _app_run(db, client, crawler, BATCH_SETTINGS, sites)
    assert first.status == "completed", format_pipeline(first)
    sent = sum(_judge_lines(server).values())

    second = _app_run(db, client, crawler, NEW_CLASSIFIER, sites)

    assert second.status == "completed", format_pipeline(second)
    assert second.run_id != first.run_id
    assert second.judge_submitted == 0 and sum(_judge_lines(server).values()) == sent


def test_the_command_line_default_still_classifies_everything_again(db):
    sites = [f"m{i}.de" for i in range(3)]
    _companies(db, sites)
    client = FakeClient(BothServer(complete_after=1), behaviour=both)
    crawler = FakeCrawler(client.server)
    _app_run(db, client, crawler, BATCH_SETTINGS, sites, contacts=False)
    again = _app_run(db, client, crawler, NEW_CLASSIFIER, sites, skip=False,
                     contacts=False)
    assert again.status == "completed" and again.judge_submitted == 3


def test_open_jobs_of_the_earlier_run_are_collected_paid_and_not_sent_again(db, wz):
    sites = [f"o{i}.de" for i in range(4)]
    _companies(db, sites)
    server = BothServer(complete_after=None)  # jobs stay at Google
    client = FakeClient(server, behaviour=both)
    crawler = FakeCrawler(server)
    first = _app_run(db, client, crawler, BATCH_SETTINGS, sites,
                     stop_event=StopAfterCrawls(crawler, len(sites)))
    assert first.status == "stopped" and first.judge_submitted > 0
    old_jobs = wz.get_wz_batch_jobs(run_id=first.run_id, unresolved_only=True)
    assert old_jobs

    server.complete_after = 1  # Google finishes them meanwhile
    second = _app_run(db, client, crawler, NEW_CLASSIFIER, sites)

    assert second.status == "completed", format_pipeline(second)
    assert max(_judge_lines(server).values()) == 1  # no website sent twice
    assert sum(_judge_lines(server).values()) == len(sites)
    assert wz.get_wz_batch_jobs(run_id=first.run_id, unresolved_only=True) == []
    old_cost = sum(job["actual_usd"] for job in wz.get_wz_batch_jobs(run_id=first.run_id))
    assert old_cost > 0 and second.spent_usd >= old_cost - 1e-9
    cur = db.conn.cursor()
    cur.execute("SELECT count(*) FROM companies WHERE website = ANY(%s) "
                "AND ceo_name LIKE 'Anna %%'", (sites,))
    assert cur.fetchone()[0] == len(sites)  # contacts of both runs applied
    cur.close()

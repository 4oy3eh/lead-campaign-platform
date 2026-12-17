-- Migration 014: versioned WZ 2025 industry codes per website (PostgreSQL).
--
-- Stores what enrichment/wz_classifier decides for a website: one row per
-- classifier configuration (a "run"), one verdict per website and run, up to
-- three codes per verdict, a pointer per website to the verdict currently in
-- use, and a cache of retrieval candidates so a re-run with another judge does
-- not embed every document again.
--
-- Keyed by website, not company_id: a code is a function of (website
-- document, classifier configuration), and site_crawl_cache is keyed the same
-- way. Companies resolve through companies.website at read time, so a company
-- inserted after a run still gets its site's codes. No foreign key to
-- companies and no column added to it: a column there ripples into the
-- columnar store, the filter engine and their parity suite.
--
-- A run is a classifier configuration. config_key is a sha256 over the
-- classifier version, WZ version, judge model, thinking budget or level,
-- temperature, max_output_tokens, top_k, execution mode (interactive or the
-- Gemini Batch API), variant tag, the prompt text's sha256, catalog.json's
-- sha256, the embedding space key and the index file's sha256; the same
-- configuration resumes the same run. Old runs stay intact and comparable.
-- wz_site_current points each website at the newest published run's verdict
-- (coded or refused, never an error); publishing, unpublishing and deleting a
-- run recompute it.
--
-- Judging through the Gemini Batch API is asynchronous: wz_batch_jobs and
-- wz_batch_requests record every submitted job and which website each JSONL
-- line belongs to, before anything is sent, so a restart between submitting
-- and polling loses nothing. wz_batch_jobs.estimated_tokens is what a job
-- puts in the key's batch queue, held against Google's enqueued-token limit.
-- A database whose wz_batch_jobs predates that column gets it from
-- ensure_wz_tables (ALTER TABLE ... ADD COLUMN IF NOT EXISTS); by hand:
--     ALTER TABLE wz_batch_jobs ADD COLUMN IF NOT EXISTS estimated_tokens BIGINT;
--     ALTER TABLE wz_runs ADD COLUMN IF NOT EXISTS candidate_config TEXT;
--     ALTER TABLE wz_site_results ADD COLUMN IF NOT EXISTS contacts JSONB;
--     ALTER TABLE wz_runs ADD COLUMN IF NOT EXISTS contacts_prompt_tokens BIGINT;
--     ALTER TABLE wz_runs ADD COLUMN IF NOT EXISTS contacts_output_tokens BIGINT;
--     ALTER TABLE wz_runs ADD COLUMN IF NOT EXISTS contacts_cost_usd NUMERIC(12,5);
--     ALTER TABLE wz_site_results ADD COLUMN IF NOT EXISTS contacts_applied_at TIMESTAMPTZ;
--     ALTER TABLE wz_batch_jobs ADD COLUMN IF NOT EXISTS task TEXT;
--     ALTER TABLE wz_batch_jobs ADD COLUMN IF NOT EXISTS model TEXT;
--     ALTER TABLE wz_batch_jobs ADD COLUMN IF NOT EXISTS prompt_sha256 TEXT;
--     ALTER TABLE wz_runs ADD COLUMN IF NOT EXISTS judge_profile TEXT;
-- Up to three secondary codes since 2026-10-12; a wz_site_codes made before
-- allowed ranks 1 to 3 only (ensure_wz_tables widens it); by hand:
--     ALTER TABLE wz_site_codes DROP CONSTRAINT wz_site_codes_rank_check,
--         ADD CONSTRAINT wz_site_codes_rank_check CHECK (rank BETWEEN 1 AND 4) NOT VALID;
--
-- The application creates these tables itself at startup
-- (the former ensure_wz_tables startup step, which runs exactly these statements);
-- this file exists so the schema can also be applied to a database by hand.
-- test/test_wz_storage.py checks that the two stay identical.
--
-- Usage:
--     psql -d <database> -f migrations/archive/014_wz_classification_pg.sql

BEGIN;
SET LOCAL lock_timeout = '10s';

CREATE TABLE IF NOT EXISTS wz_runs (
    id                  SERIAL PRIMARY KEY,
    config_key          TEXT NOT NULL UNIQUE,
    classifier_version  TEXT NOT NULL,
    wz_version          TEXT NOT NULL,
    judge_model         TEXT NOT NULL,
    -- thinking_level set (Gemini 3): thinking_budget is not sent and stays 0.
    thinking_budget     INTEGER NOT NULL DEFAULT 0,
    thinking_level      TEXT NOT NULL DEFAULT '',
    temperature         REAL NOT NULL DEFAULT 0,
    max_output_tokens   INTEGER NOT NULL DEFAULT 0,
    top_k               SMALLINT NOT NULL,
    -- interactive | batch (Gemini Batch API, half the list price)
    execution_mode      TEXT NOT NULL DEFAULT 'interactive',
    variant             TEXT NOT NULL DEFAULT '',
    prompt_sha256       TEXT NOT NULL,
    catalog_sha256      TEXT NOT NULL DEFAULT '',
    embedding_space_key TEXT NOT NULL,
    index_sha256        TEXT NOT NULL,
    -- How candidates were ranked and shown (CandidateConfig JSON); NULL is
    -- the embedding ranking with every candidate in full.
    candidate_config    TEXT,
    -- Judge profile (prompt + answer shape, batch.JUDGE_PROFILES); NULL is
    -- the standard profile.
    judge_profile       TEXT,
    -- Only published runs can become a website's current verdict.
    published           BOOLEAN NOT NULL DEFAULT FALSE,
    -- running | stopped | completed | quota_exhausted | failed
    status              TEXT NOT NULL DEFAULT 'running',
    sites_coded         INT NOT NULL DEFAULT 0,
    sites_refused       INT NOT NULL DEFAULT 0,
    sites_failed        INT NOT NULL DEFAULT 0,
    sites_reused        INT NOT NULL DEFAULT 0,
    prompt_tokens       BIGINT NOT NULL DEFAULT 0,
    output_tokens       BIGINT NOT NULL DEFAULT 0,
    thinking_tokens     BIGINT NOT NULL DEFAULT 0,
    cached_tokens       BIGINT NOT NULL DEFAULT 0,
    embed_chars         BIGINT NOT NULL DEFAULT 0,
    cost_usd            NUMERIC(12,5) NOT NULL DEFAULT 0,
    -- What the contacts stage spent, apart from the WZ cost above.
    contacts_prompt_tokens BIGINT,
    contacts_output_tokens BIGINT,
    contacts_cost_usd   NUMERIC(12,5),
    host                TEXT,
    notes               TEXT,
    created_at          TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    updated_at          TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    finished_at         TIMESTAMPTZ
);

-- One verdict per website and run. An 'error' never overwrites a coded or
-- refused verdict of the same run; attempts counts tries on one document
-- (content_hash) and restarts when the document changes.
--
-- pending_*: failed tries on a NEWER document of a site whose coded or refused
-- verdict stays in place. Without them such a site was re-queued forever and
-- its errors went unrecorded; with them it stops after max_attempts tries on
-- that document and counts as failed, while its verdict and pointer survive.
-- Any verdict or error that replaces the row clears them.
CREATE TABLE IF NOT EXISTS wz_site_results (
    website           TEXT NOT NULL,
    run_id            INT NOT NULL REFERENCES wz_runs(id) ON DELETE CASCADE,
    content_hash      TEXT NOT NULL,
    outcome           TEXT NOT NULL
                      CHECK (outcome IN ('coded', 'refused', 'error')),
    language          TEXT NOT NULL DEFAULT '',
    language_mismatch BOOLEAN NOT NULL DEFAULT FALSE,
    score_margin      REAL,
    evidence          TEXT,
    reasoning         TEXT,
    error             TEXT,
    attempts          SMALLINT NOT NULL DEFAULT 1,
    pending_hash      TEXT,
    pending_attempts  SMALLINT NOT NULL DEFAULT 0,
    pending_error     TEXT,
    prompt_tokens     INT NOT NULL DEFAULT 0,
    output_tokens     INT NOT NULL DEFAULT 0,
    thinking_tokens   INT NOT NULL DEFAULT 0,
    -- CEO, e-mail and address read from the Impressum by the run's contacts
    -- stage (a separate call); applied to companies on publish, filling
    -- empty fields only. Kept while the document stays the same.
    contacts          JSONB,
    -- When the contacts were last written into companies (NULL: not yet).
    contacts_applied_at TIMESTAMPTZ,
    classified_at     TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    PRIMARY KEY (website, run_id)
);
CREATE INDEX IF NOT EXISTS idx_wz_results_run ON wz_site_results(run_id);
-- Reuse within a run: identical documents get the same verdict.
CREATE INDEX IF NOT EXISTS idx_wz_results_hash ON wz_site_results(run_id, content_hash) WHERE outcome <> 'error';

CREATE TABLE IF NOT EXISTS wz_site_codes (
    website         TEXT NOT NULL,
    run_id          INT NOT NULL,
    -- 1 = primary activity, 2 to 4 = secondary activities
    rank            SMALLINT NOT NULL CHECK (rank BETWEEN 1 AND 4),
    code            TEXT NOT NULL,
    confidence      REAL,
    self_confidence TEXT,
    retriever_rank  SMALLINT,
    PRIMARY KEY (website, run_id, rank),
    FOREIGN KEY (website, run_id)
        REFERENCES wz_site_results(website, run_id) ON DELETE CASCADE
);
CREATE INDEX IF NOT EXISTS idx_wz_codes_code ON wz_site_codes(code);

-- The verdict in use per website: the newest published run's coded or
-- refused verdict. A newer refusal replaces an older code; an error does not.
CREATE TABLE IF NOT EXISTS wz_site_current (
    website TEXT PRIMARY KEY,
    run_id  INT NOT NULL,
    FOREIGN KEY (website, run_id)
        REFERENCES wz_site_results(website, run_id) ON DELETE CASCADE
);
CREATE INDEX IF NOT EXISTS idx_wz_current_run ON wz_site_current(run_id);

-- Top-K retrieval per website, embedding space and index file, so two spaces
-- or index builds never evict each other. An entry is valid only while its
-- content_hash matches the site's current site_crawl_cache document.
CREATE TABLE IF NOT EXISTS wz_retrieval_cache (
    website             TEXT NOT NULL,
    content_hash        TEXT NOT NULL,
    embedding_space_key TEXT NOT NULL,
    index_sha256        TEXT NOT NULL,
    -- [[code, cosine], ...] best first
    candidates          JSONB NOT NULL,
    created_at          TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    PRIMARY KEY (website, embedding_space_key, index_sha256)
);

-- One Gemini Batch API job. The row is written before the job is submitted:
-- display_name is unique and sent to Google too, so a job whose creation was
-- cut off can be found again by name. state mirrors the remote JOB_STATE_*;
-- resolved_at is set once every request has its outcome stored.
CREATE TABLE IF NOT EXISTS wz_batch_jobs (
    id                  SERIAL PRIMARY KEY,
    run_id              INT NOT NULL REFERENCES wz_runs(id) ON DELETE CASCADE,
    display_name        TEXT NOT NULL UNIQUE,
    job_name            TEXT UNIQUE,
    input_file          TEXT,
    result_file         TEXT,
    -- The downloaded results, saved on this PC before they are parsed.
    results_path        TEXT,
    results_sha256      TEXT,
    state               TEXT NOT NULL DEFAULT 'preparing',
    request_count       INT NOT NULL DEFAULT 0,
    website_count       INT NOT NULL DEFAULT 0,
    worst_case_usd      NUMERIC(12,5) NOT NULL DEFAULT 0,
    estimated_usd       NUMERIC(12,5) NOT NULL DEFAULT 0,
    estimated_tokens    BIGINT,
    actual_usd          NUMERIC(12,5) NOT NULL DEFAULT 0,
    prompt_tokens       BIGINT NOT NULL DEFAULT 0,
    output_tokens       BIGINT NOT NULL DEFAULT 0,
    thinking_tokens     BIGINT NOT NULL DEFAULT 0,
    cached_tokens       BIGINT NOT NULL DEFAULT 0,
    error               TEXT,
    host                TEXT,
    -- 'judge' (WZ verdicts) or 'contacts' (Impressum contacts, stored apart);
    -- NULL on jobs recorded before, which are judge jobs. A job runs one
    -- model; NULL means the run's judge model.
    task                TEXT,
    model               TEXT,
    prompt_sha256       TEXT,
    created_at          TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    submitted_at        TIMESTAMPTZ,
    completed_at        TIMESTAMPTZ,
    resolved_at         TIMESTAMPTZ,
    updated_at          TIMESTAMPTZ NOT NULL DEFAULT NOW()
);
CREATE INDEX IF NOT EXISTS idx_wz_batch_jobs_run ON wz_batch_jobs(run_id);

-- The key -> website mapping of a job: one row per website. Websites with
-- identical documents share one JSONL line (request_key); exactly one of them
-- is_primary and carries the line's tokens. candidates is the list exactly as
-- offered to the judge, needed to read the answer back. resolved_at is set in
-- the same transaction that stores the verdict, which makes polling
-- idempotent.
CREATE TABLE IF NOT EXISTS wz_batch_requests (
    job_id              INT NOT NULL
                        REFERENCES wz_batch_jobs(id) ON DELETE CASCADE,
    website             TEXT NOT NULL,
    request_key         TEXT NOT NULL,
    is_primary          BOOLEAN NOT NULL,
    content_hash        TEXT NOT NULL,
    language            TEXT NOT NULL DEFAULT '',
    score_margin        REAL,
    candidates          JSONB NOT NULL,
    -- coded | refused | error | released (back to the queue without a result)
    outcome             TEXT,
    resolved_at         TIMESTAMPTZ,
    PRIMARY KEY (job_id, website)
);
CREATE INDEX IF NOT EXISTS idx_wz_batch_requests_key ON wz_batch_requests(job_id, request_key);
CREATE INDEX IF NOT EXISTS idx_wz_batch_requests_open ON wz_batch_requests(website) WHERE resolved_at IS NULL;

-- The WZ analysis runs as a process of its own
-- (python -m enrichment.wz_classifier.service), for weeks, beside the app.
-- One row: what the app asks for (desired run | stop, the selection, the
-- budget for the whole request, the judge profile) and what the process
-- reports (state, heartbeat, the pipeline's counters as snapshot, the money
-- spent on this request across restarts, the companies whose contacts it
-- filled, cumulative, so the app knows when to reload its campaign data).
CREATE TABLE IF NOT EXISTS wz_service (
    id                  SMALLINT PRIMARY KEY DEFAULT 1 CHECK (id = 1),
    -- run | stop
    desired             TEXT NOT NULL DEFAULT 'stop',
    selection           JSONB,
    budget_usd          NUMERIC(12,2),
    judge_profile       TEXT,
    requested_at        TIMESTAMPTZ,
    spent_usd           NUMERIC(12,5) NOT NULL DEFAULT 0,
    -- idle | starting | running | stopping | stopped | finished | failed
    state               TEXT NOT NULL DEFAULT 'idle',
    pid                 INTEGER,
    host                TEXT,
    started_at          TIMESTAMPTZ,
    heartbeat_at        TIMESTAMPTZ,
    snapshot            JSONB,
    companies_updated   BIGINT NOT NULL DEFAULT 0,
    last_error          TEXT,
    updated_at          TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

COMMIT;

-- Migration 011: discovery module tables (PostgreSQL)
--
-- The AI market-research module stores its runs and per-run candidates here.
-- Deliberately adds NO column to `companies`: a new column there would ripple
-- into columnar_store.py, filter_engine.py and the parity test suite.
-- Discovered companies are tagged via `companies.source = 'discovery:<slug>'`.
--
-- Run this on existing live databases. New installs / app start: tables are
-- created automatically by the app's former ensure_discovery_tables() startup step.

CREATE TABLE IF NOT EXISTS discovery_runs (
    id                    SERIAL PRIMARY KEY,
    profile_id            TEXT,
    query                 TEXT NOT NULL,
    refined_query         TEXT,
    source_tag            TEXT NOT NULL,
    requested_count       INTEGER NOT NULL DEFAULT 0,
    model                 TEXT,
    status                TEXT NOT NULL DEFAULT 'running',
    candidates_returned   INTEGER NOT NULL DEFAULT 0,
    saved_count           INTEGER NOT NULL DEFAULT 0,
    existing_count        INTEGER NOT NULL DEFAULT 0,
    rejected_count        INTEGER NOT NULL DEFAULT 0,
    tokens_in             INTEGER NOT NULL DEFAULT 0,
    tokens_out            INTEGER NOT NULL DEFAULT 0,
    llm_calls             INTEGER NOT NULL DEFAULT 0,
    error_message         TEXT,
    created_at            TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    completed_at          TIMESTAMPTZ
);

COMMENT ON COLUMN discovery_runs.source_tag IS
    'Value written to companies.source — discovery:<slug-of-refined-query>';

CREATE INDEX IF NOT EXISTS idx_dr_status  ON discovery_runs(status);
CREATE INDEX IF NOT EXISTS idx_dr_created ON discovery_runs(created_at);

CREATE TABLE IF NOT EXISTS discovery_candidates (
    id            SERIAL PRIMARY KEY,
    run_id        INTEGER NOT NULL REFERENCES discovery_runs(id) ON DELETE CASCADE,
    company_id    INTEGER REFERENCES companies(id) ON DELETE SET NULL,
    name          TEXT NOT NULL,
    url           TEXT,
    domain        TEXT NOT NULL,
    status        TEXT NOT NULL DEFAULT 'saved',
    approved      BOOLEAN NOT NULL DEFAULT TRUE,
    reject_reason TEXT,
    http_status   INTEGER,
    final_url     TEXT,
    created_at    TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    UNIQUE (run_id, domain)
);

COMMENT ON COLUMN discovery_candidates.status IS
    'saved | existing | dead_url | denylisted | duplicate | overflow | deleted';
COMMENT ON COLUMN discovery_candidates.approved IS
    'Review flag — FALSE excludes the company from the campaign hand-off';

CREATE INDEX IF NOT EXISTS idx_dc_run     ON discovery_candidates(run_id);
CREATE INDEX IF NOT EXISTS idx_dc_company ON discovery_candidates(company_id);

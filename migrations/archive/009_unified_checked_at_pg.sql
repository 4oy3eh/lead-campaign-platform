-- Migration 009: add unified_checked_at column to companies (PostgreSQL)
-- Stamped by the unified enricher (interactive and night-batch) after a
-- website was processed — regardless of whether CEO/email/industry were found.
-- get_companies_for_unified_enrichment skips companies checked within the
-- last N days (config.json → enrichment.recheck_days, default 120), so sites
-- where the missing data simply does not exist stop burning tokens on every run.
-- Run this on existing live databases. New installs / app start: column added
-- automatically by the app's former _ensure_indexes() startup step.

ALTER TABLE companies ADD COLUMN IF NOT EXISTS unified_checked_at TIMESTAMP;
COMMENT ON COLUMN companies.unified_checked_at IS 'Last time the unified enricher processed this website (cooldown for re-runs)';

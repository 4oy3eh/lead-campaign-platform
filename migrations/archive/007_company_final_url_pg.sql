-- Migration 007: add final_url column to companies (PostgreSQL)
-- Stores the post-redirect URL when a company's website HTTP-redirects to a
-- different domain. Used to deduplicate enrichment runs and resolve relative
-- links in Gemini prompts against the correct base domain.
-- Run this on existing live databases. New installs: column added automatically.

ALTER TABLE companies ADD COLUMN IF NOT EXISTS final_url TEXT;
COMMENT ON COLUMN companies.final_url IS 'Post-redirect URL when companies.website redirects to a different domain';

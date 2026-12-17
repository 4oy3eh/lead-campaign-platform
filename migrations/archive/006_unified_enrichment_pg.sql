-- Migration 006: add contact_form_page_url column to companies (PostgreSQL)
-- Run this on existing live databases that were created before this migration.
-- New installations: column is added automatically via CREATE TABLE definition.

ALTER TABLE companies ADD COLUMN IF NOT EXISTS contact_form_page_url TEXT;
COMMENT ON COLUMN companies.contact_form_page_url IS 'URL of the page where the contact form lives (not the form action/submission endpoint)';

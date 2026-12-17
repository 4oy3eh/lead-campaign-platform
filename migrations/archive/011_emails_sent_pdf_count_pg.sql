-- Migration 011: add pdf_count to emails_sent (PostgreSQL)
-- Records how many PDF letters (0/1/2) were attached to each campaign email so
-- the followup re-attaches exactly the same set. Defaults to 2 (the previous
-- always-two-PDFs behavior), so existing rows keep their original meaning.
-- New installs: column added automatically by CREATE_EMAILS_SENT_TABLE /
-- ensure_profile_tables(). This migration backfills existing live databases,
-- including every per-profile emails_sent_<profile> table.

ALTER TABLE emails_sent ADD COLUMN IF NOT EXISTS pdf_count INTEGER DEFAULT 2;

DO $$
DECLARE
    tbl text;
BEGIN
    FOR tbl IN
        SELECT tablename
        FROM pg_tables
        WHERE schemaname = 'public'
          AND tablename LIKE 'emails_sent\_%'
    LOOP
        EXECUTE format(
            'ALTER TABLE %I ADD COLUMN IF NOT EXISTS pdf_count INTEGER DEFAULT 2',
            tbl
        );
    END LOOP;
END $$;

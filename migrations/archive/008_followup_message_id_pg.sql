-- Migration 008: add followup_message_id to emails_sent (PostgreSQL)
-- Preserves smtp_message_id as the original email's Message-ID so IMAP can
-- match replies to both the first email and the follow-up independently.
-- Run on existing live databases. New installs: column added automatically.

ALTER TABLE emails_sent ADD COLUMN IF NOT EXISTS followup_message_id VARCHAR(255);

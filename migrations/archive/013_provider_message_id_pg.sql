-- 013: the id the transport assigned, alongside the one we generated.
--
-- Amazon SES overwrites the Message-ID header with a value of its own (AWS
-- documents this, together with Date), so the id this app persists as
-- smtp_message_id is not the id that went out. Every SES bounce and complaint
-- event keys on the provider's value and on nothing else: without this column
-- a send can never be reconciled with the report that it bounced.
--
-- Left NULL on the SMTP path on purpose - there our own Message-ID is what
-- reaches the recipient, so there is nothing to reconcile.
--
-- Per-profile tables get the same column from
-- PostgresManager.ensure_profile_tables(); this covers the legacy global one.

ALTER TABLE emails_sent ADD COLUMN IF NOT EXISTS provider_message_id VARCHAR(255);

-- Migration 012: cache one compact document per crawled website (PostgreSQL).
--
-- Feeds the planned WZ 2025 classification: enrichment/site_extractor turns a
-- lead's website into a single dense text block, and this table keeps it so a
-- re-run reads the verdict instead of re-crawling. Rows for dead and junk
-- sites are kept deliberately — knowing a domain does not resolve, or serves a
-- PHP backtrace, is worth exactly as much as the text from one that works.
--
-- Keyed by website rather than company_id: several companies routinely share
-- one site, and crawling per company would multiply the network cost by the
-- duplicate factor for no new information.
--
-- The application creates this table itself at startup
-- (the former ensure_site_crawl_cache startup step); this file exists so the schema
-- can also be applied to a database by hand.
--
-- Usage:
--     psql -d <database> -f migrations/archive/012_site_crawl_cache_pg.sql

CREATE TABLE IF NOT EXISTS site_crawl_cache (
    website      TEXT PRIMARY KEY,
    final_url    TEXT,
    -- JSON serialisation of CompactSiteDoc. Opaque to the database on
    -- purpose, so the document format can change without a migration.
    compact_doc  TEXT,
    -- sha256 of the assembled text: unchanged hash means nothing downstream
    -- needs recomputing, whatever changed in the site's markup.
    content_hash TEXT,
    signal_score INTEGER NOT NULL DEFAULT 0,
    fetch_method TEXT,
    -- ok | empty | dead | junk
    status       TEXT NOT NULL DEFAULT 'empty',
    fetched_at   TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

-- Named idx_site_crawl_*, not idx_scc_*: index names are unique per schema and
-- scheduled_campaign_companies already owns idx_scc_status. CREATE INDEX IF NOT
-- EXISTS matches on the name alone, so the shorter prefix silently created
-- nothing here and left status unindexed.
CREATE INDEX IF NOT EXISTS idx_site_crawl_status  ON site_crawl_cache(status);
CREATE INDEX IF NOT EXISTS idx_site_crawl_fetched ON site_crawl_cache(fetched_at);

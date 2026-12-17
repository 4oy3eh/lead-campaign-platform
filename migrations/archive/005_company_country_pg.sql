-- Migration 005: add country column to companies (PostgreSQL)
ALTER TABLE companies ADD COLUMN IF NOT EXISTS country VARCHAR(2) DEFAULT NULL;
COMMENT ON COLUMN companies.country IS 'ISO 3166-1 alpha-2: DE, FR, US, FI etc.';
CREATE INDEX IF NOT EXISTS idx_companies_country ON companies(country);

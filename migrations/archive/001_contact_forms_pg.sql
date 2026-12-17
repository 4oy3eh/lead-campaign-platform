-- ============================================================
-- contact_forms: результат анализа формы (один к одному с companies)
-- ============================================================
CREATE TABLE IF NOT EXISTS contact_forms (
    id               SERIAL PRIMARY KEY,
    company_id       INTEGER NOT NULL UNIQUE REFERENCES companies(id) ON DELETE CASCADE,
    website          TEXT,
    status           VARCHAR(20) NOT NULL DEFAULT 'unknown',
    prepared_at      TIMESTAMP,
    contact_page_url TEXT,
    form_action      TEXT,
    form_method      VARCHAR(10),
    form_fields      JSONB,
    has_captcha      BOOLEAN NOT NULL DEFAULT FALSE,
    is_js_only       BOOLEAN NOT NULL DEFAULT FALSE,
    created_at       TIMESTAMP NOT NULL DEFAULT NOW(),
    updated_at       TIMESTAMP NOT NULL DEFAULT NOW()
);

CREATE INDEX IF NOT EXISTS idx_cf_company_id ON contact_forms(company_id);
CREATE INDEX IF NOT EXISTS idx_cf_status     ON contact_forms(status);

-- ============================================================
-- contact_form_messages: уже существует, добавить колонку
-- skip_reason значения: no_form | captcha | js_only
-- ============================================================
ALTER TABLE contact_form_messages
    ADD COLUMN IF NOT EXISTS skip_reason VARCHAR(20);

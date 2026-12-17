-- Base schema of the application database (PostgreSQL).
--
-- A schema-only pg_dump of the production database (PostgreSQL 17), taken on
-- 2026-12-02 and cleaned: legacy tables the app no longer reads (campaigns,
-- emails, settings, contact_form_messages, companies_test, two views and the
-- old update_updated_at_column trigger) are left out; the per-profile tables
-- emails_sent_<uuid> / contact_forms_sent_<uuid> are created at runtime by
-- database.profile_tables.ProfileTables.ensure_profile_tables().
--
-- The Alembic revision 0001_baseline applies this file once, on a database
-- without a companies table. The columns is_excluded / exclude_reason are
-- legacy and kept only because this is a faithful copy of the live schema:
-- application code never reads, filters by or writes them.

SET statement_timeout = 0;
SET lock_timeout = 0;
SET client_encoding = 'UTF8';
SET standard_conforming_strings = on;
SET check_function_bodies = false;
SET client_min_messages = warning;

-- FUNCTION: bafa_companies_touch_updated_at()
CREATE FUNCTION public.bafa_companies_touch_updated_at() RETURNS trigger
    LANGUAGE plpgsql
    AS $$
                BEGIN
                    NEW.updated_at = NOW();
                    RETURN NEW;
                END;
                $$;

-- TABLE: app_stats
CREATE TABLE public.app_stats (
    stat_date text NOT NULL,
    key text NOT NULL,
    value integer DEFAULT 0 NOT NULL
);

-- TABLE: companies
CREATE TABLE public.companies (
    id integer NOT NULL,
    name character varying(255) NOT NULL,
    address text,
    plz character varying(10),
    city character varying(100),
    phone character varying(50),
    website character varying(255),
    email character varying(255),
    ceo_name character varying(255),
    ceo_gender character varying(10),
    industry character varying(100),
    data_quality_score integer,
    source character varying(50),
    created_at timestamp without time zone DEFAULT CURRENT_TIMESTAMP,
    updated_at timestamp without time zone DEFAULT CURRENT_TIMESTAMP,
    is_excluded boolean DEFAULT false,
    exclude_reason character varying(255),
    needs_verification boolean DEFAULT false,
    validation_status character varying(50),
    validation_notes text,
    last_validated_at timestamp without time zone,
    impressum_text text,
    impressum_url character varying(500),
    impressum_scraped_at timestamp without time zone,
    ai_extracted_at timestamp without time zone,
    other_executives text,
    contact_form_found boolean DEFAULT false,
    contact_form_method character varying(10),
    contact_form_action character varying(500),
    contact_form_fields jsonb,
    contact_form_has_captcha boolean DEFAULT false,
    contact_form_captcha_type character varying(50),
    contact_form_is_js_protected boolean DEFAULT false,
    contact_form_scraped_at timestamp without time zone,
    about_url text,
    services_url text,
    country character varying(100) DEFAULT NULL::character varying,
    industry_ai_category text,
    industry_ai_subcategory text,
    junk_website boolean DEFAULT false,
    osm_id bigint,
    district text,
    final_url text,
    unified_checked_at timestamp without time zone,
    CONSTRAINT companies_ceo_gender_check CHECK (((ceo_gender)::text = ANY (ARRAY[('Herr'::character varying)::text, ('Frau'::character varying)::text, (NULL::character varying)::text]))),
    CONSTRAINT companies_data_quality_score_check CHECK (((data_quality_score >= 0) AND (data_quality_score <= 100)))
);

-- COMMENT: TABLE companies
COMMENT ON TABLE public.companies IS 'Companies table - cleaned schema 2025-01-23';

-- COMMENT: COLUMN companies.needs_verification
COMMENT ON COLUMN public.companies.needs_verification IS 'TRUE if requires manual review or AI verification';

-- COMMENT: COLUMN companies.validation_status
COMMENT ON COLUMN public.companies.validation_status IS 'Status: valid, broken, social_media, pending, timeout, ssl_error';

-- COMMENT: COLUMN companies.validation_notes
COMMENT ON COLUMN public.companies.validation_notes IS 'Details about validation result or errors';

-- COMMENT: COLUMN companies.last_validated_at
COMMENT ON COLUMN public.companies.last_validated_at IS 'Last time the website URL was validated';

-- COMMENT: COLUMN companies.country
COMMENT ON COLUMN public.companies.country IS 'ISO 3166-1 alpha-2: DE, FR, US, FI etc.';

-- SEQUENCE: companies_id_seq
CREATE SEQUENCE public.companies_id_seq
    AS integer
    START WITH 1
    INCREMENT BY 1
    NO MINVALUE
    NO MAXVALUE
    CACHE 1;

-- SEQUENCE OWNED BY: companies_id_seq
ALTER SEQUENCE public.companies_id_seq OWNED BY public.companies.id;

-- TABLE: contact_forms
CREATE TABLE public.contact_forms (
    id integer NOT NULL,
    company_id integer NOT NULL,
    website text,
    status character varying(20) DEFAULT 'unknown'::character varying NOT NULL,
    prepared_at timestamp without time zone,
    contact_page_url text,
    form_action text,
    form_method character varying(10),
    form_fields jsonb,
    has_captcha boolean DEFAULT false NOT NULL,
    is_js_only boolean DEFAULT false NOT NULL,
    created_at timestamp without time zone DEFAULT now() NOT NULL,
    updated_at timestamp without time zone DEFAULT now() NOT NULL
);

-- SEQUENCE: contact_forms_id_seq
CREATE SEQUENCE public.contact_forms_id_seq
    AS integer
    START WITH 1
    INCREMENT BY 1
    NO MINVALUE
    NO MAXVALUE
    CACHE 1;

-- SEQUENCE OWNED BY: contact_forms_id_seq
ALTER SEQUENCE public.contact_forms_id_seq OWNED BY public.contact_forms.id;

-- TABLE: contact_forms_sent
CREATE TABLE public.contact_forms_sent (
    id integer NOT NULL,
    company_id integer,
    message_id integer,
    sent_at timestamp without time zone DEFAULT now(),
    status character varying(50),
    error_message text
);

-- SEQUENCE: contact_forms_sent_id_seq
CREATE SEQUENCE public.contact_forms_sent_id_seq
    AS integer
    START WITH 1
    INCREMENT BY 1
    NO MINVALUE
    NO MAXVALUE
    CACHE 1;

-- SEQUENCE OWNED BY: contact_forms_sent_id_seq
ALTER SEQUENCE public.contact_forms_sent_id_seq OWNED BY public.contact_forms_sent.id;

-- TABLE: discovery_candidates
CREATE TABLE public.discovery_candidates (
    id integer NOT NULL,
    run_id integer NOT NULL,
    company_id integer,
    name text NOT NULL,
    url text,
    domain text NOT NULL,
    status text DEFAULT 'saved'::text NOT NULL,
    approved boolean DEFAULT true NOT NULL,
    reject_reason text,
    http_status integer,
    final_url text,
    created_at timestamp with time zone DEFAULT now() NOT NULL
);

-- SEQUENCE: discovery_candidates_id_seq
CREATE SEQUENCE public.discovery_candidates_id_seq
    AS integer
    START WITH 1
    INCREMENT BY 1
    NO MINVALUE
    NO MAXVALUE
    CACHE 1;

-- SEQUENCE OWNED BY: discovery_candidates_id_seq
ALTER SEQUENCE public.discovery_candidates_id_seq OWNED BY public.discovery_candidates.id;

-- TABLE: discovery_runs
CREATE TABLE public.discovery_runs (
    id integer NOT NULL,
    profile_id text,
    query text NOT NULL,
    refined_query text,
    source_tag text NOT NULL,
    requested_count integer DEFAULT 0 NOT NULL,
    model text,
    status text DEFAULT 'running'::text NOT NULL,
    candidates_returned integer DEFAULT 0 NOT NULL,
    saved_count integer DEFAULT 0 NOT NULL,
    existing_count integer DEFAULT 0 NOT NULL,
    rejected_count integer DEFAULT 0 NOT NULL,
    tokens_in integer DEFAULT 0 NOT NULL,
    tokens_out integer DEFAULT 0 NOT NULL,
    llm_calls integer DEFAULT 0 NOT NULL,
    error_message text,
    created_at timestamp with time zone DEFAULT now() NOT NULL,
    completed_at timestamp with time zone
);

-- SEQUENCE: discovery_runs_id_seq
CREATE SEQUENCE public.discovery_runs_id_seq
    AS integer
    START WITH 1
    INCREMENT BY 1
    NO MINVALUE
    NO MAXVALUE
    CACHE 1;

-- SEQUENCE OWNED BY: discovery_runs_id_seq
ALTER SEQUENCE public.discovery_runs_id_seq OWNED BY public.discovery_runs.id;

-- TABLE: emails_sent
CREATE TABLE public.emails_sent (
    id integer NOT NULL,
    company_id integer,
    message_id integer,
    recipient_email character varying(255),
    recipient_name character varying(255),
    sent_at timestamp without time zone DEFAULT now(),
    status character varying(50),
    error_message text,
    exported boolean DEFAULT false,
    letter_date_1 text,
    letter_date_2 text,
    smtp_message_id character varying(255),
    ki_text text,
    first_sent_at timestamp without time zone
);

-- SEQUENCE: emails_sent_id_seq
CREATE SEQUENCE public.emails_sent_id_seq
    AS integer
    START WITH 1
    INCREMENT BY 1
    NO MINVALUE
    NO MAXVALUE
    CACHE 1;

-- SEQUENCE OWNED BY: emails_sent_id_seq
ALTER SEQUENCE public.emails_sent_id_seq OWNED BY public.emails_sent.id;

-- TABLE: scheduled_campaign_companies
CREATE TABLE public.scheduled_campaign_companies (
    id integer NOT NULL,
    scheduled_campaign_id integer NOT NULL,
    company_id integer NOT NULL,
    status text DEFAULT 'reserved'::text NOT NULL,
    error_message text,
    sent_at timestamp with time zone
);

-- SEQUENCE: scheduled_campaign_companies_id_seq
CREATE SEQUENCE public.scheduled_campaign_companies_id_seq
    AS integer
    START WITH 1
    INCREMENT BY 1
    NO MINVALUE
    NO MAXVALUE
    CACHE 1;

-- SEQUENCE OWNED BY: scheduled_campaign_companies_id_seq
ALTER SEQUENCE public.scheduled_campaign_companies_id_seq OWNED BY public.scheduled_campaign_companies.id;

-- TABLE: scheduled_campaigns
CREATE TABLE public.scheduled_campaigns (
    id integer NOT NULL,
    profile_id text NOT NULL,
    profile_name text NOT NULL,
    name text NOT NULL,
    campaign_type text DEFAULT 'email'::text NOT NULL,
    send_contact_forms smallint DEFAULT 0 NOT NULL,
    scheduled_date text NOT NULL,
    time_start text NOT NULL,
    time_end text NOT NULL,
    status text DEFAULT 'pending'::text NOT NULL,
    filter_params text,
    campaign_settings text,
    company_count integer DEFAULT 0 NOT NULL,
    sent_count integer DEFAULT 0 NOT NULL,
    failed_count integer DEFAULT 0 NOT NULL,
    created_at timestamp with time zone DEFAULT now() NOT NULL,
    started_at timestamp with time zone,
    completed_at timestamp with time zone,
    notes text,
    parent_id integer,
    is_test smallint DEFAULT 0 NOT NULL
);

-- SEQUENCE: scheduled_campaigns_id_seq
CREATE SEQUENCE public.scheduled_campaigns_id_seq
    AS integer
    START WITH 1
    INCREMENT BY 1
    NO MINVALUE
    NO MAXVALUE
    CACHE 1;

-- SEQUENCE OWNED BY: scheduled_campaigns_id_seq
ALTER SEQUENCE public.scheduled_campaigns_id_seq OWNED BY public.scheduled_campaigns.id;

-- TABLE: scheduled_followups
CREATE TABLE public.scheduled_followups (
    id integer NOT NULL,
    campaign_id integer,
    profile_id text NOT NULL,
    profile_name text NOT NULL,
    scheduled_date text NOT NULL,
    time_start text,
    delay_seconds integer,
    status text DEFAULT 'pending'::text NOT NULL,
    imap_done smallint DEFAULT 0 NOT NULL,
    sent_count integer DEFAULT 0 NOT NULL,
    failed_count integer DEFAULT 0 NOT NULL,
    email_sent_ids text,
    created_at timestamp with time zone DEFAULT now() NOT NULL,
    started_at timestamp with time zone,
    completed_at timestamp with time zone,
    last_error text
);

-- SEQUENCE: scheduled_followups_id_seq
CREATE SEQUENCE public.scheduled_followups_id_seq
    AS integer
    START WITH 1
    INCREMENT BY 1
    NO MINVALUE
    NO MAXVALUE
    CACHE 1;

-- SEQUENCE OWNED BY: scheduled_followups_id_seq
ALTER SEQUENCE public.scheduled_followups_id_seq OWNED BY public.scheduled_followups.id;

-- TABLE: sent_log
CREATE TABLE public.sent_log (
    id bigint NOT NULL,
    profile_key text NOT NULL,
    channel text NOT NULL,
    src_id integer NOT NULL,
    company_id integer NOT NULL,
    sent_at timestamp without time zone NOT NULL,
    status character varying(50)
);

-- SEQUENCE: sent_log_id_seq
CREATE SEQUENCE public.sent_log_id_seq
    START WITH 1
    INCREMENT BY 1
    NO MINVALUE
    NO MAXVALUE
    CACHE 1;

-- SEQUENCE OWNED BY: sent_log_id_seq
ALTER SEQUENCE public.sent_log_id_seq OWNED BY public.sent_log.id;

-- TABLE: site_crawl_cache
CREATE TABLE public.site_crawl_cache (
    website text NOT NULL,
    final_url text,
    compact_doc text,
    content_hash text,
    signal_score integer DEFAULT 0 NOT NULL,
    fetch_method text,
    status text DEFAULT 'empty'::text NOT NULL,
    fetched_at timestamp with time zone DEFAULT now() NOT NULL
);

-- TABLE: wz_batch_jobs
CREATE TABLE public.wz_batch_jobs (
    id integer NOT NULL,
    run_id integer NOT NULL,
    display_name text NOT NULL,
    job_name text,
    input_file text,
    result_file text,
    results_path text,
    results_sha256 text,
    state text DEFAULT 'preparing'::text NOT NULL,
    request_count integer DEFAULT 0 NOT NULL,
    website_count integer DEFAULT 0 NOT NULL,
    worst_case_usd numeric(12,5) DEFAULT 0 NOT NULL,
    estimated_usd numeric(12,5) DEFAULT 0 NOT NULL,
    actual_usd numeric(12,5) DEFAULT 0 NOT NULL,
    prompt_tokens bigint DEFAULT 0 NOT NULL,
    output_tokens bigint DEFAULT 0 NOT NULL,
    thinking_tokens bigint DEFAULT 0 NOT NULL,
    cached_tokens bigint DEFAULT 0 NOT NULL,
    error text,
    host text,
    created_at timestamp with time zone DEFAULT now() NOT NULL,
    submitted_at timestamp with time zone,
    completed_at timestamp with time zone,
    resolved_at timestamp with time zone,
    updated_at timestamp with time zone DEFAULT now() NOT NULL,
    estimated_tokens bigint,
    task text,
    model text,
    prompt_sha256 text
);

-- SEQUENCE: wz_batch_jobs_id_seq
CREATE SEQUENCE public.wz_batch_jobs_id_seq
    AS integer
    START WITH 1
    INCREMENT BY 1
    NO MINVALUE
    NO MAXVALUE
    CACHE 1;

-- SEQUENCE OWNED BY: wz_batch_jobs_id_seq
ALTER SEQUENCE public.wz_batch_jobs_id_seq OWNED BY public.wz_batch_jobs.id;

-- TABLE: wz_batch_requests
CREATE TABLE public.wz_batch_requests (
    job_id integer NOT NULL,
    website text NOT NULL,
    request_key text NOT NULL,
    is_primary boolean NOT NULL,
    content_hash text NOT NULL,
    language text DEFAULT ''::text NOT NULL,
    score_margin real,
    candidates jsonb NOT NULL,
    outcome text,
    resolved_at timestamp with time zone
);

-- TABLE: wz_retrieval_cache
CREATE TABLE public.wz_retrieval_cache (
    website text NOT NULL,
    content_hash text NOT NULL,
    embedding_space_key text NOT NULL,
    index_sha256 text NOT NULL,
    candidates jsonb NOT NULL,
    created_at timestamp with time zone DEFAULT now() NOT NULL
);

-- TABLE: wz_runs
CREATE TABLE public.wz_runs (
    id integer NOT NULL,
    config_key text NOT NULL,
    classifier_version text NOT NULL,
    wz_version text NOT NULL,
    judge_model text NOT NULL,
    thinking_budget integer DEFAULT 0 NOT NULL,
    thinking_level text DEFAULT ''::text NOT NULL,
    temperature real DEFAULT 0 NOT NULL,
    max_output_tokens integer DEFAULT 0 NOT NULL,
    top_k smallint NOT NULL,
    execution_mode text DEFAULT 'interactive'::text NOT NULL,
    variant text DEFAULT ''::text NOT NULL,
    prompt_sha256 text NOT NULL,
    catalog_sha256 text DEFAULT ''::text NOT NULL,
    embedding_space_key text NOT NULL,
    index_sha256 text NOT NULL,
    published boolean DEFAULT false NOT NULL,
    status text DEFAULT 'running'::text NOT NULL,
    sites_coded integer DEFAULT 0 NOT NULL,
    sites_refused integer DEFAULT 0 NOT NULL,
    sites_failed integer DEFAULT 0 NOT NULL,
    sites_reused integer DEFAULT 0 NOT NULL,
    prompt_tokens bigint DEFAULT 0 NOT NULL,
    output_tokens bigint DEFAULT 0 NOT NULL,
    thinking_tokens bigint DEFAULT 0 NOT NULL,
    cached_tokens bigint DEFAULT 0 NOT NULL,
    embed_chars bigint DEFAULT 0 NOT NULL,
    cost_usd numeric(12,5) DEFAULT 0 NOT NULL,
    host text,
    notes text,
    created_at timestamp with time zone DEFAULT now() NOT NULL,
    updated_at timestamp with time zone DEFAULT now() NOT NULL,
    finished_at timestamp with time zone,
    candidate_config text,
    contacts_sha256 text,
    contacts_prompt_tokens bigint,
    contacts_output_tokens bigint,
    contacts_cost_usd numeric(12,5),
    judge_profile text
);

-- SEQUENCE: wz_runs_id_seq
CREATE SEQUENCE public.wz_runs_id_seq
    AS integer
    START WITH 1
    INCREMENT BY 1
    NO MINVALUE
    NO MAXVALUE
    CACHE 1;

-- SEQUENCE OWNED BY: wz_runs_id_seq
ALTER SEQUENCE public.wz_runs_id_seq OWNED BY public.wz_runs.id;

-- TABLE: wz_service
CREATE TABLE public.wz_service (
    id smallint DEFAULT 1 NOT NULL,
    desired text DEFAULT 'stop'::text NOT NULL,
    selection jsonb,
    budget_usd numeric(12,2),
    judge_profile text,
    requested_at timestamp with time zone,
    spent_usd numeric(12,5) DEFAULT 0 NOT NULL,
    state text DEFAULT 'idle'::text NOT NULL,
    pid integer,
    host text,
    started_at timestamp with time zone,
    heartbeat_at timestamp with time zone,
    snapshot jsonb,
    companies_updated bigint DEFAULT 0 NOT NULL,
    last_error text,
    updated_at timestamp with time zone DEFAULT now() NOT NULL,
    CONSTRAINT wz_service_id_check CHECK ((id = 1))
);

-- TABLE: wz_site_codes
CREATE TABLE public.wz_site_codes (
    website text NOT NULL,
    run_id integer NOT NULL,
    rank smallint NOT NULL,
    code text NOT NULL,
    confidence real,
    self_confidence text,
    retriever_rank smallint
);

-- TABLE: wz_site_current
CREATE TABLE public.wz_site_current (
    website text NOT NULL,
    run_id integer NOT NULL
);

-- TABLE: wz_site_results
CREATE TABLE public.wz_site_results (
    website text NOT NULL,
    run_id integer NOT NULL,
    content_hash text NOT NULL,
    outcome text NOT NULL,
    language text DEFAULT ''::text NOT NULL,
    language_mismatch boolean DEFAULT false NOT NULL,
    score_margin real,
    evidence text,
    reasoning text,
    error text,
    attempts smallint DEFAULT 1 NOT NULL,
    pending_hash text,
    pending_attempts smallint DEFAULT 0 NOT NULL,
    pending_error text,
    prompt_tokens integer DEFAULT 0 NOT NULL,
    output_tokens integer DEFAULT 0 NOT NULL,
    thinking_tokens integer DEFAULT 0 NOT NULL,
    classified_at timestamp with time zone DEFAULT now() NOT NULL,
    contacts jsonb,
    contacts_applied_at timestamp with time zone,
    CONSTRAINT wz_site_results_outcome_check CHECK ((outcome = ANY (ARRAY['coded'::text, 'refused'::text, 'error'::text])))
);

-- DEFAULT: companies id
ALTER TABLE ONLY public.companies ALTER COLUMN id SET DEFAULT nextval('public.companies_id_seq'::regclass);

-- DEFAULT: contact_forms id
ALTER TABLE ONLY public.contact_forms ALTER COLUMN id SET DEFAULT nextval('public.contact_forms_id_seq'::regclass);

-- DEFAULT: contact_forms_sent id
ALTER TABLE ONLY public.contact_forms_sent ALTER COLUMN id SET DEFAULT nextval('public.contact_forms_sent_id_seq'::regclass);

-- DEFAULT: discovery_candidates id
ALTER TABLE ONLY public.discovery_candidates ALTER COLUMN id SET DEFAULT nextval('public.discovery_candidates_id_seq'::regclass);

-- DEFAULT: discovery_runs id
ALTER TABLE ONLY public.discovery_runs ALTER COLUMN id SET DEFAULT nextval('public.discovery_runs_id_seq'::regclass);

-- DEFAULT: emails_sent id
ALTER TABLE ONLY public.emails_sent ALTER COLUMN id SET DEFAULT nextval('public.emails_sent_id_seq'::regclass);

-- DEFAULT: scheduled_campaign_companies id
ALTER TABLE ONLY public.scheduled_campaign_companies ALTER COLUMN id SET DEFAULT nextval('public.scheduled_campaign_companies_id_seq'::regclass);

-- DEFAULT: scheduled_campaigns id
ALTER TABLE ONLY public.scheduled_campaigns ALTER COLUMN id SET DEFAULT nextval('public.scheduled_campaigns_id_seq'::regclass);

-- DEFAULT: scheduled_followups id
ALTER TABLE ONLY public.scheduled_followups ALTER COLUMN id SET DEFAULT nextval('public.scheduled_followups_id_seq'::regclass);

-- DEFAULT: sent_log id
ALTER TABLE ONLY public.sent_log ALTER COLUMN id SET DEFAULT nextval('public.sent_log_id_seq'::regclass);

-- DEFAULT: wz_batch_jobs id
ALTER TABLE ONLY public.wz_batch_jobs ALTER COLUMN id SET DEFAULT nextval('public.wz_batch_jobs_id_seq'::regclass);

-- DEFAULT: wz_runs id
ALTER TABLE ONLY public.wz_runs ALTER COLUMN id SET DEFAULT nextval('public.wz_runs_id_seq'::regclass);

-- CONSTRAINT: app_stats app_stats_pkey
ALTER TABLE ONLY public.app_stats
    ADD CONSTRAINT app_stats_pkey PRIMARY KEY (stat_date, key);

-- CONSTRAINT: companies companies_pkey
ALTER TABLE ONLY public.companies
    ADD CONSTRAINT companies_pkey PRIMARY KEY (id);

-- CONSTRAINT: contact_forms contact_forms_company_id_key
ALTER TABLE ONLY public.contact_forms
    ADD CONSTRAINT contact_forms_company_id_key UNIQUE (company_id);

-- CONSTRAINT: contact_forms contact_forms_pkey
ALTER TABLE ONLY public.contact_forms
    ADD CONSTRAINT contact_forms_pkey PRIMARY KEY (id);

-- CONSTRAINT: contact_forms_sent contact_forms_sent_pkey
ALTER TABLE ONLY public.contact_forms_sent
    ADD CONSTRAINT contact_forms_sent_pkey PRIMARY KEY (id);

-- CONSTRAINT: discovery_candidates discovery_candidates_pkey
ALTER TABLE ONLY public.discovery_candidates
    ADD CONSTRAINT discovery_candidates_pkey PRIMARY KEY (id);

-- CONSTRAINT: discovery_candidates discovery_candidates_run_id_domain_key
ALTER TABLE ONLY public.discovery_candidates
    ADD CONSTRAINT discovery_candidates_run_id_domain_key UNIQUE (run_id, domain);

-- CONSTRAINT: discovery_runs discovery_runs_pkey
ALTER TABLE ONLY public.discovery_runs
    ADD CONSTRAINT discovery_runs_pkey PRIMARY KEY (id);

-- CONSTRAINT: emails_sent emails_sent_pkey
ALTER TABLE ONLY public.emails_sent
    ADD CONSTRAINT emails_sent_pkey PRIMARY KEY (id);

-- CONSTRAINT: scheduled_campaign_companies scheduled_campaign_companies_pkey
ALTER TABLE ONLY public.scheduled_campaign_companies
    ADD CONSTRAINT scheduled_campaign_companies_pkey PRIMARY KEY (id);

-- CONSTRAINT: scheduled_campaign_companies scheduled_campaign_companies_scheduled_campaign_id_company__key
ALTER TABLE ONLY public.scheduled_campaign_companies
    ADD CONSTRAINT scheduled_campaign_companies_scheduled_campaign_id_company__key UNIQUE (scheduled_campaign_id, company_id);

-- CONSTRAINT: scheduled_campaigns scheduled_campaigns_pkey
ALTER TABLE ONLY public.scheduled_campaigns
    ADD CONSTRAINT scheduled_campaigns_pkey PRIMARY KEY (id);

-- CONSTRAINT: scheduled_followups scheduled_followups_pkey
ALTER TABLE ONLY public.scheduled_followups
    ADD CONSTRAINT scheduled_followups_pkey PRIMARY KEY (id);

-- CONSTRAINT: sent_log sent_log_pkey
ALTER TABLE ONLY public.sent_log
    ADD CONSTRAINT sent_log_pkey PRIMARY KEY (id);

-- CONSTRAINT: sent_log sent_log_profile_key_channel_src_id_key
ALTER TABLE ONLY public.sent_log
    ADD CONSTRAINT sent_log_profile_key_channel_src_id_key UNIQUE (profile_key, channel, src_id);

-- CONSTRAINT: site_crawl_cache site_crawl_cache_pkey
ALTER TABLE ONLY public.site_crawl_cache
    ADD CONSTRAINT site_crawl_cache_pkey PRIMARY KEY (website);

-- CONSTRAINT: wz_batch_jobs wz_batch_jobs_display_name_key
ALTER TABLE ONLY public.wz_batch_jobs
    ADD CONSTRAINT wz_batch_jobs_display_name_key UNIQUE (display_name);

-- CONSTRAINT: wz_batch_jobs wz_batch_jobs_job_name_key
ALTER TABLE ONLY public.wz_batch_jobs
    ADD CONSTRAINT wz_batch_jobs_job_name_key UNIQUE (job_name);

-- CONSTRAINT: wz_batch_jobs wz_batch_jobs_pkey
ALTER TABLE ONLY public.wz_batch_jobs
    ADD CONSTRAINT wz_batch_jobs_pkey PRIMARY KEY (id);

-- CONSTRAINT: wz_batch_requests wz_batch_requests_pkey
ALTER TABLE ONLY public.wz_batch_requests
    ADD CONSTRAINT wz_batch_requests_pkey PRIMARY KEY (job_id, website);

-- CONSTRAINT: wz_retrieval_cache wz_retrieval_cache_pkey
ALTER TABLE ONLY public.wz_retrieval_cache
    ADD CONSTRAINT wz_retrieval_cache_pkey PRIMARY KEY (website, embedding_space_key, index_sha256);

-- CONSTRAINT: wz_runs wz_runs_config_key_key
ALTER TABLE ONLY public.wz_runs
    ADD CONSTRAINT wz_runs_config_key_key UNIQUE (config_key);

-- CONSTRAINT: wz_runs wz_runs_pkey
ALTER TABLE ONLY public.wz_runs
    ADD CONSTRAINT wz_runs_pkey PRIMARY KEY (id);

-- CONSTRAINT: wz_service wz_service_pkey
ALTER TABLE ONLY public.wz_service
    ADD CONSTRAINT wz_service_pkey PRIMARY KEY (id);

-- CONSTRAINT: wz_site_codes wz_site_codes_pkey
ALTER TABLE ONLY public.wz_site_codes
    ADD CONSTRAINT wz_site_codes_pkey PRIMARY KEY (website, run_id, rank);

-- CHECK CONSTRAINT: wz_site_codes wz_site_codes_rank_check
ALTER TABLE public.wz_site_codes
    ADD CONSTRAINT wz_site_codes_rank_check CHECK (((rank >= 1) AND (rank <= 4))) NOT VALID;

-- CONSTRAINT: wz_site_current wz_site_current_pkey
ALTER TABLE ONLY public.wz_site_current
    ADD CONSTRAINT wz_site_current_pkey PRIMARY KEY (website);

-- CONSTRAINT: wz_site_results wz_site_results_pkey
ALTER TABLE ONLY public.wz_site_results
    ADD CONSTRAINT wz_site_results_pkey PRIMARY KEY (website, run_id);

-- INDEX: idx_cf_company_id
CREATE INDEX idx_cf_company_id ON public.contact_forms USING btree (company_id);

-- INDEX: idx_cf_status
CREATE INDEX idx_cf_status ON public.contact_forms USING btree (status);

-- INDEX: idx_companies_city
CREATE INDEX idx_companies_city ON public.companies USING btree (city);

-- INDEX: idx_companies_country
CREATE INDEX idx_companies_country ON public.companies USING btree (country);

-- INDEX: idx_companies_email
CREATE INDEX idx_companies_email ON public.companies USING btree (email) WHERE (email IS NOT NULL);

-- INDEX: idx_companies_final_url
CREATE INDEX idx_companies_final_url ON public.companies USING btree (final_url) WHERE (final_url IS NOT NULL);

-- INDEX: idx_companies_industry
CREATE INDEX idx_companies_industry ON public.companies USING btree (industry);

-- INDEX: idx_companies_is_excluded
CREATE INDEX idx_companies_is_excluded ON public.companies USING btree (is_excluded);

-- INDEX: idx_companies_junk_website
CREATE INDEX idx_companies_junk_website ON public.companies USING btree (junk_website);

-- INDEX: idx_companies_name_search
CREATE INDEX idx_companies_name_search ON public.companies USING gin (to_tsvector('german'::regconfig, (name)::text));

-- INDEX: idx_companies_osm_id
CREATE UNIQUE INDEX idx_companies_osm_id ON public.companies USING btree (osm_id) WHERE (osm_id IS NOT NULL);

-- INDEX: idx_companies_plz
CREATE INDEX idx_companies_plz ON public.companies USING btree (plz);

-- INDEX: idx_companies_source
CREATE INDEX idx_companies_source ON public.companies USING btree (source);

-- INDEX: idx_companies_source_lower
CREATE INDEX idx_companies_source_lower ON public.companies USING btree (lower((source)::text));

-- INDEX: idx_companies_updated_at
CREATE INDEX idx_companies_updated_at ON public.companies USING btree (updated_at);

-- INDEX: idx_companies_website
CREATE INDEX idx_companies_website ON public.companies USING btree (website) WHERE (website IS NOT NULL);

-- INDEX: idx_companies_website_enrichment
CREATE INDEX idx_companies_website_enrichment ON public.companies USING btree (website, junk_website, industry_ai_category, ceo_name, email) WHERE (website IS NOT NULL);

-- INDEX: idx_contact_form_captcha
CREATE INDEX idx_contact_form_captcha ON public.companies USING btree (contact_form_has_captcha);

-- INDEX: idx_contact_form_found
CREATE INDEX idx_contact_form_found ON public.companies USING btree (contact_form_found);

-- INDEX: idx_contact_forms_sent_company
CREATE INDEX idx_contact_forms_sent_company ON public.contact_forms_sent USING btree (company_id);

-- INDEX: idx_dc_company
CREATE INDEX idx_dc_company ON public.discovery_candidates USING btree (company_id);

-- INDEX: idx_dc_run
CREATE INDEX idx_dc_run ON public.discovery_candidates USING btree (run_id);

-- INDEX: idx_dr_created
CREATE INDEX idx_dr_created ON public.discovery_runs USING btree (created_at);

-- INDEX: idx_dr_status
CREATE INDEX idx_dr_status ON public.discovery_runs USING btree (status);

-- INDEX: idx_emails_sent_company
CREATE INDEX idx_emails_sent_company ON public.emails_sent USING btree (company_id);

-- INDEX: idx_emails_sent_date
CREATE INDEX idx_emails_sent_date ON public.emails_sent USING btree (sent_at);

-- INDEX: idx_emails_sent_smtp_message_id
CREATE INDEX idx_emails_sent_smtp_message_id ON public.emails_sent USING btree (smtp_message_id);

-- INDEX: idx_emails_sent_status
CREATE INDEX idx_emails_sent_status ON public.emails_sent USING btree (status);

-- INDEX: idx_emails_sent_status_sent_at
CREATE INDEX idx_emails_sent_status_sent_at ON public.emails_sent USING btree (status, sent_at);

-- INDEX: idx_needs_verification
CREATE INDEX idx_needs_verification ON public.companies USING btree (needs_verification) WHERE (needs_verification = true);

-- INDEX: idx_sc_date
CREATE INDEX idx_sc_date ON public.scheduled_campaigns USING btree (scheduled_date);

-- INDEX: idx_sc_profile_id
CREATE INDEX idx_sc_profile_id ON public.scheduled_campaigns USING btree (profile_id);

-- INDEX: idx_sc_status
CREATE INDEX idx_sc_status ON public.scheduled_campaigns USING btree (status);

-- INDEX: idx_scc_campaign_id
CREATE INDEX idx_scc_campaign_id ON public.scheduled_campaign_companies USING btree (scheduled_campaign_id);

-- INDEX: idx_scc_company_id
CREATE INDEX idx_scc_company_id ON public.scheduled_campaign_companies USING btree (company_id);

-- INDEX: idx_scc_status
CREATE INDEX idx_scc_status ON public.scheduled_campaign_companies USING btree (status);

-- INDEX: idx_sent_log_company
CREATE INDEX idx_sent_log_company ON public.sent_log USING btree (company_id);

-- INDEX: idx_sent_log_profile
CREATE INDEX idx_sent_log_profile ON public.sent_log USING btree (profile_key, company_id);

-- INDEX: idx_sf_campaign_id
CREATE INDEX idx_sf_campaign_id ON public.scheduled_followups USING btree (campaign_id);

-- INDEX: idx_sf_date
CREATE INDEX idx_sf_date ON public.scheduled_followups USING btree (scheduled_date);

-- INDEX: idx_sf_status
CREATE INDEX idx_sf_status ON public.scheduled_followups USING btree (status);

-- INDEX: idx_site_crawl_fetched
CREATE INDEX idx_site_crawl_fetched ON public.site_crawl_cache USING btree (fetched_at);

-- INDEX: idx_site_crawl_status
CREATE INDEX idx_site_crawl_status ON public.site_crawl_cache USING btree (status);

-- INDEX: idx_validation_status
CREATE INDEX idx_validation_status ON public.companies USING btree (validation_status);

-- INDEX: idx_website_not_null
CREATE INDEX idx_website_not_null ON public.companies USING btree (website) WHERE (website IS NOT NULL);

-- INDEX: idx_wz_batch_jobs_run
CREATE INDEX idx_wz_batch_jobs_run ON public.wz_batch_jobs USING btree (run_id);

-- INDEX: idx_wz_batch_requests_key
CREATE INDEX idx_wz_batch_requests_key ON public.wz_batch_requests USING btree (job_id, request_key);

-- INDEX: idx_wz_batch_requests_open
CREATE INDEX idx_wz_batch_requests_open ON public.wz_batch_requests USING btree (website) WHERE (resolved_at IS NULL);

-- INDEX: idx_wz_codes_code
CREATE INDEX idx_wz_codes_code ON public.wz_site_codes USING btree (code);

-- INDEX: idx_wz_current_run
CREATE INDEX idx_wz_current_run ON public.wz_site_current USING btree (run_id);

-- INDEX: idx_wz_results_hash
CREATE INDEX idx_wz_results_hash ON public.wz_site_results USING btree (run_id, content_hash) WHERE (outcome <> 'error'::text);

-- INDEX: idx_wz_results_run
CREATE INDEX idx_wz_results_run ON public.wz_site_results USING btree (run_id);

-- TRIGGER: companies trg_companies_touch_updated_at
CREATE TRIGGER trg_companies_touch_updated_at BEFORE UPDATE ON public.companies FOR EACH ROW EXECUTE FUNCTION public.bafa_companies_touch_updated_at();

-- FK CONSTRAINT: contact_forms contact_forms_company_id_fkey
ALTER TABLE ONLY public.contact_forms
    ADD CONSTRAINT contact_forms_company_id_fkey FOREIGN KEY (company_id) REFERENCES public.companies(id) ON DELETE CASCADE;

-- FK CONSTRAINT: contact_forms_sent contact_forms_sent_company_id_fkey
ALTER TABLE ONLY public.contact_forms_sent
    ADD CONSTRAINT contact_forms_sent_company_id_fkey FOREIGN KEY (company_id) REFERENCES public.companies(id);

-- FK CONSTRAINT: discovery_candidates discovery_candidates_company_id_fkey
ALTER TABLE ONLY public.discovery_candidates
    ADD CONSTRAINT discovery_candidates_company_id_fkey FOREIGN KEY (company_id) REFERENCES public.companies(id) ON DELETE SET NULL;

-- FK CONSTRAINT: discovery_candidates discovery_candidates_run_id_fkey
ALTER TABLE ONLY public.discovery_candidates
    ADD CONSTRAINT discovery_candidates_run_id_fkey FOREIGN KEY (run_id) REFERENCES public.discovery_runs(id) ON DELETE CASCADE;

-- FK CONSTRAINT: scheduled_campaign_companies scheduled_campaign_companies_company_id_fkey
ALTER TABLE ONLY public.scheduled_campaign_companies
    ADD CONSTRAINT scheduled_campaign_companies_company_id_fkey FOREIGN KEY (company_id) REFERENCES public.companies(id);

-- FK CONSTRAINT: scheduled_campaign_companies scheduled_campaign_companies_scheduled_campaign_id_fkey
ALTER TABLE ONLY public.scheduled_campaign_companies
    ADD CONSTRAINT scheduled_campaign_companies_scheduled_campaign_id_fkey FOREIGN KEY (scheduled_campaign_id) REFERENCES public.scheduled_campaigns(id) ON DELETE CASCADE;

-- FK CONSTRAINT: scheduled_campaigns scheduled_campaigns_parent_id_fkey
ALTER TABLE ONLY public.scheduled_campaigns
    ADD CONSTRAINT scheduled_campaigns_parent_id_fkey FOREIGN KEY (parent_id) REFERENCES public.scheduled_campaigns(id);

-- FK CONSTRAINT: scheduled_followups scheduled_followups_campaign_id_fkey
ALTER TABLE ONLY public.scheduled_followups
    ADD CONSTRAINT scheduled_followups_campaign_id_fkey FOREIGN KEY (campaign_id) REFERENCES public.scheduled_campaigns(id) ON DELETE CASCADE;

-- FK CONSTRAINT: wz_batch_jobs wz_batch_jobs_run_id_fkey
ALTER TABLE ONLY public.wz_batch_jobs
    ADD CONSTRAINT wz_batch_jobs_run_id_fkey FOREIGN KEY (run_id) REFERENCES public.wz_runs(id) ON DELETE CASCADE;

-- FK CONSTRAINT: wz_batch_requests wz_batch_requests_job_id_fkey
ALTER TABLE ONLY public.wz_batch_requests
    ADD CONSTRAINT wz_batch_requests_job_id_fkey FOREIGN KEY (job_id) REFERENCES public.wz_batch_jobs(id) ON DELETE CASCADE;

-- FK CONSTRAINT: wz_site_codes wz_site_codes_website_run_id_fkey
ALTER TABLE ONLY public.wz_site_codes
    ADD CONSTRAINT wz_site_codes_website_run_id_fkey FOREIGN KEY (website, run_id) REFERENCES public.wz_site_results(website, run_id) ON DELETE CASCADE;

-- FK CONSTRAINT: wz_site_current wz_site_current_website_run_id_fkey
ALTER TABLE ONLY public.wz_site_current
    ADD CONSTRAINT wz_site_current_website_run_id_fkey FOREIGN KEY (website, run_id) REFERENCES public.wz_site_results(website, run_id) ON DELETE CASCADE;

-- FK CONSTRAINT: wz_site_results wz_site_results_run_id_fkey
ALTER TABLE ONLY public.wz_site_results
    ADD CONSTRAINT wz_site_results_run_id_fkey FOREIGN KEY (run_id) REFERENCES public.wz_runs(id) ON DELETE CASCADE;

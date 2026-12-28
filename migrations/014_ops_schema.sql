-- migrations/014_ops_schema.sql
-- Purpose: Day 1 of the job-application orchestration build
-- (Friday + Gemini + Antigravity, Jan-Mar 2027). Creates the private
-- `ops` schema in job_scout_db: the application state machine, intake
-- tables for formal job postings vs LinkedIn feed posts (kept separate),
-- resume artifacts, outreach/interview tracking, agent-run/token
-- accounting, quota windows, company policy memory, and the event
-- ledger. Design source: Gemini brief 2026-12-28 (Neon High), adapted
-- with the fixes noted below.
--
-- SECURITY RULES FOR THIS FILE
-- - This file contains NO passwords. Role passwords live ONLY in the
--   jobs VM's .env as OPS_APP_PASSWORD and OPS_DASHBOARD_PASSWORD
--   (gitignored) and are passed to psql as variables at apply time.
--   Never paste a password into this file, into git, or into chat.
-- - `ops` holds personal application data. The public dashboard role
--   (mcp_dashboard_reader, migrations/004) and dbt_runner get ZERO
--   access: explicit REVOKEs at the bottom, verified by the
--   has_schema_privilege checks in the verify block.
-- - Only two roles touch ops: ops_app_user (MCP ops tools + Friday,
--   read/write) and ops_dashboard_user (private ops dashboard,
--   read-only plus UPDATE on ops.applications for needs-human resolve).
-- - Antigravity never writes the DB directly; it calls batch MCP tools
--   that connect as ops_app_user.
--
-- FIXES vs the Gemini DDL this was adapted from
-- - resume_artifacts.page_count CHECK is 1..6, not 1..2 (Omkar's
--   tailored resumes are 4-page A4).
-- - REVOKEs from mcp_dashboard_reader / dbt_runner / PUBLIC are active
--   statements, not commented suggestions.
-- - ops_app_user / ops_dashboard_user roles added (004 pattern:
--   idempotent DO block + password from psql variable).
-- - Idempotent throughout (IF NOT EXISTS / CREATE OR REPLACE /
--   repeatable GRANTs) so re-running is the password-rotation path,
--   matching migrations/004.
--
-- HOW TO RUN (on the jobs VM, never from CI: CI deploy does not run
-- migrations):
--   cd /opt/projects/de-job-intelligence
--   # 1. Generate the passwords ONCE on the VM and append to .env:
--   #      echo "OPS_APP_PASSWORD=$(openssl rand -hex 32)" >> .env
--   #      echo "OPS_DASHBOARD_PASSWORD=$(openssl rand -hex 32)" >> .env
--   #    (hex output is shell-safe. Never print or share these values.)
--   # 2. Load .env, then apply:
--   #      set -a; source .env; set +a
--   #      docker compose exec -T postgres psql -U "$DB_USER" -d "$DB_NAME" \
--   #        -v ops_app_password="$OPS_APP_PASSWORD" \
--   #        -v ops_dashboard_password="$OPS_DASHBOARD_PASSWORD" \
--   #        < migrations/014_ops_schema.sql
--   #    Compose service is `postgres`; database is $DB_NAME
--   #    (default job_scout_db). This file MUST run through psql:
--   #    the :'variable' syntax is psql substitution, not plain SQL.
--   # 3. Verify (queries at the bottom of this file).
--
-- TRANSACTION NOTE: everything runs inside one BEGIN/COMMIT. Role
-- creation and psql variable substitution are both compatible with an
-- explicit transaction in PostgreSQL 16; CREATE INDEX here is the
-- regular (non-CONCURRENTLY) form, which is also transaction-safe.
-- If any statement fails, nothing is applied.

BEGIN;

CREATE EXTENSION IF NOT EXISTS pgcrypto;
CREATE SCHEMA IF NOT EXISTS ops;

-- ----------------------------------------------------------------------------
-- 1. Migration tracking & quota management
-- ----------------------------------------------------------------------------
CREATE TABLE IF NOT EXISTS ops.schema_migrations (
    version        TEXT PRIMARY KEY,
    applied_at     TIMESTAMPTZ NOT NULL DEFAULT now(),
    description    TEXT
);

CREATE TABLE IF NOT EXISTS ops.quota_windows (
    id                  UUID PRIMARY KEY DEFAULT gen_random_uuid(),
    pool                TEXT NOT NULL CHECK (pool IN ('gemini', 'antigravity')),
    window_type         TEXT NOT NULL CHECK (window_type IN ('five_hour', 'weekly')),
    window_start        TIMESTAMPTZ NOT NULL,
    window_end          TIMESTAMPTZ NOT NULL,
    status              TEXT NOT NULL DEFAULT 'active'
                        CHECK (status IN ('active', 'exhausted', 'resetting', 'closed')),
    tokens_used         BIGINT NOT NULL DEFAULT 0,
    token_budget_hint   BIGINT,
    weekly_burn_pct     NUMERIC(5,2),
    exhausted_at        TIMESTAMPTZ,
    expected_resume_at  TIMESTAMPTZ,
    auto_kickstarted_at TIMESTAMPTZ,
    notes               TEXT,
    extra               JSONB NOT NULL DEFAULT '{}'::jsonb
);
CREATE INDEX IF NOT EXISTS idx_quota_pool_window
    ON ops.quota_windows (pool, window_type, window_start DESC);

-- ----------------------------------------------------------------------------
-- 2. Company policy memory (cooldowns, sponsorship cache, C2C vs direct)
-- ----------------------------------------------------------------------------
CREATE TABLE IF NOT EXISTS ops.company_policies (
    company_normalized     TEXT PRIMARY KEY,
    display_name           TEXT NOT NULL,
    known_sponsorship      TEXT CHECK (known_sponsorship IN ('yes', 'no', 'unknown')),
    engagement_policy      TEXT NOT NULL DEFAULT 'unknown'
                           CHECK (engagement_policy IN ('c2c_ok', 'w2_only', 'direct_fulltime', 'unknown')),
    cooldown_days          INT NOT NULL DEFAULT 14,
    last_applied_at        TIMESTAMPTZ,
    max_applications_30d   INT NOT NULL DEFAULT 3,
    blocked_until          TIMESTAMPTZ,
    block_reason           TEXT,
    notes                  TEXT,
    updated_at             TIMESTAMPTZ NOT NULL DEFAULT now(),
    extra                  JSONB NOT NULL DEFAULT '{}'::jsonb
);

-- ----------------------------------------------------------------------------
-- 3. Intake layer A: formal job postings (LinkedIn Jobs, portals, career pages)
-- ----------------------------------------------------------------------------
CREATE TABLE IF NOT EXISTS ops.job_postings (
    id                      UUID PRIMARY KEY DEFAULT gen_random_uuid(),
    source                  TEXT NOT NULL
                            CHECK (source IN ('linkedin_job', 'career_page', 'ats_portal', 'ganesh_whatsapp', 'jobspy', 'manual')),
    source_job_id           TEXT,
    source_url              TEXT,
    apply_url               TEXT,
    ats_platform            TEXT CHECK (ats_platform IN ('linkedin_easy_apply', 'greenhouse', 'lever', 'ashby', 'workday', 'smartrecruiters', 'icims', 'taleo', 'custom', 'email_only')),
    title                   TEXT NOT NULL,
    company                 TEXT NOT NULL,
    company_normalized      TEXT NOT NULL,
    company_linkedin_url    TEXT,
    location_raw            TEXT,
    workplace_type          TEXT CHECK (workplace_type IN ('remote', 'hybrid', 'onsite')),
    employment_type         TEXT,
    seniority               TEXT,
    salary_min              NUMERIC(12,2),
    salary_max              NUMERIC(12,2),
    salary_currency         TEXT DEFAULT 'USD',
    salary_period           TEXT CHECK (salary_period IN ('hour', 'year')),
    description_raw         TEXT NOT NULL,
    description_clean       TEXT,
    required_skills         TEXT[] NOT NULL DEFAULT '{}',
    preferred_skills        TEXT[] NOT NULL DEFAULT '{}',
    years_experience_min    INT,
    applicant_count         INT,
    posted_at               TIMESTAMPTZ,
    reposted_at             TIMESTAMPTZ,
    effective_posted_at     TIMESTAMPTZ GENERATED ALWAYS AS (COALESCE(reposted_at, posted_at)) STORED,
    scraped_at              TIMESTAMPTZ NOT NULL DEFAULT now(),
    expires_at              TIMESTAMPTZ,
    recruiter_name          TEXT,
    recruiter_email         TEXT,
    dedupe_fingerprint      TEXT NOT NULL,
    content_hash            TEXT NOT NULL,
    raw_metadata            JSONB NOT NULL DEFAULT '{}'::jsonb,
    extra                   JSONB NOT NULL DEFAULT '{}'::jsonb,
    UNIQUE (source, source_job_id)
);
CREATE INDEX IF NOT EXISTS idx_job_postings_effective
    ON ops.job_postings (effective_posted_at DESC NULLS LAST);
CREATE INDEX IF NOT EXISTS idx_job_postings_dedupe
    ON ops.job_postings (dedupe_fingerprint);
CREATE INDEX IF NOT EXISTS idx_job_postings_company
    ON ops.job_postings (company_normalized, effective_posted_at DESC);

-- ----------------------------------------------------------------------------
-- 4. Intake layer B: LinkedIn feed posts (individuals announcing openings)
-- ----------------------------------------------------------------------------
CREATE TABLE IF NOT EXISTS ops.linkedin_feed_posts (
    id                      UUID PRIMARY KEY DEFAULT gen_random_uuid(),
    post_urn                TEXT UNIQUE,
    post_url                TEXT NOT NULL,
    author_name             TEXT NOT NULL,
    author_headline         TEXT,
    author_profile_url      TEXT,
    author_type             TEXT CHECK (author_type IN ('recruiter', 'hiring_manager', 'employee', 'staffing_agency')),
    post_text_raw           TEXT NOT NULL,
    extracted_title         TEXT,
    extracted_company       TEXT,
    company_normalized      TEXT,
    extracted_location      TEXT,
    contact_email           TEXT,
    has_email               BOOLEAN GENERATED ALWAYS AS (contact_email IS NOT NULL) STORED,
    external_apply_url      TEXT,
    engagement_likes        INT,
    engagement_comments     INT,
    posted_at               TIMESTAMPTZ,
    scraped_at              TIMESTAMPTZ NOT NULL DEFAULT now(),
    dedupe_fingerprint      TEXT NOT NULL,
    content_hash            TEXT NOT NULL,
    raw_metadata            JSONB NOT NULL DEFAULT '{}'::jsonb,
    extra                   JSONB NOT NULL DEFAULT '{}'::jsonb
);
CREATE INDEX IF NOT EXISTS idx_feed_posts_posted
    ON ops.linkedin_feed_posts (posted_at DESC NULLS LAST);
CREATE INDEX IF NOT EXISTS idx_feed_posts_has_email
    ON ops.linkedin_feed_posts (has_email, posted_at DESC);
CREATE INDEX IF NOT EXISTS idx_feed_posts_dedupe
    ON ops.linkedin_feed_posts (dedupe_fingerprint);

-- ----------------------------------------------------------------------------
-- 5. Core state machine: applications
--    scraped -> gated -> tailoring -> resume_ready -> submitting ->
--    submitted -> verified_landed -> replied -> interviewing, plus
--    gated_out / failed / needs_human / skipped / withdrawn branches.
--    Lease columns (claimed_by / lease_expires_at) prevent
--    double-submission when Antigravity stalls or restarts after a
--    quota reset.
-- ----------------------------------------------------------------------------
CREATE TABLE IF NOT EXISTS ops.applications (
    id                      UUID PRIMARY KEY DEFAULT gen_random_uuid(),
    job_posting_id          UUID REFERENCES ops.job_postings(id) ON DELETE SET NULL,
    feed_post_id            UUID REFERENCES ops.linkedin_feed_posts(id) ON DELETE SET NULL,
    CONSTRAINT chk_exactly_one_source CHECK (
        (job_posting_id IS NOT NULL AND feed_post_id IS NULL) OR
        (job_posting_id IS NULL AND feed_post_id IS NOT NULL)
    ),
    company_normalized      TEXT NOT NULL,
    title_snapshot          TEXT NOT NULL,
    source_snapshot         TEXT NOT NULL,
    status                  TEXT NOT NULL DEFAULT 'scraped'
                            CHECK (status IN ('scraped', 'gated_out', 'gated', 'tailoring',
                                              'resume_ready', 'submitting', 'submitted',
                                              'verified_landed', 'replied', 'interviewing',
                                              'failed', 'needs_human', 'skipped', 'withdrawn')),
    -- Gating
    gate_decision           TEXT CHECK (gate_decision IN ('pass', 'hard_bar', 'soft_reject')),
    gate_reasons            TEXT[] NOT NULL DEFAULT '{}',
    sponsorship_gate        TEXT CHECK (sponsorship_gate IN ('pass', 'fail', 'unknown')),
    citizenship_clearance_bar BOOLEAN NOT NULL DEFAULT FALSE,
    skill_match_score       NUMERIC(5,2),
    tfidf_score             NUMERIC(6,4),
    priority_score          NUMERIC(8,4),
    engagement_mode         TEXT CHECK (engagement_mode IN ('c2c_amarthy', 'w2_contract', 'direct_fulltime')),
    -- Tailoring & resume
    tailoring_points        JSONB,
    tailoring_model         TEXT,
    resume_artifact_id      UUID,
    -- Submission
    submission_channel      TEXT CHECK (submission_channel IN ('linkedin_easy_apply', 'external_ats', 'recruiter_email', 'hiring_manager_dm')),
    submit_url              TEXT,
    recipient_email         TEXT,
    form_answers_snapshot   JSONB,
    confirmation_ref        TEXT,
    confirmation_screenshot_url TEXT,
    submitted_at            TIMESTAMPTZ,
    verified_landed_at      TIMESTAMPTZ,
    -- Human escalation & retries
    needs_human_reason      TEXT CHECK (needs_human_reason IN (
                                'rtr_signature', 'unagreed_salary', 'personal_document_upload',
                                'citizen_gc_only', 'clearance_required', 'captcha_blocked',
                                'login_expired', 'custom_question', 'no_email_dm_required')),
    attempt_count           INT NOT NULL DEFAULT 0,
    max_attempts            INT NOT NULL DEFAULT 2,
    last_error_code         TEXT,
    last_error_message      TEXT,
    -- Lease locking (anti double-submit)
    claimed_by              TEXT,
    claimed_at              TIMESTAMPTZ,
    lease_expires_at        TIMESTAMPTZ,
    -- Timestamps & extensibility
    created_at              TIMESTAMPTZ NOT NULL DEFAULT now(),
    updated_at              TIMESTAMPTZ NOT NULL DEFAULT now(),
    extra                   JSONB NOT NULL DEFAULT '{}'::jsonb
);
CREATE INDEX IF NOT EXISTS idx_apps_status_priority
    ON ops.applications (status, priority_score DESC NULLS LAST, created_at DESC);
CREATE INDEX IF NOT EXISTS idx_apps_company
    ON ops.applications (company_normalized, created_at DESC);
CREATE INDEX IF NOT EXISTS idx_apps_lease
    ON ops.applications (lease_expires_at) WHERE claimed_by IS NOT NULL;
CREATE UNIQUE INDEX IF NOT EXISTS uq_apps_job_posting
    ON ops.applications (job_posting_id) WHERE job_posting_id IS NOT NULL;
CREATE UNIQUE INDEX IF NOT EXISTS uq_apps_feed_post
    ON ops.applications (feed_post_id) WHERE feed_post_id IS NOT NULL;

-- ----------------------------------------------------------------------------
-- 6. Resume artifacts (hash-verified PDFs)
--    page_count 1..6: tailored resumes are 4-page A4.
-- ----------------------------------------------------------------------------
CREATE TABLE IF NOT EXISTS ops.resume_artifacts (
    id                  UUID PRIMARY KEY DEFAULT gen_random_uuid(),
    application_id      UUID NOT NULL REFERENCES ops.applications(id) ON DELETE CASCADE,
    file_name           TEXT NOT NULL DEFAULT 'Sri Omkar - Data Engineer.pdf',
    storage_uri         TEXT NOT NULL,
    sha256              TEXT NOT NULL,
    file_size_bytes     BIGINT,
    page_count          INT CHECK (page_count BETWEEN 1 AND 6),
    template_version    TEXT NOT NULL,
    profile_brief_version TEXT NOT NULL,
    linter_passed       BOOLEAN NOT NULL DEFAULT FALSE,
    linter_violations   TEXT[] NOT NULL DEFAULT '{}',
    rendered_at         TIMESTAMPTZ NOT NULL DEFAULT now(),
    extra               JSONB NOT NULL DEFAULT '{}'::jsonb
);

-- FK from applications to its current resume artifact (guarded so
-- re-running this migration does not error).
DO $$
BEGIN
    IF NOT EXISTS (
        SELECT FROM pg_catalog.pg_constraint
        WHERE conname = 'fk_apps_resume_artifact'
          AND conrelid = 'ops.applications'::regclass
    ) THEN
        ALTER TABLE ops.applications
            ADD CONSTRAINT fk_apps_resume_artifact
            FOREIGN KEY (resume_artifact_id)
            REFERENCES ops.resume_artifacts(id) ON DELETE SET NULL;
    END IF;
END
$$;

-- ----------------------------------------------------------------------------
-- 7. Outreach, replies & interviews
-- ----------------------------------------------------------------------------
CREATE TABLE IF NOT EXISTS ops.outreach_messages (
    id                  UUID PRIMARY KEY DEFAULT gen_random_uuid(),
    application_id      UUID NOT NULL REFERENCES ops.applications(id) ON DELETE CASCADE,
    direction           TEXT NOT NULL CHECK (direction IN ('outbound', 'inbound')),
    channel             TEXT NOT NULL CHECK (channel IN ('gmail', 'linkedin_dm', 'whatsapp')),
    to_address          TEXT,
    cc_address          TEXT,
    subject             TEXT,
    body_preview        TEXT,
    gmail_message_id    TEXT,
    gmail_thread_id     TEXT,
    sent_at             TIMESTAMPTZ,
    delivery_verified_at TIMESTAMPTZ,
    reply_received_at   TIMESTAMPTZ,
    follow_up_due_at    TIMESTAMPTZ,
    follow_up_count     INT NOT NULL DEFAULT 0,
    extra               JSONB NOT NULL DEFAULT '{}'::jsonb
);
CREATE INDEX IF NOT EXISTS idx_outreach_thread
    ON ops.outreach_messages (gmail_thread_id);
CREATE INDEX IF NOT EXISTS idx_outreach_followup
    ON ops.outreach_messages (follow_up_due_at)
    WHERE direction = 'outbound' AND reply_received_at IS NULL;

CREATE TABLE IF NOT EXISTS ops.interviews (
    id                  UUID PRIMARY KEY DEFAULT gen_random_uuid(),
    application_id      UUID NOT NULL REFERENCES ops.applications(id) ON DELETE CASCADE,
    stage               TEXT NOT NULL CHECK (stage IN ('recruiter_screen', 'hiring_manager', 'technical', 'panel', 'final', 'offer')),
    scheduled_at        TIMESTAMPTZ,
    timezone            TEXT DEFAULT 'America/New_York',
    interviewer_name    TEXT,
    meeting_url         TEXT,
    outcome             TEXT CHECK (outcome IN ('pending', 'passed', 'rejected', 'no_show', 'withdrawn')),
    notes               TEXT,
    created_at          TIMESTAMPTZ NOT NULL DEFAULT now(),
    extra               JSONB NOT NULL DEFAULT '{}'::jsonb
);

-- ----------------------------------------------------------------------------
-- 8. Agent runs, token accounting & event ledger
-- ----------------------------------------------------------------------------
CREATE TABLE IF NOT EXISTS ops.agent_runs (
    id                  UUID PRIMARY KEY DEFAULT gen_random_uuid(),
    agent               TEXT NOT NULL CHECK (agent IN ('friday', 'gemini', 'antigravity', 'supervisor')),
    run_type            TEXT NOT NULL CHECK (run_type IN ('scrape', 'gate', 'tailor', 'submit', 'email', 'sync', 'watchdog')),
    model_name          TEXT,
    model_subtasks      JSONB NOT NULL DEFAULT '[]'::jsonb,
    status              TEXT NOT NULL DEFAULT 'running'
                        CHECK (status IN ('running', 'succeeded', 'partial', 'failed', 'quota_exhausted', 'killed_timeout')),
    started_at          TIMESTAMPTZ NOT NULL DEFAULT now(),
    finished_at         TIMESTAMPTZ,
    heartbeat_at        TIMESTAMPTZ NOT NULL DEFAULT now(),
    items_attempted     INT NOT NULL DEFAULT 0,
    items_succeeded     INT NOT NULL DEFAULT 0,
    items_failed        INT NOT NULL DEFAULT 0,
    items_needs_human   INT NOT NULL DEFAULT 0,
    input_tokens        BIGINT NOT NULL DEFAULT 0,
    output_tokens       BIGINT NOT NULL DEFAULT 0,
    cached_tokens       BIGINT NOT NULL DEFAULT 0,
    error_summary       TEXT,
    extra               JSONB NOT NULL DEFAULT '{}'::jsonb
);
CREATE INDEX IF NOT EXISTS idx_agent_runs_started
    ON ops.agent_runs (agent, started_at DESC);

CREATE TABLE IF NOT EXISTS ops.events (
    id                  BIGSERIAL PRIMARY KEY,
    application_id      UUID REFERENCES ops.applications(id) ON DELETE CASCADE,
    agent_run_id        UUID REFERENCES ops.agent_runs(id) ON DELETE SET NULL,
    event_type          TEXT NOT NULL,
    severity            TEXT NOT NULL DEFAULT 'info'
                        CHECK (severity IN ('debug', 'info', 'warn', 'error', 'critical')),
    actor               TEXT NOT NULL,
    message             TEXT,
    payload             JSONB NOT NULL DEFAULT '{}'::jsonb,
    created_at          TIMESTAMPTZ NOT NULL DEFAULT now()
);
CREATE INDEX IF NOT EXISTS idx_events_app_created
    ON ops.events (application_id, created_at DESC);
CREATE INDEX IF NOT EXISTS idx_events_severity_created
    ON ops.events (severity, created_at DESC);

-- ----------------------------------------------------------------------------
-- 9. Dashboard views (separate LinkedIn jobs vs feed posts, per Omkar)
-- ----------------------------------------------------------------------------
CREATE OR REPLACE VIEW ops.v_dashboard_linkedin_jobs AS
SELECT a.id AS application_id, a.status, a.priority_score, a.skill_match_score,
       j.title, j.company, j.location_raw, j.ats_platform, j.apply_url,
       j.effective_posted_at, j.applicant_count, a.submitted_at, a.needs_human_reason
FROM ops.applications a
JOIN ops.job_postings j ON j.id = a.job_posting_id;

CREATE OR REPLACE VIEW ops.v_dashboard_linkedin_feed AS
SELECT a.id AS application_id, a.status, a.priority_score, a.skill_match_score,
       f.extracted_title, f.extracted_company, f.author_name, f.author_headline,
       f.contact_email, f.has_email, f.post_url, f.posted_at,
       a.submitted_at, a.needs_human_reason
FROM ops.applications a
JOIN ops.linkedin_feed_posts f ON f.id = a.feed_post_id;

-- ----------------------------------------------------------------------------
-- 10. Roles (004 pattern: idempotent create, password from psql variable)
--     Requires: psql -v ops_app_password=... -v ops_dashboard_password=...
-- ----------------------------------------------------------------------------
DO $$
BEGIN
    IF NOT EXISTS (SELECT FROM pg_catalog.pg_roles WHERE rolname = 'ops_app_user') THEN
        CREATE ROLE ops_app_user WITH LOGIN;
    END IF;
    IF NOT EXISTS (SELECT FROM pg_catalog.pg_roles WHERE rolname = 'ops_dashboard_user') THEN
        CREATE ROLE ops_dashboard_user WITH LOGIN;
    END IF;
END
$$;

ALTER ROLE ops_app_user WITH PASSWORD :'ops_app_password';
ALTER ROLE ops_dashboard_user WITH PASSWORD :'ops_dashboard_password';

ALTER ROLE ops_app_user CONNECTION LIMIT 10;
ALTER ROLE ops_dashboard_user CONNECTION LIMIT 5;
ALTER ROLE ops_dashboard_user SET statement_timeout = '5000ms';

-- ops_app_user: read/write for MCP ops tools + Friday.
GRANT USAGE ON SCHEMA ops TO ops_app_user;
GRANT SELECT, INSERT, UPDATE, DELETE ON ALL TABLES IN SCHEMA ops TO ops_app_user;
GRANT USAGE, SELECT ON ALL SEQUENCES IN SCHEMA ops TO ops_app_user;

-- ops_dashboard_user: read-only, plus UPDATE on applications only
-- (needs-human resolve / re-queue from the private dashboard).
GRANT USAGE ON SCHEMA ops TO ops_dashboard_user;
GRANT SELECT ON ALL TABLES IN SCHEMA ops TO ops_dashboard_user;
GRANT UPDATE ON ops.applications TO ops_dashboard_user;

-- ----------------------------------------------------------------------------
-- 11. Hard security boundary: public/legacy roles get ZERO ops access.
-- ----------------------------------------------------------------------------
REVOKE ALL ON SCHEMA ops FROM PUBLIC;
REVOKE ALL ON ALL TABLES IN SCHEMA ops FROM PUBLIC;
REVOKE ALL ON ALL SEQUENCES IN SCHEMA ops FROM PUBLIC;
REVOKE ALL ON SCHEMA ops FROM mcp_dashboard_reader;
REVOKE ALL ON ALL TABLES IN SCHEMA ops FROM mcp_dashboard_reader;
REVOKE ALL ON ALL SEQUENCES IN SCHEMA ops FROM mcp_dashboard_reader;
REVOKE ALL ON SCHEMA ops FROM dbt_runner;
REVOKE ALL ON ALL TABLES IN SCHEMA ops FROM dbt_runner;
REVOKE ALL ON ALL SEQUENCES IN SCHEMA ops FROM dbt_runner;

-- Record this migration.
INSERT INTO ops.schema_migrations (version, description)
VALUES ('014', 'Private ops schema for job-application orchestration (Day 1)')
ON CONFLICT (version) DO NOTHING;

COMMIT;

-- ============================================================================
-- VERIFY (run after applying; all must match the expected values)
-- ============================================================================
-- 1. Isolation: both must return false.
--    SELECT has_schema_privilege('mcp_dashboard_reader', 'ops', 'USAGE');
--    SELECT has_schema_privilege('dbt_runner', 'ops', 'USAGE');
-- 2. Ops roles can use the schema: both must return true.
--    SELECT has_schema_privilege('ops_app_user', 'ops', 'USAGE');
--    SELECT has_schema_privilege('ops_dashboard_user', 'ops', 'USAGE');
-- 3. Table inventory (expect 11 tables + 2 views):
--    SELECT table_name, table_type FROM information_schema.tables
--    WHERE table_schema = 'ops' ORDER BY table_name;
-- 4. Dashboard role cannot write beyond applications (expect false/true):
--    SELECT has_table_privilege('ops_dashboard_user', 'ops.events', 'INSERT');
--    SELECT has_table_privilege('ops_dashboard_user', 'ops.applications', 'UPDATE');
-- 5. Migration recorded:
--    SELECT * FROM ops.schema_migrations WHERE version = '014';

-- Outreach follow-up DAG state (branch feat/outreach-followup-dag).
--
-- Owner design 2026-12-18: every recruiter email Omkar sends gets one
-- row here with the exact Gmail sent timestamp. A scheduler on
-- job-sscout scans for rows where sent_at + follow_up_after has passed
-- and state is still 'sent', checks the Gmail thread for a recruiter
-- reply (reply cancels the follow-up), drafts via Antigravity CLI
-- (gemini-4-hydrogen-low), and sends in the same thread. The dashboard
-- reads this table, so DAG state and dashboard never disagree.
--
-- State machine:
--   sent -> replied        (recruiter answered; follow-up cancelled)
--   sent -> followed_up    (follow-up sent; follow_up_sent_at set)
--   sent -> failed         (draft/send failed after retries; visible)
--   sent -> cancelled      (owner cancelled manually)
-- 'follow_up_due' is deliberately NOT stored: due-ness is derived from
-- sent_at + follow_up_after at scan time, so a stopped scheduler can
-- never leave rows stuck in a stale due state.
--
-- Idempotency: gmail_thread_id is UNIQUE — recording the same send
-- twice (Friday verify + manual entry) updates nothing. The scheduler
-- claims a row by transitioning state inside a transaction
-- (SELECT ... FOR UPDATE SKIP LOCKED), so overlapping scans can never
-- double-send.
--
-- Idempotent migration (IF NOT EXISTS). CI never applies migrations;
-- run manually on the VM BEFORE merging code that reads the table:
--   cd /opt/projects/de-job-intelligence
--   docker compose exec -T postgres psql -U "$DB_USER" -d "$DB_NAME" \
--       < migrations/013_outreach_followups.sql
-- (DB_USER/DB_NAME from .env; defaults: postgres / job_scout_db)

CREATE TABLE IF NOT EXISTS scout.outreach_followups (
    id BIGSERIAL PRIMARY KEY,
    -- Gmail identity of the original send (thread = follow-up target).
    gmail_thread_id TEXT NOT NULL UNIQUE,
    gmail_message_id TEXT,
    -- Who / what the outreach was about (dashboard display + draft ctx).
    recruiter_name TEXT,
    recruiter_email TEXT NOT NULL,
    company TEXT,
    role_title TEXT,
    job_id character varying(100)
        REFERENCES scout.saved_jobs(job_id) ON DELETE SET NULL,
    -- The timestamps the DAG calculates from (all UTC; display converts).
    sent_at TIMESTAMPTZ NOT NULL,
    follow_up_after INTERVAL NOT NULL DEFAULT INTERVAL '1 hour',
    replied_at TIMESTAMPTZ,
    follow_up_sent_at TIMESTAMPTZ,
    -- DAG state + audit.
    state TEXT NOT NULL DEFAULT 'sent' CHECK (state IN (
        'sent', 'replied', 'followed_up', 'failed', 'cancelled'
    )),
    follow_up_body TEXT,
    draft_model TEXT,
    attempts INTEGER NOT NULL DEFAULT 0,
    last_error TEXT,
    created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    updated_at TIMESTAMPTZ NOT NULL DEFAULT now()
);

-- Scheduler scan: only 'sent' rows can become due.
CREATE INDEX IF NOT EXISTS idx_outreach_followups_due
    ON scout.outreach_followups (sent_at)
    WHERE state = 'sent';

-- Dashboard list: newest outreach first.
CREATE INDEX IF NOT EXISTS idx_outreach_followups_created
    ON scout.outreach_followups (created_at DESC);

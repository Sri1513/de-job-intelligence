-- Follow-up DAG columns on the EXISTING outreach_tracking table
-- (branch feat/outreach-followup-dag).
--
-- Owner design 2026-12-18: WhatsApp-alert outreach already lives in
-- scout.outreach_tracking (outreach_id PK sequence, short_id domain
-- code like 'nity', SCD Type 2 versions, Drafted/Sent status). The
-- follow-up DAG extends that table instead of a parallel one:
-- a Gmail Sent scanner stamps sent_at (exact Gmail send time, NOT
-- draft/logged time) + gmail_thread_id on the current row; a scheduler
-- fires at sent_at + follow_up_after, checks the thread for a reply
-- (reply cancels), drafts via Antigravity CLI (gemini-4-hydrogen-low),
-- sends in the same thread, and stamps the outcome here. Dashboard
-- reads the same row, so DAG and dashboard never disagree.
--
-- Collision safety (owner requirement: never miss an email because an
-- ID matched): outreach_id is the unique PK anchor; short_id is a
-- display code only and repeats across versions/domains. The partial
-- unique index on gmail_thread_id guarantees one DAG row per Gmail
-- thread — a scanner re-run can never double-record, and two different
-- emails can never collapse into one row.
--
-- Due-ness is derived at scan time (sent_at + follow_up_after <= now
-- AND follow_up_state = 'waiting'), never stored.
--
-- Idempotent. CI never applies migrations; run manually on the VM
-- BEFORE merging code that reads these columns:
--   cd /opt/projects/de-job-intelligence
--   docker compose exec -T postgres psql -U "$DB_USER" -d "$DB_NAME" \
--       < migrations/013_outreach_followup_dag.sql

ALTER TABLE scout.outreach_tracking
    ADD COLUMN IF NOT EXISTS gmail_thread_id TEXT,
    ADD COLUMN IF NOT EXISTS gmail_message_id TEXT,
    ADD COLUMN IF NOT EXISTS sent_at TIMESTAMPTZ,
    ADD COLUMN IF NOT EXISTS follow_up_after INTERVAL NOT NULL
        DEFAULT INTERVAL '1 hour',
    ADD COLUMN IF NOT EXISTS replied_at TIMESTAMPTZ,
    ADD COLUMN IF NOT EXISTS follow_up_sent_at TIMESTAMPTZ,
    ADD COLUMN IF NOT EXISTS follow_up_state TEXT NOT NULL DEFAULT 'waiting'
        CHECK (follow_up_state IN (
            'waiting', 'replied', 'followed_up', 'failed', 'cancelled'
        )),
    ADD COLUMN IF NOT EXISTS follow_up_body TEXT,
    ADD COLUMN IF NOT EXISTS draft_model TEXT,
    ADD COLUMN IF NOT EXISTS follow_up_attempts INTEGER NOT NULL DEFAULT 0,
    ADD COLUMN IF NOT EXISTS follow_up_error TEXT;

-- One DAG row per Gmail thread (NULLs exempt: drafts not yet sent).
CREATE UNIQUE INDEX IF NOT EXISTS idx_outreach_tracking_gmail_thread
    ON scout.outreach_tracking (gmail_thread_id)
    WHERE gmail_thread_id IS NOT NULL;

-- Scheduler due-scan: current rows still waiting with a send stamp.
CREATE INDEX IF NOT EXISTS idx_outreach_tracking_followup_due
    ON scout.outreach_tracking (sent_at)
    WHERE follow_up_state = 'waiting' AND is_current = TRUE;

-- The parallel table from the first draft of this migration was
-- created empty on 2026-12-18 and superseded same day; drop it so
-- there is exactly one outreach source of truth.
DROP TABLE IF EXISTS scout.outreach_followups;

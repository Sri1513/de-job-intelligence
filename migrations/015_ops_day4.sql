-- Migration 015: Day 4 ops glue (artifact serving, Gmail sender,
-- reply watcher). Two small schema bends, no new tables:
--   1. needs_human_reason gains 'reply_needs_review' so the reply
--      watcher can flag a replied application for owner review
--      (status='replied' + reason set = review queue).
--   2. Idempotency backstop for the ops Gmail sender: at most one
--      outbound Gmail row per (application, extra.kind). The sender
--      claims by INSERT first; this index makes a double-send
--      impossible even under concurrent callers.
-- Idempotent. HOW TO RUN (VM): same psql pattern as 014, no vars.
BEGIN;

ALTER TABLE ops.applications
    DROP CONSTRAINT IF EXISTS applications_needs_human_reason_check;
ALTER TABLE ops.applications
    ADD CONSTRAINT applications_needs_human_reason_check
    CHECK (needs_human_reason IN (
        'rtr_signature', 'unagreed_salary', 'personal_document_upload',
        'citizen_gc_only', 'clearance_required', 'captcha_blocked',
        'login_expired', 'custom_question', 'no_email_dm_required',
        'reply_needs_review'));

CREATE UNIQUE INDEX IF NOT EXISTS uq_ops_outreach_app_kind
    ON ops.outreach_messages (application_id, (extra ->> 'kind'))
    WHERE direction = 'outbound' AND channel = 'gmail';

INSERT INTO ops.schema_migrations (version)
VALUES ('015') ON CONFLICT (version) DO NOTHING;

COMMIT;

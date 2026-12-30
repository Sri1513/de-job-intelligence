-- Migration 019: canonical answer bank (Omkar, Dec 30, 2026).
--
-- A new form question is asked ONCE. When Omkar approves an answer on
-- a custom_question needs_human row, the dashboard upserts it here
-- keyed by the normalized question; ops_get_config_version ships the
-- bank with the canonical profile sync, ops_claim_tasks carries the
-- per-application human_answer, and ops_complete_batch rejects a
-- repeat custom_question needs_human whose question is already
-- banked (use the banked answer, do not ask/wait again).
-- Per-role decisions (RTR/documents/citizen-only) are never banked
-- -- they stay per-application in extra.human_answer. Salary is
-- auto-decided (Omkar Dec 30, 2026): main goal is to submit;
-- flexible quoting from the private profile brief, and accepting a
-- posted salary even below canonical base never stops. The amount
-- is seeded
-- into ops.answer_bank privately on the VM (key 'canonical base
-- salary'), never written in this public migration.
-- Idempotent. HOW TO RUN (VM): same psql pattern as 014-018.
BEGIN;

CREATE TABLE IF NOT EXISTS ops.answer_bank (
    question_key          TEXT PRIMARY KEY,
    question_text         TEXT NOT NULL,
    answer                TEXT NOT NULL,
    source_application_id UUID REFERENCES ops.applications(id)
                              ON DELETE SET NULL,
    use_count             INT NOT NULL DEFAULT 0,
    created_at            TIMESTAMPTZ NOT NULL DEFAULT now(),
    updated_at            TIMESTAMPTZ NOT NULL DEFAULT now()
);

GRANT SELECT, INSERT, UPDATE, DELETE ON ops.answer_bank TO ops_app_user;
-- Dashboard Approve writes the bank; nothing else widens.
GRANT SELECT, INSERT, UPDATE ON ops.answer_bank TO ops_dashboard_user;

-- Backfill already-approved custom answers (normalized like
-- src/core/answer_bank.normalize_question). Reason was cleared on
-- approve, so gate on human_action='approve' + a stored question;
-- salary/RTR approvals carry their decision wording in the question
-- and are excluded by the keyword guard below as a safety net --
-- Friday reviews the banked rows after applying.
INSERT INTO ops.answer_bank
    (question_key, question_text, answer, source_application_id)
SELECT DISTINCT ON (key) key, question, answer, id
FROM (
    SELECT id,
           extra->'needs_human_detail'->>'question' AS question,
           extra->>'human_answer' AS answer,
           btrim(regexp_replace(
               lower(extra->'needs_human_detail'->>'question'),
               '[^a-z0-9]+', ' ', 'g')) AS key
    FROM ops.applications
    WHERE extra->>'human_action' = 'approve'
      AND COALESCE(extra->>'human_answer', '') <> ''
      AND COALESCE(extra->'needs_human_detail'->>'question', '') <> ''
) s
WHERE key <> ''
  AND question !~* '(salary|rate|compensation|rtr|right.to.represent|password|ssn|document|upload|citizen|clearance|captcha)'
ORDER BY key, id
ON CONFLICT (question_key) DO NOTHING;

INSERT INTO ops.schema_migrations (version)
VALUES ('019') ON CONFLICT (version) DO NOTHING;

COMMIT;

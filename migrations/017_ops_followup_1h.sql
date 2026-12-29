-- Migration 017: 1-hour follow-up for ops outreach (Omkar 2026-12-29).
-- No schema change: follow_up_due_at / follow_up_count already exist
-- (014). This one-shot backfills the due time on initial emails sent
-- before send_ops_outreach started stamping it at send time, so the
-- process_followups worker picks them up. Rows whose due time is
-- already past WILL fire on the first worker run inside the
-- 08:00-20:00 ET window, after a Gmail reply check on the thread.
-- 14-day bound matches the reply watcher: older sends never chased.
-- Idempotent. HOW TO RUN (VM): same psql pattern as 014/015, no vars.
BEGIN;

UPDATE ops.outreach_messages
SET follow_up_due_at = sent_at + interval '1 hour'
WHERE direction = 'outbound' AND channel = 'gmail'
  AND sent_at IS NOT NULL AND follow_up_due_at IS NULL
  AND reply_received_at IS NULL AND follow_up_count = 0
  AND COALESCE(extra ->> 'kind', 'initial') = 'initial'
  AND sent_at > now() - interval '14 days';

INSERT INTO ops.schema_migrations (version)
VALUES ('017') ON CONFLICT (version) DO NOTHING;

COMMIT;

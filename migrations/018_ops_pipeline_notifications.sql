-- Migration 018: pipeline handoff notifications (Omkar 2026-12-29).
-- Antigravity scrapes a batch (~20) -> Friday must be notified to gate
-- (fit score), tailor via Gemini, register resume_ready, then ping
-- Antigravity to apply. Before this, the handoff was invisible: rows
-- landed in ops.applications as 'scraped' and Friday only saw them
-- when she happened to check.
--
-- ops.pipeline_notifications is the durable, deduped queue between
-- the agents. One row per handoff item:
--   needs_gate   one per application still 'scraped'/ungated
--   batch_done   one per finished Antigravity scrape run
--   resume_ready one per application+artifact awaiting Antigravity ping
-- dedupe_key is UNIQUE, so the VM watcher cron (every 5 min) and the
-- ops_report_run hook can both fire safely -- second writer is a no-op.
-- Friday's scheduled check reads status='pending', does the work, and
-- acks; the watcher also auto-acks rows whose application has moved
-- past the state that created them (self-cleaning, no stale alerts).
-- Idempotent. HOW TO RUN (VM): same psql pattern as 014-017, no vars.
BEGIN;

CREATE TABLE IF NOT EXISTS ops.pipeline_notifications (
    id              UUID PRIMARY KEY DEFAULT gen_random_uuid(),
    kind            TEXT NOT NULL CHECK (kind IN
                        ('needs_gate', 'batch_done', 'resume_ready')),
    dedupe_key      TEXT NOT NULL UNIQUE,
    application_id  UUID REFERENCES ops.applications(id) ON DELETE CASCADE,
    agent_run_id    UUID REFERENCES ops.agent_runs(id) ON DELETE SET NULL,
    status          TEXT NOT NULL DEFAULT 'pending'
                    CHECK (status IN ('pending', 'acked')),
    payload         JSONB NOT NULL DEFAULT '{}'::jsonb,
    created_at      TIMESTAMPTZ NOT NULL DEFAULT now(),
    acked_at        TIMESTAMPTZ,
    acked_by        TEXT
);
CREATE INDEX IF NOT EXISTS idx_pipeline_notif_pending
    ON ops.pipeline_notifications (kind, created_at)
    WHERE status = 'pending';

-- Same role split as 014: app role full access, dashboard read-only.
GRANT SELECT, INSERT, UPDATE, DELETE
    ON ops.pipeline_notifications TO ops_app_user;
GRANT SELECT ON ops.pipeline_notifications TO ops_dashboard_user;

INSERT INTO ops.schema_migrations (version)
VALUES ('018') ON CONFLICT (version) DO NOTHING;

COMMIT;

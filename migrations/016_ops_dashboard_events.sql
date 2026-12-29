-- Migration 016: Day 5 private ops dashboard.
-- ops_dashboard_user (014) holds SELECT on all ops tables and
-- UPDATE on ops.applications only. The dashboard's Needs Human
-- actions must also leave an audit row in ops.events, so grant
-- INSERT on that one table plus its sequence. Nothing else
-- widens: no UPDATE/DELETE anywhere new, no scout access.
-- Idempotent. HOW TO RUN (VM): same psql pattern as 014/015.
BEGIN;

GRANT INSERT ON ops.events TO ops_dashboard_user;
GRANT USAGE, SELECT ON SEQUENCE ops.events_id_seq TO ops_dashboard_user;

INSERT INTO ops.schema_migrations (version)
VALUES ('016') ON CONFLICT (version) DO NOTHING;

COMMIT;

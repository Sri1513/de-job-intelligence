# Private ops dashboard (Day 5)

Owner-only view of the job-application orchestration: funnel,
interview yield per channel, split formal-job / feed-post queues,
Needs Human inbox, application detail, agent health.

## Shape

- Separate container `ops-dashboard` (`de-job-ops-dashboard`),
  `127.0.0.1:5002`, same image as the other services.
- DB access only as `ops_dashboard_user` (SELECT on `ops`,
  UPDATE `ops.applications`, INSERT `ops.events` via migration
  016). No scout access.
- Login wall on every route except `/login` and `/healthz`
  (no data). Login token = existing `ADMIN_API_TOKEN` owner
  pattern; `OPS_DASHBOARD_PASSWORD` is the DB role password
  only and is never typed into a browser. Either unset =
  fail-closed.

## Deploy (VM)

1. Apply `migrations/016_ops_dashboard_events.sql` (psql pattern
   from 014; no variables).
2. Confirm `.env` has `ADMIN_API_TOKEN` and
   `OPS_DASHBOARD_PASSWORD` (names only; values never in git).
3. `mkdir -p private/artifacts` (mode 700) if absent.
4. `docker compose up -d --build ops-dashboard`
5. Verify locally: `curl -s 127.0.0.1:5002/healthz` and an
   unauthenticated `curl -s -o /dev/null -w '%{http_code}'
   127.0.0.1:5002/` (expect 303 to /login).

## Public hookup (Omkar's step — DNS/Cloudflare)

Target: `ops.sriomkar.com`, never publicly readable.

1. Cloudflare Tunnel: add public hostname `ops.sriomkar.com`
   → `http://localhost:5002` on the existing tunnel (same
   pattern as jobs/mcp subdomains). Do not open a VM port.
2. Cloudflare Access: create an application for
   `ops.sriomkar.com` with a policy allowing only Omkar's
   email (one-time PIN or IdP). Access is the outer wall;
   the dashboard login is the inner wall. Both stay on.
3. Verify from outside: unauthenticated request hits the
   Access login, not the dashboard; after Access, the
   dashboard login still appears.

## Notes

- Resume download serves the exact artifact bytes after sha256
  verification (Day 4 code), from the read-only
  `private/artifacts` mount.
- Needs Human actions update `ops.applications` and append an
  `ops.events` audit row; pre-016 databases still record the
  decision (event insert is savepoint-guarded).

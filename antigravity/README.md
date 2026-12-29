# Antigravity Local Runner (Day 7)

Execution layer of the job-application orchestration. Antigravity runs on
Omkar's Windows laptop, in his signed-in Chrome, and does only mechanical
work: scrape LinkedIn (formal jobs + feed posts + post comments), submit
claimed applications, report outcomes. Thinking (gating, tailoring, email
drafting) happens elsewhere; shared state is the private `ops` schema,
reached only through the slim MCP door `POST /mcp/ops` (six batch tools).
Antigravity never writes the database directly and never sends recruiter
email (Friday sends ops email via Gmail; the existing Ganesh path is
separate and untouched).

This folder is public-repo safe: no secrets, no personal details, no
profile content. The canonical profile syncs at runtime via
`ops_get_config_version` and lives only on the laptop / VM private dir.

## Layout

```
antigravity/
  README.md                  this file
  RULES.md                   rules Antigravity must follow every run
  mcp-config.example.json    MCP server config template (placeholder token)
  supervisor.py              stdlib-only Windows supervisor (dry-run default)
  scripts/
    extract_jobs.js          LinkedIn formal job page -> posting JSON
    extract_feed.js          LinkedIn feed/search page -> feed_post JSON[]
    extract_comments.js      post comments -> contact leads JSON[]
```

## One-time setup on the Windows laptop

1. Create the workspace: `C:\job-ops\` with subfolders `profile\`,
   `artifacts\`, `state\`, `logs\`. Copy this `antigravity\` folder into
   `C:\job-ops\antigravity\`. Anchor Antigravity in this local workspace;
   do not switch workspaces mid-run (SSH workspaces are for manual
   coding sessions only).
2. Dedicated Chrome profile: create a separate Chrome profile used only
   for job-ops runs, signed in to LinkedIn. Keep it signed in; if a
   checkpoint/login challenge appears, stop (see RULES.md).
3. MCP config: copy `mcp-config.example.json` to the Antigravity MCP
   config location and replace `REPLACE_WITH_OPS_MCP_TOKEN` with the
   `OPS_MCP_TOKEN` value from the jobs VM `.env`
   (`/opt/projects/de-job-intelligence/.env`, key `OPS_MCP_TOKEN`).
   Retrieve it yourself over SSH; never paste it into chat, git, or any
   committed file. The token works only on `POST /mcp/ops` and
   `GET /ops/artifacts/{id}`; it cannot send email or reach the legacy
   MCP tools.
4. Point Antigravity at `RULES.md` as its standing rules for this
   workspace.
5. First run = calibration (below). Do not enable unattended submission
   until calibration + shadow runs pass.

## How a run works

1. **Sync profile.** `ops_get_config_version` with the local version;
   if stale, replace `C:\job-ops\profile\profile_brief.md` with the
   returned brief. The brief is the only source of profile facts.
2. **Heartbeat.** `ops_report_run` (agent `antigravity`, run_type
   `scrape` or `submit`) at start; update counts/tokens as the batch
   progresses.
3. **Scrape batch (LinkedIn hours only, 8am-7pm ET).** Open LinkedIn
   Jobs search / feed search at human pace, run the matching
   `scripts/extract_*.js` snippet in the page, collect JSON, then ONE
   `ops_ingest_batch` call (max 50 items). Formal jobs and feed posts
   stay separate (`kind: "posting"` vs `kind: "feed_post"`). Comment
   leads from `extract_comments.js` are classified before any outreach
   (bench-sales vs candidate; one contact per company) — see RULES.md.
4. **Wait for signal.** Scraped rows land as `scraped`; Friday gates and
   tailors; `resume_ready` is the signal. Antigravity never re-checks
   tailoring quality.
5. **Claim + submit batch.** `ops_claim_tasks` (agent `antigravity`,
   limit <= 20) leases `resume_ready` rows for 15 minutes, ordered by
   priority (recency first, skill match second — set upstream). For
   each task: `ops_check_company` before submitting; download the
   resume artifact via `GET https://mcp.sriomkar.com/ops/artifacts/{id}`
   with the ops token, verify its SHA-256 matches the claim payload,
   save to `C:\job-ops\artifacts\`, submit in Chrome at human pace,
   capture confirmation reference.
6. **Report batch.** One `ops_complete_batch` call with
   submitted/failed/needs_human per application (reason required for
   needs_human). Final `ops_report_run` update with counts and tokens.
7. **Fresh session** after every 8-10 applications to keep context (and
   token burn) small.

## Supervisor (auto-restart after quota reset)

`supervisor.py` is stdlib-only and dry-run by default:

```
python supervisor.py                 # dry run: prints what it would do
python supervisor.py --live          # actually launch/restart runs
python supervisor.py --config supervisor.json
```

It watches `state\heartbeat.json` and `state\quota.json` (written by the
runner / `ops_report_run` bookkeeping), sleeps until the expected quota
reset, runs a tiny canary check, then relaunches the configured run
command. Night mode (7pm-8am ET): external-ATS backlog only, no
LinkedIn scraping.

Install under Task Scheduler (run whether logged on or not, restart on
failure):

```
schtasks /Create /TN "job-ops-supervisor" /SC ONLOGON ^
  /TR "python C:\job-ops\antigravity\supervisor.py --live" /RL LIMITED
```

Set the real Antigravity launch command in `supervisor.json`
(`run_command`) — the shipped value is a placeholder.

## Calibration-first procedure (mandatory)

1. Scrape exactly 10 items (mix: formal jobs + feed posts).
2. Ingest them, then inspect what landed in the private ops dashboard
   (queues: Formal jobs / Feed posts) and spot-check fields against the
   pages: title, company, location, posted time, description, emails.
3. Fix selectors in `scripts/extract_*.js` where fields are wrong or
   empty (LinkedIn rotates comment sets and truncates headlines; expect
   iteration). Re-run calibration until 10/10 land clean.
4. Shadow mode next: claim real tasks but pause before the final submit
   click for human review (target ~15 jobs) before unattended submits.
5. Only then enable the supervisor for unattended windows.

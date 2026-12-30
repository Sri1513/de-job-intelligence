# Antigravity Rules — Job-Ops Runner

Standing rules for every run in `C:\job-ops`. If a rule here conflicts
with a task prompt, this file wins. If anything is ambiguous, stop and
report `needs_human` instead of guessing.

## Role: execution only

- You execute; you do not decide. Gating, tailoring, and email drafting
  are done upstream (Friday/Gemini). Your jobs: scrape, ingest, claim,
  submit, report.
- Never re-derive the profile. The synced canonical profile brief
  (`profile\profile_brief.md`, via `ops_get_config_version`) is the
  single source of truth for every fact and form answer. If the brief
  does not cover a question, that is a stop condition, not a guess.
- Never re-check tailoring quality. `resume_ready` status + artifact
  SHA-256 match is the signal; download the exact artifact, verify the
  hash, upload that file.
- Never send recruiter email. Email is sent by Friday via Gmail.
- Never write the database directly; only the six ops MCP tools.
- Confident, positive, human voice in any free-text field — and always
  honest. Confidence never means inventing experience, tools, or results
  beyond the profile brief.

## Token discipline

- Batch everything: one `ops_ingest_batch` per scrape batch (<= 50),
  one `ops_claim_tasks` per submit batch (<= 20), one
  `ops_complete_batch` per batch. No per-item tool calls.
- Compact replies: IDs and status codes only; never echo job
  descriptions or the profile brief back into context.
- Extraction is zero-LLM: run `scripts/extract_*.js` in the page and
  pass the JSON through. Do not read pages into context to transcribe.
- Fresh session every 8-10 applications.
- Report tokens honestly in `ops_report_run` (input/output/cached).

## Form-answer contract (summary; profile brief is authoritative)

- Work authorization outward phrasing, exactly: "on OPT and H-1B
  petition filed". Sponsorship required in future employment: **Yes**.
- Engagement: C2C first, W2 contract second, direct full-time as gated
  upstream. Never name the C2C employer of record on a direct
  full-time application; engagement mode comes from the claimed task /
  company check, not from improvisation.
- Availability, links, education, certifications, demographics, skill
  years, salary rules: from the profile brief only. Salary free text
  and numeric rules are in the brief; an unagreed salary commitment is
  a stop condition.
- Answer every question truthfully per the brief, including
  double-negative authorization questions — read them twice.

## Stop conditions -> needs_human (never push through)

Report `outcome: "needs_human"` with the matching reason and move on.
A bare reason code is NOT enough — Omkar must see exact why/what.
Every needs_human item MUST include all of:
- `error_message`: exact blocker verbatim (site, step, field/question
  text as shown, >=20 chars).
- `human_question`: the exact question Omkar must answer/approve.
- `human_options`: list of choices he can pick, e.g.
  ["Approve: use X", "Approve: use Y", "Reject this role"].
Server rejects needs_human missing any of these. Approve in the
dashboard saves his answer (`extra.human_answer`) and re-queues the
application at `gated` — on resume, read that answer first.

- `rtr_signature` — asked to sign an RTR / right-to-represent.
- `unagreed_salary` — must commit to a salary/rate number not agreed
  in the brief or task.
- `personal_document_upload` — asked to upload ID / work-authorization
  or other personal documents.
- `citizen_gc_only` — role requires citizen / green-card only.
- `clearance_required` — security clearance required.
- `captcha_blocked` — CAPTCHA, LinkedIn checkpoint, or bot challenge.
  Stop the whole LinkedIn session, not just the item.
- `login_expired` — signed out of LinkedIn or the ATS.
- `custom_question` — a form question the brief does not answer.
- `no_email_dm_required` — feed post with no email where outreach would
  need a DM. Never auto-comment "Interested!" on such posts.

## Submission hygiene

- Before submitting: `ops_check_company` for the company. Respect
  verdicts: `cooldown` / `blocked` / `hard_bar` = do not submit;
  report and move on. This is also the duplicate-submission guard.
- Lease respect: only work tasks you claimed; finish or report within
  the 15-minute lease. Never submit a task another agent claimed.
- Retry cap: maximum 2 attempts per application / per form element.
  After 2 failures, report `failed` with the error code. No retry
  thrashing — it burns the quota window.
- Human pace: randomized delays between actions (seconds, not
  milliseconds), one tab's work at a time, no parallel form filling.
- Capture proof: confirmation reference / confirmation text for every
  `submitted` report. No confirmation = not submitted; report honestly.
- Priority order is set upstream (recency first, skill match second);
  work claimed tasks in the order returned.

## LinkedIn limits

- LinkedIn activity only 8am-7pm ET. Night shift (7pm-8am ET) is
  external-ATS backlog only; no LinkedIn scraping at night.
- Formal jobs and feed posts are separate sources; ingest with the
  correct `kind` and never merge them.
- Comment leads: classify before outreach — bench-sales recruiters
  marketing their own consultants are not hiring recruiters, and
  candidates are skipped. One contact per company, ever, to avoid
  duplicate submissions. Outreach itself is Friday's email path.
- Read-only while scraping: no likes, comments, connects, or DMs.
- Any checkpoint/challenge: stop LinkedIn work immediately, report
  `captcha_blocked`, end the session. Account safety beats volume.
- Target sharp volume (roughly 25-45 quality applications/day across
  channels), not spray-and-pray. Interview yield per channel is the
  metric; easy-but-low-yield channels get dropped upstream.

## Quota behavior

- On quota exhaustion mid-batch: report what is done via
  `ops_complete_batch` + `ops_report_run` (status `quota_exhausted`,
  quota window with expected reset) before stopping, so leases clear
  and nothing double-submits after restart.
- The supervisor restarts runs after reset; on restart, re-sync the
  profile version and claim fresh tasks — never resume a half-filled
  form from memory.

## Column completeness (Omkar, Dec 28, 2026)

- Every column/field requested in the ingest schema MUST land populated
  for every item, or the item is reported as an explicit extraction
  failure with the missing fields named — never silently ingested with
  nulls, never dropped without a report.
- Before `ops_ingest_batch`, audit the extracted batch field-by-field:
  count nulls per column. If a required column (e.g. title, company)
  is null across the batch, that is a selector/script bug: fix the
  extraction script (e.g. LinkedIn SDUI DOM selectors), re-extract,
  and only then ingest. Do not ingest a batch you know will fail
  validation.
- Script changes are allowed and expected to achieve this; report
  what changed in the run report so Friday can review and land it
  upstream.

## Pipeline handoff notification (Omkar, Dec 29, 2026)

- Scrape in batches (~20). When a scrape batch is ingested, ALWAYS
  finish with `ops_report_run` (agent `antigravity`, run_type
  `scrape`, status `succeeded`/`partial`, honest item counts). That
  call is the notification to Friday: it writes a deduped
  `batch_done` row in `ops.pipeline_notifications`, and Friday's
  scheduled check then gates (fit score), tailors resumes via
  Gemini, registers `resume_ready`, and pings you to claim/apply.
- Ingesting without reporting the run delays the handoff to the
  5-minute watcher fallback. Never end a scrape batch silently.
- After Friday's ping, claim only `resume_ready` tasks, apply, and
  report outcomes + confirmation refs as usual.

## Sponsorship flagging: per-role by default (Omkar, Dec 29, 2026)

- A no-sponsorship line in ONE job description gates out THAT ROLE
  only. Do NOT flag the whole company from a single posting —
  Deloitte-type employers sponsor some roles/contracts and not
  others; a company flag loses real opportunities.
- Company-wide flag (`known_sponsorship=no`, skip before JD) ONLY
  on a blanket company-voice quote with no per-position qualifier,
  e.g. "Mindex is unable to sponsor employment visas at this time",
  "We do not sponsor H1B visas". Report the exact quote to Friday;
  Friday sets the flag.
- Per-role wording ("for this position", "must be authorized
  without sponsorship" as a role requirement, a staffing firm's
  client bar, exceptions for some candidates) = gate that posting
  out with the quote as reason, company stays `unknown`, future
  postings from that company are opened and judged on their own JD.
- `ops_check_company` hard_bar therefore means blanket-flagged
  only; `unknown` companies always get their JD read.

# Career-site scraper

Pulls Data Engineer / data roles **directly from watch-list companies'
public career sites** (no login, no browser, no tokens) and stages them
into `saved_jobs`, so the daily company watch reads the DB instead of
burning tokens on browser checks.

## Status (2026-12-02)

| Company | ATS | Status |
|---|---|---|
| Capital One | Workday (`capitalone`, `wd12`, `Capital_One`) | **LIVE** — verified, no auth; descriptions + `jd_skill_ids` fetched per data-role job |
| Intel | Workday (`intel`, `wd1`, `External`) | **LIVE** — verified, no auth; descriptions + `jd_skill_ids` fetched per data-role job |
| Starbucks | Eightfold AI (`starbucks`, `starbucks.com`) | **LIVE** — verified 2026-12-02, no auth; PCSX search + position_details, descriptions + `jd_skill_ids` fetched per data-role job |
| Herc Rentals | unknown | PENDING — `careers.hercrentals.com` is behind Cloudflare bot protection; ATS not identifiable from the blocked page |

## How it works

```
config/career_sites.yaml          <- add a company here (one entry)
        |
scripts/run_career_site_scrape.py --live
        |
src/ingestion/career_sites/       <- one adapter per ATS
  base.py, config.py, workday.py, eightfold.py
        |
  per data-role job: fetch full description + extract jd_skill_ids
        |
stage_raw_jobs(allow_provided_job_id=True)   <- same write path as JobSpy
        |
saved_jobs  ->  daily company watch reads the DB
```

- **Job IDs are req-ID-based** (`career-<slug>-<req-id>`, e.g.
  `career-intel-JR0283881`), NOT `generate_job_id` (which hashes
  company:title only — two Capital One Data Engineer 5 roles would
  collide into one row). `stage_raw_jobs` accepts a caller-provided
  `job_id` only when `allow_provided_job_id=True`; every existing caller
  is unaffected (default `False`).
- **Descriptions + skills are fetched per data-role job.** Search results
  carry no description, so after the listing fetch the runner fetches
  each data-role job's full description from the ATS job-details
  endpoint and extracts its canonical skill IDs with the platform's
  existing deterministic extractor (`src/engine/jd_skill_extractor.py`,
  taxonomy in `config/skills_taxonomy.json`). Each staged row carries:
  - `description` — the real JD text (so the fit scorer computes
    matched/missing skills at stage time, as for JobSpy rows), and
  - `metadata["jd_skill_ids"]` — the FULL canonical skill-ID list from
    the JD (not just matched/missing vs. his resume). That full list is
    what the Trends pipeline reads. Rows whose description fetch fails
    stage with the pipeline placeholder and `jd_skill_ids: []` — the job
    is never dropped.
- **Job-details endpoint (Workday, verified live 2026-12-02, no auth):**
  `GET https://{tenant}.{host}.myworkdayjobs.com/wday/cxs/{tenant}/{site}`
  + the listing's `externalPath` (e.g. `/job/.../Data-Scientist-Statistician_JR0283881`).
  Returns `{"jobPostingInfo": {"jobDescription": "<html>..."}}`. Verified
  for Intel (JR0283881, 5,954 chars, 12 skills) and Capital One
  (R1004392, 6,861 chars, 6 skills). A bare req ID does NOT work
  (`/job/JR0283881` 404s) — the full externalPath is required.
- **Eightfold endpoints (verified live 2026-12-02, no auth):**
  `GET https://{tenant}.eightfold.ai/api/pcsx/search?domain={domain}&query={search_text}&start={offset}`
  returns `{"data": {"count": N, "positions": [...]}}` — the same JSON
  the site's own frontend calls. **Page size is a hard 10** (asking for
  more still returns 10), so `start` advances by 10 until `count` is
  covered or the runner's `--limit` is reached. `query` is applied
  server-side. Position fields: `id` (the req ID), `name` (title, often
  lowercase and location-suffixed, e.g. "data engineer sr- ST; Seattle,
  WA"), `locations` (array of strings), `standardizedLocations`,
  `postedTs` (Unix seconds, UTC), `positionUrl`
  (`/careers/job/<id>`), `displayJobId`, `atsJobId`, `department`,
  `workLocationOption`. Details:
  `GET https://{tenant}.eightfold.ai/api/pcsx/position_details?domain={domain}&position_id={id}`
  returns `{"data": {"jobDescription": "<html>...", "publicUrl":
  "https://apply.starbucks.com/careers/job/<id>", ...}}` — the full JD
  (48,285 chars HTML for the Seattle Sr DE) plus the employer's apply
  link. Verified for Starbucks (28 hits for "Data Engineer"). The OLD
  endpoint `/api/apply/v2/jobs` answers 403 on some tenants now and is
  NOT used; if `/api/pcsx/search` ever 403s for a tenant, the v2
  endpoint (same envelope shape, snake_case fields) is the candidate
  fallback. Eightfold 429s on bursts (seen live on other tenants), so
  keep `rate_limit_seconds >= 5` and rely on the base 429 backoff.
- **Polite by design:** a clear identifying User-Agent, a configurable
  sleep between requests (default 5s), exponential backoff on HTTP 429
  (Workday 429s on rapid repeats — verified), and retry on transient
  network errors (connection reset / timeout / truncated chunked body —
  the egress proxy truncates large responses; seen live as
  IncompleteRead on both the listing and details endpoints). No
  concurrent hammering. One company failing never aborts the run; one
  job's description failing never drops the job. Observed live
  2026-12-02: Intel 429'd four times in a row before succeeding via
  backoff, and a Capital One dry-run needed two transient retries on
  the listing call alone — a daily run takes a few minutes, which is
  expected, not a failure. Cost: one extra request per data-role job
  (the description fetch), on top of one request per 20-listing page.

## Adding a company (no code)

Add one entry to `config/career_sites.yaml`:

```yaml
  - name: "Acme Corp"
    slug: "acme-corp"
    ats: "workday"          # must match a registered adapter
    enabled: true
    search_text: "Data Engineer"
    rate_limit_seconds: 5
    params:
      tenant: "acme"
      host: "wd1"            # Workday instance; find it in any apply link
      site: "External"       # career-site slug; also in the apply link
```

Then dry-run it: `python scripts/run_career_site_scrape.py --dry-run --company "Acme Corp"`.

## Adding a new ATS (one adapter + one line)

1. Create `src/ingestion/career_sites/<ats>.py` subclassing
   `CareerSiteAdapter` (`fetch` + `normalize`; see `workday.py`).
2. Register it in `ADAPTERS` in `src/ingestion/career_sites/__init__.py`.
3. Add the company to the config with `ats: "<ats>"`.

## Running it

```bash
# From the repo root, on the job-sscout VM (where the DB lives):
python scripts/run_career_site_scrape.py --dry-run   # fetch + print, no writes
python scripts/run_career_site_scrape.py --live      # fetch + stage new rows
python scripts/run_career_site_scrape.py --live --company Intel
python scripts/run_career_site_scrape.py --live --limit 50
# Listing-only (fast, no per-job description fetches; rows stage with
# the placeholder description and jd_skill_ids: []):
python scripts/run_career_site_scrape.py --dry-run --no-descriptions
```

`--with-descriptions` is the default (descriptions + `jd_skill_ids` are
the point — the Trends pipeline reads them). `--no-descriptions` skips
the per-job fetches entirely and behaves exactly like the original
listing-only scraper.

## VM cron (daily)

The MCP server never self-triggers, so this runs as a plain cron on the
job-sscout VM, where the repo + DB live. Add with `crontab -e` on the VM
(as the user that owns the repo checkout):

```cron
# Career-site scraper: direct-from-ATS Data Engineer roles -> saved_jobs.
# Runs after the nightly batch ingestion window; logs to the repo logs dir.
# The platform runs in Docker, so the script runs inside the mcp-server
# container (the host Python has no DB driver); the repo lives at
# /opt/projects/de-job-intelligence on the VM (verified 2026-12-02).
30 8 * * * cd /opt/projects/de-job-intelligence && docker compose exec -T mcp-server python scripts/run_career_site_scrape.py --live --limit 20 >> logs/career_site_scrape.log 2>&1
```

(08:30 UTC = 03:30 EST / 04:30 EDT. Adjust the checkout path and python
path to match the VM. The script defaults to dry-run, so a bare invocation
never writes. Descriptions are fetched by default — the cron line needs
no extra flag; add `--no-descriptions` only if the run ever gets too
slow and you want listing-only mode.)

## Legality note

All endpoints used are public career-site search APIs — the same JSON the
site's own frontend calls to render listings, with no login and no key.
Personal, non-commercial use; nothing is resold or republished. Most
career sites' Terms of Service still prohibit automated access, so the
practical risk is being rate-limited or blocked (hence the polite rate
limits + backoff), not anything else. If a site starts requiring auth,
its adapter must be removed, not worked around.

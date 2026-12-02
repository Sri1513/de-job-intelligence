#!/usr/bin/env python3
"""Run the config-driven career-site scraper.

Pulls Data Engineer / data roles directly from watch-list companies'
PUBLIC career sites (no login, no browser, no tokens) and stages new ones
into saved_jobs via the same stage_raw_jobs path JobSpy ingestion uses.

Usage (from the repo root):
    python scripts/run_career_site_scrape.py --dry-run            # fetch + print, no DB write (default)
    python scripts/run_career_site_scrape.py --live               # fetch + write new rows
    python scripts/run_career_site_scrape.py --live --company "Intel"
    python scripts/run_career_site_scrape.py --live --limit 50
    python scripts/run_career_site_scrape.py --live --config config/career_sites.yaml

Runs on the job-sscout VM via cron (see docs/career-site-scraper.md).
The MCP server never self-triggers, so this script + cron is the schedule.
"""
import argparse
import logging
import sys
from pathlib import Path

# Allow running from the repo root without an installed package.
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from src.core.database import get_db_connection  # noqa: E402
from src.engine.pipeline_utils import stage_raw_jobs  # noqa: E402
from src.ingestion.career_sites import (  # noqa: E402
    CompanyConfig,
    get_adapter,
    load_career_sites_config,
)

logger = logging.getLogger("de-job-intelligence.career_site_scrape")


def is_data_role_title(title: str, title_match: tuple[str, ...]) -> bool:
    """True when the title contains a data-role phrase (case-insensitive).

    ATS searches are broad keyword matches, so this filter is what keeps
    unrelated engineering roles (Intel: ~800 hits for "Data Engineer")
    out of saved_jobs. Mirrors the company watch's title_match list.
    """
    lowered = (title or "").lower()
    return any(phrase in lowered for phrase in title_match)


def existing_job_ids(conn, job_ids: list[str]) -> set[str]:
    """Job IDs already in saved_jobs (one query, not one per job)."""
    if not job_ids:
        return set()
    with conn.cursor() as cur:
        cur.execute(
            "SELECT job_id FROM saved_jobs WHERE job_id = ANY(%s);",
            (job_ids,),
        )
        return {row["job_id"] for row in cur.fetchall()}


def scrape_company(
    company: CompanyConfig,
    title_match: tuple[str, ...],
    limit: int,
    live: bool,
) -> dict:
    """Scrape one company. Returns a per-company summary dict.

    Never raises: any failure is captured in the summary and the caller
    moves on to the next company.
    """
    summary = {
        "company": company.name,
        "fetched": 0,
        "data_role": 0,
        "new": 0,
        "skipped": 0,
        "error": None,
    }
    try:
        adapter = get_adapter(company)
        jobs = adapter.scrape(company.search_text, limit)
        summary["fetched"] = len(jobs)
        data_jobs = [j for j in jobs if is_data_role_title(j.get("title", ""), title_match)]
        summary["data_role"] = len(data_jobs)
        if not data_jobs:
            logger.info("%s: no data-role titles in %d fetched postings.", company.name, len(jobs))
            return summary
        if not live:
            for job in data_jobs:
                print(f"  [dry-run] {job['job_id']} | {job['title']} | {job['location']} | {job['job_url']}")
            summary["new"] = len(data_jobs)
            return summary
        with get_db_connection() as conn:
            already = existing_job_ids(conn, [j["job_id"] for j in data_jobs])
            new_jobs = [j for j in data_jobs if j["job_id"] not in already]
            summary["skipped"] = len(data_jobs) - len(new_jobs)
            if not new_jobs:
                logger.info("%s: %d data-role postings, all already stored.", company.name, len(data_jobs))
                return summary
            stats = stage_raw_jobs(
                conn,
                new_jobs,
                job_category="data_engineering",
                default_source="Career Site",
                allow_provided_job_id=True,
            )
            summary["new"] = stats.get("saved", 0)
            # stage_raw_jobs skips (rather than counts) anything it finds
            # already stored; our pre-check already removed those, so any
            # shortfall here is a staging skip worth knowing about.
            if stats.get("skipped", 0):
                logger.warning(
                    "%s: stage_raw_jobs skipped %d of %d new jobs.",
                    company.name,
                    stats.get("skipped", 0),
                    len(new_jobs),
                )
    except Exception as exc:  # noqa: BLE001 - per-company fail-open by design
        summary["error"] = str(exc)
        logger.error("%s: scrape failed: %s", company.name, exc, exc_info=True)
    return summary


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--config",
        default=None,
        help="Path to career_sites.yaml (default: config/career_sites.yaml)",
    )
    parser.add_argument(
        "--company",
        default=None,
        help="Scrape only this company (match by name or slug, case-insensitive)",
    )
    parser.add_argument(
        "--limit",
        type=int,
        default=20,
        help="Max postings per company (default 20)",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Fetch + print, do NOT write to the DB (default when --live is absent)",
    )
    parser.add_argument(
        "--live",
        action="store_true",
        help="Fetch + write new rows to saved_jobs",
    )
    args = parser.parse_args(argv)

    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    live = bool(args.live)
    if not live:
        print("Dry-run mode: no DB writes (pass --live to stage new rows).")

    try:
        config = load_career_sites_config(args.config)
    except (FileNotFoundError, ValueError) as exc:
        print(f"Config error: {exc}", file=sys.stderr)
        return 2

    companies = config.companies
    if args.company:
        wanted = args.company.strip().lower()
        companies = [c for c in companies if c.name.lower() == wanted or c.slug.lower() == wanted]
        if not companies:
            print(f"No company named '{args.company}' in the config.", file=sys.stderr)
            return 2
        if not companies[0].enabled:
            print(
                f"Company '{companies[0].name}' is disabled in the config "
                f"(enabled: false). {companies[0].comment}",
                file=sys.stderr,
            )
            return 2

    enabled = [c for c in companies if c.enabled]
    disabled = [c for c in companies if not c.enabled]
    for company in disabled:
        print(f"Skipping disabled company: {company.name} ({company.ats})")
    if not enabled:
        print("No enabled companies to scrape.")
        return 0

    any_error = False
    total_new = 0
    for company in enabled:
        print(f"Scraping {company.name} ({company.ats})...")
        summary = scrape_company(company, config.title_match, args.limit, live)
        total_new += summary["new"]
        if summary["error"]:
            any_error = True
            print(
                f"  ERROR {company.name}: {summary['error']} "
                f"(fetched {summary['fetched']}, staged {summary['new']})"
            )
        else:
            print(
                f"  {company.name}: fetched {summary['fetched']}, "
                f"data-role {summary['data_role']}, new {summary['new']}, "
                f"already-stored {summary['skipped']}"
            )
    print(f"Done. New rows staged: {total_new} (live={live}).")
    return 1 if any_error else 0


if __name__ == "__main__":
    raise SystemExit(main())

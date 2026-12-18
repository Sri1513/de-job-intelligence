"""Glassdoor email-alert parsing (both live formats, verified 2026-12-18)."""
from datetime import date

from src.ingestion.email_scraper import parse_glassdoor_html_email

NOREPLY_HTML = """
<html><body>
<a href="https://www.glassdoor.com/partner/jobListing.htm?pos=101&jobListingId=1010329661853&utm_content=jobsForYou-jobpos1-age29d-1010329661853">
  <span>OD Talent Partners</span><span>Data Engineer</span>
  <span>Dallas, NC</span><span>$100K - $130K (Employer est.)</span>
  <span>Easy Apply</span></a>
<a href="https://www.glassdoor.com/partner/jobListing.htm?pos=102&jobListingId=1010353974631">
  <span>Plumbing Trade Supplies</span><span>3.1 ★</span>
  <span>ETL Developer</span><span>Atlanta, GA</span>
  <span>$80 - $95 (Employer est.)</span><span>Easy Apply</span><span>3d</span></a>
<a href="https://www.glassdoor.com/about/privacy.htm">Privacy</a>
</body></html>
"""

RECRUITER_HTML = """
<html><body>
<a href="https://mailesp.glassdoor.com/a/click?_t=abc&_e=xyz">
  <span>Senior Data Engineer</span><span>Oddball</span><span>4.5★</span>
  <span>Remote</span><span>·</span>
  <span>$130K – $160K/yr (Employer est.)</span><span>85% match</span></a>
<a href="https://mailesp.glassdoor.com/u/click?_t=abc">Unsubscribe</a>
</body></html>
"""


def test_noreply_digest_cards():
    jobs = parse_glassdoor_html_email(NOREPLY_HTML, date(2026, 12, 18))
    assert len(jobs) == 2
    first, second = jobs
    assert first["title"] == "Data Engineer"
    assert first["company"] == "OD Talent Partners"
    assert first["location"] == "Dallas, NC"
    assert first["glassdoor_job_id"] == "1010329661853"
    assert first["job_url"].endswith("jobListingId=1010329661853")
    # age29d in utm_content resolves against the email date
    assert first["date_posted"] == "2026-11-19"
    assert second["title"] == "ETL Developer"
    assert second["date_posted"] == "2026-12-15"  # trailing 3d card age
    assert second["source"] == "Glassdoor Email Alert"


def test_recruiter_digest_wrapper():
    jobs = parse_glassdoor_html_email(RECRUITER_HTML, date(2026, 12, 16))
    assert len(jobs) == 1
    job = jobs[0]
    assert job["title"] == "Senior Data Engineer"
    assert job["company"] == "Oddball"
    assert job["location"] == "Remote"
    assert job["glassdoor_job_id"] is None
    assert job["date_posted"] is None  # no age marker -> stays missing


def test_empty_and_garbage():
    assert parse_glassdoor_html_email("", date(2026, 12, 18)) == []
    assert parse_glassdoor_html_email("<p>hello</p>", None) == []


def test_extract_glassdoor_id():
    from src.engine.jit_enrichment import extract_glassdoor_id

    assert extract_glassdoor_id(
        "https://www.glassdoor.com/partner/jobListing.htm?jobListingId=1010354962351"
    ) == "1010354962351"
    assert extract_glassdoor_id(
        "https://www.glassdoor.com/job-listing/j?jl=1010354962351"
    ) == "1010354962351"
    assert extract_glassdoor_id("https://www.linkedin.com/jobs/view/123") is None
    assert extract_glassdoor_id(None) is None


def test_exact_glassdoor_id_match_wins():
    from src.engine.jit_enrichment import _find_qualified_match

    found = [
        {"title": "Data Engineer", "company": "Other Co", "location": "Remote",
         "job_url": "https://www.glassdoor.com/job-listing/j?jl=999"},
        {"title": "data engineer II", "company": "Starbucks", "location": "Nashville, TN",
         "job_url": "https://www.glassdoor.com/job-listing/j?jl=1010354962351"},
    ]
    match = _find_qualified_match(found, "Starbucks", glassdoor_id="1010354962351")
    assert match["company"] == "Starbucks"

# src/ingestion/email_scraper.py
import email
import imaplib
import os
import re
from datetime import timedelta
from email.header import decode_header
from email.utils import parsedate_to_datetime
from urllib.parse import parse_qs, urlparse

from bs4 import BeautifulSoup

from src.ingestion.posted_date import extract_posted_date_from_text

TARGET_KEYWORDS = [
    "data engineer",
    "etl",
    "data pipeline",
    "databricks",
    "snowflake",
    "analytics engineer",
    "big data",
    "python developer",
]

TITLE_MAX_LEN = 150
_URL_RE = re.compile(r"https?://\S+|www\.\S+", re.IGNORECASE)


def clean_job_title(raw_title: str) -> str | None:
    """
    Sanitize a title parsed from an email body.

    LinkedIn sends several alert formats (job alerts, "jobs viewed" reminders,
    "similar jobs" digests). Reminder-style bodies mash the subject line together
    with tracking URLs, so the naive "first line = title" parse produces garbage
    that breaks downstream display. This strips URLs/tracking params, collapses
    whitespace, truncates, and rejects anything that isn't plausibly a job title.
    Returns None when the chunk should be skipped entirely.
    """
    if not raw_title:
        return None
    title = _URL_RE.sub("", raw_title)
    title = re.sub(r"\s+", " ", title).strip(" \t-–—:;,.\"'")
    if len(title) < 8:
        return None
    if len(title) > TITLE_MAX_LEN:
        title = title[:TITLE_MAX_LEN].rstrip() + "…"
    return title


def parse_linkedin_plain_text_email(body_text: str, reference_date=None) -> list:
    """Parses LinkedIn alert blocks separated by dashed lines into structured job records.

    reference_date is the email's received date (its Date header): a chunk
    line like "Posted 2 days ago" resolves against it, not against today —
    an alert fetched days late would otherwise mis-date every job in it.
    Chunks with no posted-date line get date_posted=None. The old behavior
    stamped today, which is the saved date wearing a posted date's clothes
    and is explicitly rejected: a missing posted date stays missing.
    """
    extracted_jobs = []
    chunks = body_text.split("---------------------------------------------------------")

    for chunk in chunks:
        lines = [line.strip() for line in chunk.split("\n") if line.strip()]
        if len(lines) < 3:
            continue

        title = lines[0]

        if any(
            bad in title.lower()
            for bad in [
                "your job alert",
                "new jobs",
                "see all jobs",
                "unsubscribe",
                "this email was",
            ]
        ):
            continue

        # Reminder-style emails mash subject text + tracking URLs into the
        # "title" line; clean it and skip the chunk if nothing usable remains.
        title = clean_job_title(title)
        if not title:
            continue

        company = lines[1]
        location = "United States"
        job_url = "https://www.linkedin.com"
        posted_date = None

        for line in lines[2:]:
            if line.startswith("View job:"):
                url_parts = line.split("View job:")
                if len(url_parts) > 1:
                    job_url = url_parts[1].strip()
            elif posted_date is None and (
                line_date := extract_posted_date_from_text(line, reference_date)
            ):
                posted_date = line_date
            elif not any(
                badge in line.lower()
                for badge in ["company alum", "actively hiring", "apply with", "view job"]
            ):
                if location == "United States":
                    location = line

        extracted_jobs.append(
            {
                "title": title,
                "company": company if company else "Unknown",
                "location": location if location else "United States",
                "job_url": job_url,
                "description": f"Extracted via email alert for {title} at {company}",
                "employment_type": "Unknown",
                "sponsorship": "Not Mentioned",
                "source": "Email Alert",
                "date_posted": posted_date.isoformat() if posted_date else None,
            }
        )

    return extracted_jobs


_GLASSDOOR_RATING_RE = re.compile(r"^\d+(\.\d+)?\s*★$")
_GLASSDOOR_AGE_RE = re.compile(r"^(\d+)d$")
_GLASSDOOR_AGE_PARAM_RE = re.compile(r"age(\d+)d")
_GLASSDOOR_SALARY_RE = re.compile(r"\$[\d.,]+\s*[Kk]?\s*[-–]\s*\$[\d.,]+\s*[Kk]?")


def _glassdoor_age_days(strings, href):
    """Posting age in days from the card's trailing '3d' or the link's
    utm_content age29d marker; None when neither is present."""
    for text in strings:
        if m := _GLASSDOOR_AGE_RE.match(text):
            return int(m.group(1))
    if m := _GLASSDOOR_AGE_PARAM_RE.search(href or ""):
        return int(m.group(1))
    return None


def parse_glassdoor_html_email(body_html: str, reference_date=None) -> list:
    """Parse Glassdoor job-alert HTML into structured job records.

    Two live formats (verified against real mail 2026-12-18):
    - noreply@glassdoor.com "great fit" digest: anchors to
      partner/jobListing.htm?jobListingId=<id> whose text nodes are
      [company, rating?, title, location, salary?, Easy Apply?, age?].
    - info@glassdoor.com recruiter digest: mailesp click-wrapper anchors
      (no listing id) with [title, company, rating, location, salary,
      match%]. The wrapper URL is kept as job_url; widening matches on
      title+company, and the wrapper resolves through the proxy.

    reference_date is the email's Date header; card ages ('3d', age29d)
    resolve against it. No age marker -> date_posted None, never today.
    """
    soup = BeautifulSoup(body_html or "", "html.parser")
    jobs = []
    seen = set()

    for anchor in soup.find_all("a", href=True):
        href = anchor["href"]
        strings = [t.strip() for t in anchor.stripped_strings if t.strip()]
        if len(strings) < 3:
            continue

        listing_id = None
        if "jobListingId=" in href:
            listing_id = parse_qs(urlparse(href).query).get("jobListingId", [None])[0]
            company = strings[0]
            rest = [t for t in strings[1:] if not _GLASSDOOR_RATING_RE.match(t)]
            if len(rest) < 2:
                continue
            title, location = rest[0], rest[1]
            job_url = (
                "https://www.glassdoor.com/partner/jobListing.htm"
                f"?jobListingId={listing_id}"
            )
        elif "mailesp.glassdoor.com" in href and any(
            _GLASSDOOR_RATING_RE.match(t) or t.endswith("% match") for t in strings
        ):
            title, company = strings[0], strings[1]
            location = next(
                (t for t in strings[2:] if t not in ("·",) and not _GLASSDOOR_RATING_RE.match(t)
                 and not _GLASSDOOR_SALARY_RE.search(t) and not t.endswith("% match")),
                "United States",
            )
            job_url = href
        else:
            continue

        title = clean_job_title(title)
        if not title or not company:
            continue
        dedup_key = listing_id or f"{title.lower()}|{company.lower()}"
        if dedup_key in seen:
            continue
        seen.add(dedup_key)

        salary = next((t for t in strings if _GLASSDOOR_SALARY_RE.search(t)), None)
        age_days = _glassdoor_age_days(strings, href)
        posted = (
            reference_date - timedelta(days=age_days)
            if reference_date is not None and age_days is not None
            else None
        )
        jobs.append(
            {
                "title": title,
                "company": company,
                "location": location or "United States",
                "job_url": job_url,
                "description": f"Extracted via email alert for {title} at {company}",
                "employment_type": "Unknown",
                "sponsorship": "Not Mentioned",
                "source": "Glassdoor Email Alert",
                "date_posted": posted.isoformat() if posted else None,
                "salary": salary,
                "glassdoor_job_id": listing_id,
            }
        )

    return jobs


def fetch_jobs_from_email(limit: int = 10) -> list:
    """Connects to Gmail securely, pulls LinkedIn + Glassdoor job alerts, and filters locally."""
    email_user = os.getenv("EMAIL_USER")
    email_password = os.getenv("EMAIL_PASSWORD")

    if not email_user or not email_password:
        print("EMAIL_USER or EMAIL_PASSWORD not set in environment variables.")
        return []

    all_jobs = []
    target_senders = [
        "jobalerts-noreply@linkedin.com",
        "jobs-noreply@linkedin.com",
        "noreply@glassdoor.com",
        "info@glassdoor.com",
    ]

    try:
        mail = imaplib.IMAP4_SSL("imap.gmail.com")
        mail.login(email_user, email_password)
        # Job alerts are filtered out of INBOX into a label (skip inbox),
        # so search All Mail; fall back to INBOX if unavailable.
        status, _ = mail.select('"[Gmail]/All Mail"', readonly=True)
        if status != "OK":
            mail.select("INBOX", readonly=True)

        all_email_ids = set()

        # Collect email IDs from both LinkedIn sender addresses
        for sender in target_senders:
            status, messages = mail.search(None, f'(FROM "{sender}")')
            if status == "OK" and messages[0]:
                for e_id in messages[0].split():
                    all_email_ids.add(e_id)

        if not all_email_ids:
            print("No emails found from job alert addresses.")
            return []

        # Sort and take the most recent ones up to the limit
        sorted_recent_ids = sorted(list(all_email_ids), key=int)[-limit:]

        for e_id in reversed(sorted_recent_ids):
            res, msg_data = mail.fetch(e_id, "(RFC822)")
            if res != "OK":
                continue

            for response_part in msg_data:
                if isinstance(response_part, tuple):
                    msg = email.message_from_bytes(response_part[1])
                    subject_header = decode_header(msg["Subject"])[0]
                    subject = subject_header[0]
                    if isinstance(subject, bytes):
                        subject = subject.decode(subject_header[1] or "utf-8", errors="ignore")

                    sender = (msg.get("From") or "").lower()
                    is_glassdoor = "glassdoor.com" in sender
                    if not is_glassdoor and not any(
                        kw in subject.lower() for kw in TARGET_KEYWORDS
                    ):
                        continue

                    print(f"Processing relevant email alert: '{subject}'")

                    body = ""
                    body_html = ""
                    if msg.is_multipart():
                        for part in msg.walk():
                            payload = part.get_payload(decode=True)
                            if not payload:
                                continue
                            if part.get_content_type() == "text/plain":
                                body += payload.decode("utf-8", errors="ignore")
                            elif part.get_content_type() == "text/html":
                                body_html += payload.decode("utf-8", errors="ignore")
                    else:
                        payload = msg.get_payload(decode=True)
                        if payload:
                            decoded = payload.decode("utf-8", errors="ignore")
                            if msg.get_content_type() == "text/html":
                                body_html = decoded
                            else:
                                body = decoded

                    # The alert's own Date header is the reference for
                    # any "N days ago" line in its body: resolving
                    # against today would mis-date jobs in an alert
                    # fetched days late. Unparseable -> today (the
                    # parser's default); a missing date line still
                    # yields None, never today.
                    try:
                        reference_date = parsedate_to_datetime(msg["Date"]).date()
                    except (TypeError, ValueError, AttributeError):
                        reference_date = None
                    if is_glassdoor:
                        parsed_jobs = parse_glassdoor_html_email(
                            body_html, reference_date
                        )
                        # Glassdoor subjects don't carry the keyword, so
                        # filter on the parsed titles instead.
                        parsed_jobs = [
                            job
                            for job in parsed_jobs
                            if any(
                                kw in job["title"].lower() for kw in TARGET_KEYWORDS
                            )
                        ]
                    else:
                        parsed_jobs = parse_linkedin_plain_text_email(
                            body, reference_date
                        )
                    all_jobs.extend(parsed_jobs)

        mail.logout()
        print(f"Successfully extracted {len(all_jobs)} clean jobs from email alerts.")
    except Exception as e:
        print(f"Email connection/scraping error: {e}")

    return all_jobs

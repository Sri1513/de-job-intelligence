# src/ingestion/career_sites/workday.py
"""Workday CXS (Candidate Experience) API adapter.

Workday powers the public career sites of Intel, Capital One, and many
other large employers. The job-search endpoint is PUBLIC — no login, no
API key, no credentials. Verified 2026-12-01 for both tenants below.

Config params (per company):
    tenant  Workday tenant, e.g. "intel", "capitalone".
    host    Workday instance host, e.g. "wd1", "wd12". Default "wd1".
            Find it from any apply link on the career site:
            https://<tenant>.<host>.myworkdayjobs.com/<site>/job/.../apply
    site    Career-site slug, e.g. "External", "Capital_One".
            Also visible in the apply link, right after the host.

Endpoint:
    POST https://{tenant}.{host}.myworkdayjobs.com/wday/cxs/{tenant}/{site}/jobs
    Body: {"appliedFacets": {}, "limit": 20, "offset": 0, "searchText": "..."}

Response (verified shape):
    {"total": N,
     "jobPostings": [{"title": "...",
                      "externalPath": "/job/<Location>/<Title>_<REQ_ID>",
                      "locationsText": "2 Locations" | "McLean, VA",
                      "postedOn": "Posted Today" | "Posted 5 Days Ago" |
                                  "Posted 30+ Days Ago",
                      "bulletFields": ["<REQ_ID>"],
                      "timeType": "Full time"}]}

Notes:
- The search is a broad keyword match (Intel returns ~800 hits for
  "Data Engineer", mostly unrelated engineering roles). The runner keeps
  only data-role titles; this adapter returns everything the API gives.
- postedOn "30+ Days Ago" means the posting is AT LEAST 30 days old.
  It is stored as today-30d (the most recent date consistent with the
  display) with the raw string kept in metadata["posted_on_raw"].
  Anything unparseable yields a NULL posted date (fail-open, per the
  posted-date rules in src/ingestion/posted_date.py).
- Search results carry NO job description. The full description comes
  from the job-details endpoint (see fetch_description): a GET on
  /wday/cxs/{tenant}/{site} + the listing's externalPath, which returns
  {"jobPostingInfo": {"jobDescription": "<html>..."}}. Verified live
  2026-12-02 for Intel (JR0283881) and Capital One. The runner fetches
  it per data-role job and extracts jd_skill_ids from it.
"""
import html as html_lib
import logging
import re
from datetime import date

from bs4 import BeautifulSoup

from src.ingestion.career_sites.base import CareerSiteAdapter, career_job_id
from src.ingestion.posted_date import parse_posted_date

logger = logging.getLogger("de-job-intelligence.career_sites.workday")

_PAGE_SIZE = 20


class WorkdayAdapter(CareerSiteAdapter):
    ats_name = "workday"
    required_params = ("tenant", "site")

    def __init__(self, company) -> None:
        super().__init__(company)
        self.tenant = company.params["tenant"]
        self.host = company.params.get("host") or "wd1"
        self.site = company.params["site"]
        self.base_url = f"https://{self.tenant}.{self.host}.myworkdayjobs.com"
        self.jobs_url = f"{self.base_url}/wday/cxs/{self.tenant}/{self.site}/jobs"

    def fetch(self, search_text: str, limit: int) -> list[dict]:
        """Paginate the CXS jobs endpoint until `limit` postings or the
        total is exhausted. One polite request per page (see base)."""
        raw: list[dict] = []
        offset = 0
        total = None
        while len(raw) < limit and (total is None or offset < total):
            payload = {
                "appliedFacets": {},
                "limit": _PAGE_SIZE,
                "offset": offset,
                "searchText": search_text,
            }
            page = self._post_json(self.jobs_url, payload)
            postings = page.get("jobPostings") or []
            if total is None:
                total = page.get("total") or 0
                logger.info(
                    "%s (Workday): %d total postings for %r",
                    self.company.name,
                    total,
                    search_text,
                )
            if not postings:
                break
            raw.extend(postings)
            offset += len(postings)
            # No short-page shortcut: a page may legitimately return fewer
            # than _PAGE_SIZE while more remain (total is the authority).
            # offset always advances, so this terminates.
        return raw[:limit]

    def normalize(self, raw: dict) -> dict:
        req_id = (raw.get("bulletFields") or [None])[0] or _req_id_from_path(
            raw.get("externalPath") or ""
        )
        if not req_id:
            raise ValueError(f"Workday posting has no requisition ID: {raw!r}")
        posted = _parse_posted_on(raw.get("postedOn") or "")
        return {
            "job_id": career_job_id(self.company.slug, req_id),
            "title": (raw.get("title") or "").strip(),
            "company": self.company.name,
            "location": (raw.get("locationsText") or "United States").strip(),
            "job_url": f"{self.base_url}/{self.site}" + (raw.get("externalPath") or ""),
            "source": "career-site",
            "description": "",
            "date_posted": posted.isoformat() if posted else None,
            "employment_type": (raw.get("timeType") or "Unknown").strip(),
            "metadata": {
                "req_id": req_id,
                "ats": "workday",
                "posted_on_raw": raw.get("postedOn") or "",
                "locations_text": raw.get("locationsText") or "",
                # Needed to build the job-details URL in fetch_description.
                "external_path": raw.get("externalPath") or "",
            },
        }

    def fetch_job_details_raw(self, job: dict) -> dict:
        """GET the public CXS job-details JSON for one normalized job.

        URL: {base}/wday/cxs/{tenant}/{site} + externalPath, where
        externalPath is the listing's "/job/<Location>/<Title>_<REQ_ID>".
        Verified live 2026-12-02 (Intel JR0283881, Capital One R1004392):
        returns {"jobPostingInfo": {"id": ..., "title": ...,
        "jobDescription": "<html>..."}}. Raises on HTTP failure — the
        caller (fetch_description) turns that into "" (fail-open).
        """
        meta = job.get("metadata") or {}
        ext = (meta.get("external_path") or "").strip()
        if not ext.startswith("/job/"):
            raise ValueError(
                f"{self.company.name} job {job.get('job_id')} has no "
                f"external_path to fetch details for: {ext!r}"
            )
        url = f"{self.base_url}/wday/cxs/{self.tenant}/{self.site}{ext}"
        return self._get_json(url)

    def fetch_description(self, job: dict) -> str:
        """Full job-description TEXT for one normalized job, or "".

        Fail-open by design: ANY failure (no external_path, 404, 429
        exhausted, timeout, missing/empty jobDescription) logs a warning
        and returns "" — the row then stages with the pipeline placeholder
        and is never dropped.
        """
        try:
            data = self.fetch_job_details_raw(job)
        except Exception as exc:  # noqa: BLE001 - fail-open per job
            logger.warning(
                "Could not fetch description for %s job %s: %s",
                self.company.name,
                job.get("job_id"),
                exc,
            )
            return ""
        info = data.get("jobPostingInfo") or {}
        html = info.get("jobDescription") or ""
        text = _html_to_text(html)
        if not text.strip():
            logger.warning(
                "Empty jobDescription for %s job %s",
                self.company.name,
                job.get("job_id"),
            )
            return ""
        return text


def _req_id_from_path(external_path: str) -> str:
    """Fallback req-ID extraction from /job/<Loc>/<Title>_<REQ_ID>[-<n>]."""
    tail = external_path.rstrip("/").rsplit("/", 1)[-1]
    if "_" not in tail:
        return ""
    req = tail.rsplit("_", 1)[-1]
    return req.split("-")[0]


def _parse_posted_on(posted_on: str) -> date | None:
    """'Posted Today' / 'Posted 5 Days Ago' / 'Posted 30+ Days Ago' -> date.

    '30+' is normalized to 30 (the most recent date consistent with the
    display); the raw string is kept in metadata. Unparseable -> None.
    """
    text = (posted_on or "").strip()
    if not text:
        return None
    if text.lower().startswith("posted "):
        text = text[len("posted ") :]
    text = text.replace("+", "")
    return parse_posted_date(text)


def _html_to_text(html: str) -> str:
    """Workday jobDescription HTML -> plain text for scoring/extraction.

    Block elements become line breaks (so section headers survive for
    the skill extractor's section weighting); entities are unescaped;
    runs of whitespace collapse. Returns "" for empty input.
    """
    if not html or not html.strip():
        return ""
    soup = BeautifulSoup(html, "html.parser")
    text = soup.get_text(separator="\n")
    text = html_lib.unescape(text)
    # &nbsp; unescapes to \xa0, which the whitespace collapse below does
    # not match — normalize it to a plain space first.
    text = text.replace("\xa0", " ")
    text = re.sub(r"[ \t]+", " ", text)
    text = re.sub(r"\n\s*\n+", "\n\n", text)
    return text.strip()

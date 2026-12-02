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
- Search results carry NO job description. Rows stage with the pipeline's
  placeholder description until a real description heals them (same as
  email-alert rows); the watch only needs title/company/location/posted.
"""
import logging
from datetime import date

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
            "job_url": self.base_url + (raw.get("externalPath") or ""),
            "source": "career-site",
            "description": "",
            "date_posted": posted.isoformat() if posted else None,
            "employment_type": (raw.get("timeType") or "Unknown").strip(),
            "metadata": {
                "req_id": req_id,
                "ats": "workday",
                "posted_on_raw": raw.get("postedOn") or "",
                "locations_text": raw.get("locationsText") or "",
            },
        }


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

# src/ingestion/career_sites/eightfold.py
"""Eightfold AI (PCSX) API adapter.

Eightfold powers the public career sites of Starbucks and many other
large employers. The job-search and job-details endpoints are PUBLIC —
no login, no API key, no credentials. Verified 2026-12-02 for Starbucks.

Config params (per company):
    tenant  Eightfold subdomain, e.g. "starbucks".
            The career site lives at https://<tenant>.eightfold.ai.
    domain  The `domain` query param the API expects, e.g.
            "starbucks.com". Usually the employer's careers domain.

Endpoints (the same JSON the site's own frontend calls):
    GET https://{tenant}.eightfold.ai/api/pcsx/search
        ?domain={domain}&query={search_text}&start={offset}
    GET https://{tenant}.eightfold.ai/api/pcsx/position_details
        ?domain={domain}&position_id={position_id}

Search response (verified shape):
    {"status": ..., "error": ...,
     "data": {"count": 28,
              "positions": [{"id": 481079590281,
                             "name": "data engineer sr- ST; Seattle, WA",
                             "locations": ["..."],
                             "standardizedLocations": ["Seattle, WA, US"],
                             "postedTs": 1794846954,
                             "positionUrl": "/careers/job/481079590281",
                             "displayJobId": "260079204",
                             "atsJobId": "260079204",
                             "department": "Engineering",
                             "workLocationOption": "onsite",
                             ...}]}}

Details response (verified shape):
    {"data": {"id": 481079590281,
              "name": "data engineer sr- ST; Seattle, WA",
              "jobDescription": "<html>...full JD...</html>",
              "publicUrl": "https://apply.starbucks.com/careers/job/481079590281",
              "postedTs": 1794846954,
              "efcustomTextPayRangenonretail": ["116500-191100"],
              ...}}

Notes:
- Page size is a HARD 10: the API returns at most 10 positions per
  call even when asked for more, so `start` advances by 10 (by the
  number of positions actually returned) until `count` is covered or
  the runner's --limit is reached. `query` is applied server-side.
- `postedTs` is a Unix timestamp (seconds, UTC). It is stored as the
  UTC calendar date. `creationTs` is the fallback when `postedTs` is
  absent; both absent yields a NULL posted date (fail-open).
- Search results carry NO job description and NO publicUrl. The full
  description comes from the position_details endpoint (see
  fetch_description). The staged job_url is the absolute Eightfold
  position URL (https://<tenant>.eightfold.ai/careers/job/<id>); the
  employer's apply link (publicUrl, e.g. apply.starbucks.com) is kept
  in metadata["public_url"].
- The OLD endpoint /api/apply/v2/jobs answers 403 on some tenants now;
  it is NOT used. If /api/pcsx/search ever 403s for a tenant, the v2
  endpoint (same envelope shape, snake_case fields) is a candidate
  fallback — TODO if that ever happens for a live tenant.
- Rate limiting: Eightfold 429s on bursts (seen live on other tenants).
  Keep rate_limit_seconds >= 5 and rely on the base.py 429 backoff.
"""
import logging
from datetime import datetime, timezone

from src.ingestion.career_sites.base import CareerSiteAdapter, career_job_id
from src.ingestion.career_sites.workday import _html_to_text

logger = logging.getLogger("de-job-intelligence.career_sites.eightfold")

# Eightfold returns at most 10 positions per search call, regardless of
# any page-size parameter. `start` advances by the positions returned.
_PAGE_SIZE = 10


class EightfoldAdapter(CareerSiteAdapter):
    ats_name = "eightfold"
    required_params = ("tenant", "domain")

    def __init__(self, company) -> None:
        super().__init__(company)
        self.tenant = company.params["tenant"]
        self.domain = company.params["domain"]
        self.base_url = f"https://{self.tenant}.eightfold.ai"
        self.search_url = f"{self.base_url}/api/pcsx/search"
        self.details_url = f"{self.base_url}/api/pcsx/position_details"

    def fetch(self, search_text: str, limit: int) -> list[dict]:
        """Paginate the PCSX search endpoint until `limit` postings or
        the total is exhausted. One polite request per page (see base)."""
        raw: list[dict] = []
        start = 0
        total = None
        while len(raw) < limit and (total is None or start < total):
            params = {
                "domain": self.domain,
                "query": search_text,
                "start": start,
            }
            page = self._get_json(self.search_url, params=params)
            data = page.get("data") or {}
            positions = data.get("positions") or []
            if total is None:
                total = data.get("count") or 0
                logger.info(
                    "%s (Eightfold): %d total postings for %r",
                    self.company.name,
                    total,
                    search_text,
                )
            if not positions:
                break
            raw.extend(positions)
            start += len(positions)
            # No short-page shortcut: a page may legitimately return
            # fewer than _PAGE_SIZE while more remain (count is the
            # authority). start always advances, so this terminates.
        return raw[:limit]

    def normalize(self, raw: dict) -> dict:
        position_id = raw.get("id")
        if position_id is None or str(position_id).strip() == "":
            raise ValueError(f"Eightfold position has no id: {raw!r}")
        position_id = str(position_id).strip()
        posted = _posted_date(raw)
        locations = raw.get("locations") or []
        standardized = raw.get("standardizedLocations") or []
        location = (
            (locations[0] if locations else "")
            or (standardized[0] if standardized else "")
            or "United States"
        )
        position_url = (raw.get("positionUrl") or "").strip()
        return {
            "job_id": career_job_id(self.company.slug, position_id),
            "title": (raw.get("name") or "").strip(),
            "company": self.company.name,
            "location": str(location).strip(),
            "job_url": self.base_url + position_url
            if position_url.startswith("/")
            else position_url or self.base_url,
            "source": "career-site",
            "description": "",
            "date_posted": posted,
            "employment_type": "Unknown",
            "metadata": {
                "req_id": position_id,
                "ats": "eightfold",
                "position_id": position_id,
                "display_job_id": raw.get("displayJobId") or "",
                "ats_job_id": raw.get("atsJobId") or "",
                "department": raw.get("department") or "",
                "work_location_option": raw.get("workLocationOption") or "",
                "posted_ts": raw.get("postedTs"),
                "position_url": position_url,
                # The employer's apply link; only present in the details
                # payload, so empty here — see fetch_description.
                "public_url": "",
            },
        }

    def fetch_job_details_raw(self, job: dict) -> dict:
        """GET the public PCSX position-details JSON for one normalized job.

        URL: {base}/api/pcsx/position_details?domain={domain}
             &position_id={position_id}.
        Verified live 2026-12-02 (Starbucks 481079590281):
        returns {"data": {"jobDescription": "<html>...", "publicUrl":
        "https://apply.starbucks.com/careers/job/481079590281", ...}}.
        Raises on HTTP failure — the caller (fetch_description) turns
        that into "" (fail-open).
        """
        meta = job.get("metadata") or {}
        position_id = str(meta.get("position_id") or "").strip()
        if not position_id:
            raise ValueError(
                f"{self.company.name} job {job.get('job_id')} has no "
                f"position_id to fetch details for"
            )
        params = {"domain": self.domain, "position_id": position_id}
        return self._get_json(self.details_url, params=params)

    def fetch_description(self, job: dict) -> str:
        """Full job-description TEXT for one normalized job, or "".

        Fail-open by design: ANY failure (no position_id, 404, 429
        exhausted, timeout, missing/empty jobDescription) logs a warning
        and returns "" — the row then stages with the pipeline placeholder
        and is never dropped. Returns plain TEXT (HTML stripped), the
        same contract as WorkdayAdapter.fetch_description.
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
        detail = data.get("data") or {}
        html = detail.get("jobDescription") or ""
        text = _html_to_text(html)
        if not text.strip():
            logger.warning(
                "Empty jobDescription for %s job %s",
                self.company.name,
                job.get("job_id"),
            )
            return ""
        return text


def _posted_date(raw: dict) -> str | None:
    """postedTs (Unix seconds, UTC) -> ISO date string.

    Falls back to creationTs when postedTs is absent; both absent (or
    unparseable) yields None (fail-open, per the posted-date rules).
    """
    for key in ("postedTs", "creationTs"):
        ts = raw.get(key)
        if ts is None:
            continue
        try:
            return datetime.fromtimestamp(
                float(ts), tz=timezone.utc
            ).date().isoformat()
        except (TypeError, ValueError, OverflowError, OSError):
            continue
    return None

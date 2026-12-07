# src/ingestion/career_sites/base.py
"""Base types for the config-driven career-site scraper.

One adapter per ATS (Workday, Eightfold, ...). One config entry per company.
Adding a company on an existing ATS = config only. Adding a new ATS = one
adapter file + one line in the registry (src/ingestion/career_sites/__init__.py).

Adapters fetch PUBLIC listings only — no login, no API key, no credentials.
If an ATS needs auth, do not write an adapter for it; report it instead.
"""
import logging
import re
import time
from abc import ABC, abstractmethod
from dataclasses import dataclass, field
from typing import Any

import requests

try:
    from curl_cffi import requests as _cffi_requests
    from curl_cffi.requests.exceptions import RequestException as _CffiRequestException

    _HAS_CFFI = True
except ImportError:  # pragma: no cover - curl_cffi is installed in the image
    _cffi_requests = None
    _CffiRequestException = None
    _HAS_CFFI = False

# curl_cffi transport errors, translated to requests errors so _call_json
# retries them the same way. Empty when curl_cffi is not installed.
_CFFI_ERRORS: tuple[type[BaseException], ...] = (
    (_CffiRequestException,) if _HAS_CFFI else ()
)

logger = logging.getLogger("de-job-intelligence.career_sites")

# Identifies the platform in every request. Polite scraping means saying
# who you are; a browser-mimicking UA would hide that.
USER_AGENT = (
    "de-job-intelligence career-site-scraper/1.0 "
    "(personal job search; +https://sriomkar.com)"
)

# 429 backoff: first retry after rate_limit_seconds * 2, doubling each time.
_MAX_429_RETRIES = 5
# Total HTTP attempts per call (initial + retries) for both 429 backoff
# and transient network errors.
_MAX_ATTEMPTS = _MAX_429_RETRIES + 1


@dataclass
class CompanyConfig:
    """One entry from config/career_sites.yaml."""

    name: str
    slug: str
    ats: str
    enabled: bool = True
    search_text: str = "Data Engineer"
    rate_limit_seconds: float = 5.0
    params: dict[str, Any] = field(default_factory=dict)
    comment: str = ""


def _slugify(value: str) -> str:
    slug = (value or "unknown").lower().strip()
    slug = re.sub(r"[^a-z0-9]+", "-", slug)
    return slug.strip("-") or "unknown"


class CareerSiteAdapter(ABC):
    """One ATS. fetch() returns raw postings; normalize() maps one raw
    posting to the common job dict stage_raw_jobs expects."""

    #: registry key (must match the `ats` value in career_sites.yaml)
    ats_name: str = ""
    #: ATS-specific params the adapter requires (validated in __init__)
    required_params: tuple[str, ...] = ()

    def __init__(self, company: CompanyConfig) -> None:
        self.company = company
        missing = [p for p in self.required_params if not company.params.get(p)]
        if missing:
            raise ValueError(
                f"{self.__class__.__name__} for company '{company.name}' "
                f"is missing required params: {', '.join(missing)}"
            )
        # use_curl: route this company's HTTP through curl_cffi (Chrome
        # impersonation) instead of requests. Intel's Workday (wd1)
        # fingerprints the HTTP client — Python requests AND the
        # container's curl binary (8.14.1/OpenSSL 3.5.9) both get 429 on
        # every attempt, while curl_cffi with Chrome impersonation
        # returns 200 with the identical URL, headers and payload
        # (verified 2026-12-07). Opt-in per company via params; the
        # default stays requests for every other tenant.
        self.use_curl = bool(company.params.get("use_curl", False))
        if self.use_curl:
            if not _HAS_CFFI:
                raise RuntimeError(
                    f"Company {company.name!r} sets use_curl but the "
                    "curl_cffi package is not installed"
                )
            self.session = _cffi_requests.Session(impersonate="chrome")
        else:
            self.session = requests.Session()
        self.session.headers.update(
            {"User-Agent": USER_AGENT, "Accept": "application/json"}
        )

    @abstractmethod
    def fetch(self, search_text: str, limit: int) -> list[dict]:
        """Fetch up to `limit` raw postings matching `search_text`."""
        raise NotImplementedError

    @abstractmethod
    def normalize(self, raw: dict) -> dict:
        """Map one raw posting to the common job dict.

        Must set job_id to a STABLE req-ID-based value
        (career-<company-slug>-<req-id>). Never rely on generate_job_id:
        it hashes company:title only, so two roles with the same title at
        the same company (e.g. two Capital One Data Engineer 5 postings)
        would collide into one row.
        """
        raise NotImplementedError

    def scrape(self, search_text: str, limit: int) -> list[dict]:
        """fetch() + normalize(), skipping raw postings that fail to
        normalize (logged, never fatal — one bad posting must not kill
        the whole company run)."""
        jobs: list[dict] = []
        for raw in self.fetch(search_text, limit):
            try:
                jobs.append(self.normalize(raw))
            except Exception as exc:  # noqa: BLE001 - per-posting fail-open
                logger.warning(
                    "Skipping un-normalizable %s posting %r: %s",
                    self.company.name,
                    raw,
                    exc,
                )
        return jobs

    def fetch_description(self, job: dict) -> str:
        """Fetch the full job-description TEXT for one normalized job dict.

        Default: this ATS has no public job-details endpoint — returns ""
        and the row stages with the pipeline placeholder. Adapters that
        DO have a public details endpoint override this.

        Must be fail-open: return "" on ANY failure (HTTP error, 404,
        timeout, unparseable payload) and log it. Never raise — a single
        job's description must never abort the company run.
        """
        return ""

    # -- polite HTTP ---------------------------------------------------
    def _request(self, method: str, url: str, **kwargs):
        """Call self.session.<method>, translating curl_cffi transport
        errors to requests errors so _call_json retries them the same
        way it retries requests transport errors. Only applies when the
        session is curl_cffi (use_curl); a requests session raises
        requests errors already, which pass through untouched."""
        try:
            return getattr(self.session, method)(url, **kwargs)
        except _CFFI_ERRORS as exc:
            raise requests.exceptions.ConnectionError(str(exc)) from exc

    def _call_json(self, url: str, make_request) -> dict:
        """Run make_request() (returns a requests.Response) with rate
        limiting, 429 backoff, and transient-error retry; return the
        parsed JSON.

        Sleeps rate_limit_seconds before every attempt (Workday 429s on
        rapid repeats — verified 2026-12-01). On 429, backs off
        exponentially (respecting Retry-After when present). Transient
        network errors — connection reset, timeout, truncated chunked
        body (the sandbox egress proxy truncates large responses, seen
        as IncompleteRead on Workday job-details) — are retried with
        backoff too. HTTP errors (404 etc.) raise immediately: retrying
        them cannot help. After all attempts, raises the last transient
        error, or a rate-limit RuntimeError when every attempt 429'd.
        """
        delay = max(float(self.company.rate_limit_seconds), 0.0)
        last_exc: Exception | None = None
        for attempt in range(_MAX_ATTEMPTS):
            time.sleep(delay)
            try:
                response = make_request()
            except (
                requests.exceptions.ConnectionError,
                requests.exceptions.Timeout,
                requests.exceptions.ChunkedEncodingError,
            ) as exc:
                last_exc = exc
                wait = delay * (2**attempt)
                logger.warning(
                    "Transient network error from %s (%s); retrying in "
                    "%.0fs (attempt %d/%d)",
                    url,
                    exc,
                    wait,
                    attempt + 1,
                    _MAX_ATTEMPTS,
                )
                time.sleep(wait)
                continue
            if response.status_code != 429:
                response.raise_for_status()
                try:
                    return response.json()
                except (
                    requests.exceptions.ConnectionError,
                    requests.exceptions.Timeout,
                    requests.exceptions.ChunkedEncodingError,
                    ValueError,
                ) as exc:
                    # Body read / JSON decode failed (e.g. IncompleteRead
                    # on a truncated chunked body) — retry the request.
                    last_exc = exc
                    wait = delay * (2**attempt)
                    logger.warning(
                        "Unreadable response body from %s (%s); retrying "
                        "in %.0fs (attempt %d/%d)",
                        url,
                        exc,
                        wait,
                        attempt + 1,
                        _MAX_ATTEMPTS,
                    )
                    time.sleep(wait)
                    continue
            retry_after = response.headers.get("Retry-After")
            wait = float(retry_after) if retry_after else delay * (2**attempt)
            logger.warning(
                "429 from %s (attempt %d/%d); waiting %.0fs",
                url,
                attempt + 1,
                _MAX_429_RETRIES,
                wait,
            )
            time.sleep(wait)
        if last_exc is not None:
            raise last_exc
        raise RuntimeError(
            f"Still rate-limited (429) by {url} after {_MAX_429_RETRIES} retries"
        )

    def _post_json(self, url: str, payload: dict) -> dict:
        """POST JSON with rate limiting + 429 backoff + transient retry."""
        return self._call_json(
            url, lambda: self._request("post", url, json=payload, timeout=30)
        )

    def _get_json(self, url: str, params: dict | None = None) -> dict:
        """GET JSON with the same rate limiting + 429 backoff as _post_json."""
        return self._call_json(
            url, lambda: self._request("get", url, params=params, timeout=30)
        )


def career_job_id(company_slug: str, req_id: str) -> str:
    """Stable job_id for a career-site posting.

    Includes the company's own requisition ID, so two roles with the
    same title at the same company stay distinct rows. The company slug
    is lowercased; the req ID keeps its original case (Workday req IDs
    are uppercase: JR0283881, R1005697) so the ID matches the posting URL.
    """
    clean_req = re.sub(r"[^A-Za-z0-9]+", "-", (req_id or "").strip()).strip("-")
    return f"career-{_slugify(company_slug)}-{clean_req or 'unknown'}"

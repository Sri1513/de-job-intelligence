# tests/test_career_sites.py
"""Unit tests for the config-driven career-site scraper.

Covers: config loading (valid + invalid), Workday response parsing and
normalization (fixture = the real Intel CXS response shape, verified
2026-12-01), Eightfold response parsing and normalization (fixtures =
the real Starbucks PCSX responses, verified 2026-12-02), job_id
uniqueness, posted-date parsing, runner dedup, rate-limit backoff, and
the stage_raw_jobs allow_provided_job_id flag, and main() routing every
scrape through the residential proxy.
No live network, no live DB: HTTP is mocked, the DB is a FakeCursor.
"""
import json
import sys
from datetime import date, timedelta
from pathlib import Path
from unittest.mock import MagicMock

import pytest
import requests
from curl_cffi import requests as cffi_requests
from curl_cffi.requests.exceptions import RequestException as CffiRequestException

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))

import run_career_site_scrape  # noqa: E402

from src.engine.pipeline_utils import stage_raw_jobs  # noqa: E402
from src.ingestion.career_sites import (  # noqa: E402
    CompanyConfig,
    get_adapter,
    load_career_sites_config,
)
from src.ingestion.career_sites.base import career_job_id  # noqa: E402
from src.ingestion.career_sites.eightfold import (  # noqa: E402
    EightfoldAdapter,
    _posted_date,
)
from src.ingestion.career_sites.workday import (  # noqa: E402
    WorkdayAdapter,
    _html_to_text,
    _parse_posted_on,
    _req_id_from_path,
)

# Real Workday job-details response, fetched live 2026-12-02 (Intel
# JR0283881) and saved as a fixture — tests never hit the live API.
_FIXTURES = Path(__file__).resolve().parent / "fixtures" / "career_sites"
INTEL_JOB_DETAILS = json.loads(
    (_FIXTURES / "intel_job_JR0283881_details.json").read_text(encoding="utf-8")
)

# Real Eightfold PCSX search + position-details responses, fetched live
# 2026-12-02 (Starbucks) and saved as fixtures — tests never hit the
# live API. Search: 28 hits for "Data Engineer", 10 per page.
STARBUCKS_SEARCH = json.loads(
    (_FIXTURES / "starbucks_search_data_engineer.json").read_text(
        encoding="utf-8"
    )
)
STARBUCKS_JOB_DETAILS = json.loads(
    (_FIXTURES / "starbucks_job_481079590281_details.json").read_text(
        encoding="utf-8"
    )
)

# --- Fixture: real Intel CXS response shape (verified 2026-12-01) --------
# POST https://intel.wd1.myworkdayjobs.com/wday/cxs/intel/External/jobs
# {"appliedFacets":{},"limit":20,"offset":0,"searchText":"Data Engineer"}
INTEL_PAGE_1 = {
    "total": 3,
    "jobPostings": [
        {
            "title": "Data Scientist/Statistician",
            "externalPath": "/job/US-Arizona-Phoenix/Data-Scientist-Statistician_JR0283881",
            "locationsText": "2 Locations",
            "postedOn": "Posted 5 Days Ago",
            "bulletFields": ["JR0283881"],
        },
        {
            "title": "Director of Data Governance and Operations",
            "externalPath": "/job/US-California-Folsom/Director-of-Data-Governance-and-Operations_JR0284841",
            "locationsText": "3 Locations",
            "postedOn": "Posted 30+ Days Ago",
            "bulletFields": ["JR0284841"],
        },
    ],
}
INTEL_PAGE_2 = {
    "total": 3,
    "jobPostings": [
        {
            "title": "Database Administrator PL/SQL Developer",
            "externalPath": "/job/US-Arizona-Phoenix/Database-Administrator-PL-SQL-Developer_JR0286800",
            "locationsText": "2 Locations",
            "postedOn": "Posted 30+ Days Ago",
            "bulletFields": ["JR0286800"],
        },
    ],
}


def _company(**overrides):
    base = {
        "name": "Intel",
        "slug": "intel",
        "ats": "workday",
        "enabled": True,
        "search_text": "Data Engineer",
        "rate_limit_seconds": 5,
        "params": {"tenant": "intel", "host": "wd1", "site": "External"},
    }
    base.update(overrides)
    return CompanyConfig(**base)


def _resp(status, payload=None, headers=None):
    mock = MagicMock()
    mock.status_code = status
    mock.headers = headers or {}
    mock.json.return_value = payload or {}
    mock.raise_for_status.return_value = None
    return mock


class FakeCursor:
    """Statements recorded; fetchone/fetchall dispatch on SQL text."""

    def __init__(self, existing_ids=None):
        self.existing_ids = set(existing_ids or [])
        self.statements = []
        self._last_sql = ""

    def execute(self, sql, params=None):
        self.statements.append((sql, params))
        self._last_sql = sql

    def fetchone(self):
        return None

    def fetchall(self):
        if "WHERE job_id = ANY" in self._last_sql:
            return [{"job_id": jid} for jid in self.existing_ids]
        return []

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


class FakeConnection:
    def __init__(self, cursor):
        self._cursor = cursor

    def cursor(self):
        return self._cursor

    def commit(self):
        pass

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


# --- config loading ------------------------------------------------------


def _write_config(tmp_path, text):
    path = tmp_path / "career_sites.yaml"
    path.write_text(text, encoding="utf-8")
    return path


def test_config_loads_valid(tmp_path):
    path = _write_config(
        tmp_path,
        """
title_match:
  - "data engineer"
  - "etl"
companies:
  - name: "Intel"
    slug: "intel"
    ats: "workday"
    enabled: true
    search_text: "Data Engineer"
    rate_limit_seconds: 5
    params: {tenant: "intel", host: "wd1", site: "External"}
  - name: "Starbucks"
    slug: "starbucks"
    ats: "eightfold"
    enabled: false
    search_text: "Data Engineer"
    params: {tenant: "starbucks"}
    comment: "adapter pending"
""",
    )
    config = load_career_sites_config(path)
    assert [c.name for c in config.companies] == ["Intel", "Starbucks"]
    assert config.companies[0].ats == "workday"
    assert config.companies[0].rate_limit_seconds == 5
    assert config.companies[1].enabled is False
    assert config.title_match == ("data engineer", "etl")


def test_config_missing_file(tmp_path):
    with pytest.raises(FileNotFoundError):
        load_career_sites_config(tmp_path / "nope.yaml")


def test_config_missing_name(tmp_path):
    path = _write_config(tmp_path, "companies:\n  - slug: x\n    ats: workday\n")
    with pytest.raises(ValueError, match="missing 'name'"):
        load_career_sites_config(path)


def test_config_duplicate_slug(tmp_path):
    path = _write_config(
        tmp_path,
        "companies:\n"
        "  - {name: A, slug: dup, ats: workday}\n"
        "  - {name: B, slug: dup, ats: workday}\n",
    )
    with pytest.raises(ValueError, match="Duplicate company slug"):
        load_career_sites_config(path)


def test_config_negative_rate_limit(tmp_path):
    path = _write_config(
        tmp_path,
        "companies:\n"
        "  - {name: A, slug: a, ats: workday, rate_limit_seconds: -1}\n",
    )
    with pytest.raises(ValueError, match="negative"):
        load_career_sites_config(path)


def test_config_title_match_defaults(tmp_path):
    path = _write_config(
        tmp_path, "companies:\n  - {name: A, slug: a, ats: workday}\n"
    )
    config = load_career_sites_config(path)
    assert "data engineer" in config.title_match
    assert "etl" in config.title_match


# --- registry ------------------------------------------------------------


def test_get_adapter_workday():
    adapter = get_adapter(_company())
    assert isinstance(adapter, WorkdayAdapter)


def test_get_adapter_unknown_ats():
    with pytest.raises(ValueError, match="No adapter registered for ATS 'nope'"):
        get_adapter(_company(ats="nope"))


def test_workday_adapter_missing_params():
    with pytest.raises(ValueError, match="missing required params"):
        WorkdayAdapter(_company(params={"tenant": "intel"}))


# --- Workday parsing / normalization --------------------------------------


def test_workday_fetch_paginates(monkeypatch):
    sleeps = []
    monkeypatch.setattr(
        "src.ingestion.career_sites.base.time.sleep", lambda s: sleeps.append(s)
    )
    adapter = WorkdayAdapter(_company(rate_limit_seconds=0))
    adapter.session = MagicMock()
    adapter.session.post.side_effect = [
        _resp(200, INTEL_PAGE_1),
        _resp(200, INTEL_PAGE_2),
    ]
    raw = adapter.fetch("Data Engineer", limit=20)
    assert len(raw) == 3
    assert [r["bulletFields"][0] for r in raw] == ["JR0283881", "JR0284841", "JR0286800"]
    calls = adapter.session.post.call_args_list
    assert calls[0].kwargs["json"]["offset"] == 0
    assert calls[1].kwargs["json"]["offset"] == 2
    assert calls[0].args[0].endswith("/wday/cxs/intel/External/jobs")


def test_workday_normalize_intel_posting():
    adapter = WorkdayAdapter(_company())
    job = adapter.normalize(INTEL_PAGE_1["jobPostings"][0])
    assert job["job_id"] == "career-intel-JR0283881"
    assert job["title"] == "Data Scientist/Statistician"
    assert job["company"] == "Intel"
    assert job["location"] == "2 Locations"
    assert job["job_url"] == (
        "https://intel.wd1.myworkdayjobs.com"
        "/External/job/US-Arizona-Phoenix/Data-Scientist-Statistician_JR0283881"
    )
    assert job["source"] == "career-site"
    assert job["date_posted"] == (date.today() - timedelta(days=5)).isoformat()
    assert job["metadata"]["req_id"] == "JR0283881"
    assert job["metadata"]["posted_on_raw"] == "Posted 5 Days Ago"


def test_workday_normalize_30_plus_days():
    adapter = WorkdayAdapter(_company())
    job = adapter.normalize(INTEL_PAGE_1["jobPostings"][1])
    # "30+ Days Ago" stores as today-30d (most recent date the display allows).
    assert job["date_posted"] == (date.today() - timedelta(days=30)).isoformat()
    assert job["metadata"]["posted_on_raw"] == "Posted 30+ Days Ago"


def test_job_id_unique_across_same_title(monkeypatch):
    # Two roles, same company + same title, different req IDs: the exact
    # case generate_job_id would collapse into one row.
    adapter = WorkdayAdapter(_company(name="Capital One", slug="capital-one"))
    raw_a = {
        "title": "Data Engineer 5",
        "externalPath": "/job/X/Data-Engineer-5_R1005323",
        "locationsText": "McLean, VA",
        "postedOn": "Posted Today",
        "bulletFields": ["R1005323"],
    }
    raw_b = dict(raw_a, externalPath="/job/X/Data-Engineer-5_R1004701", bulletFields=["R1004701"])
    job_a = adapter.normalize(raw_a)
    job_b = adapter.normalize(raw_b)
    assert job_a["job_id"] == "career-capital-one-R1005323"
    assert job_b["job_id"] == "career-capital-one-R1004701"
    assert job_a["job_id"] != job_b["job_id"]


def test_normalize_missing_req_id():
    adapter = WorkdayAdapter(_company())
    with pytest.raises(ValueError, match="no requisition ID"):
        adapter.normalize(
            {"title": "X", "externalPath": "/job/NoReqHere", "bulletFields": []}
        )


def test_req_id_from_path_fallback():
    assert _req_id_from_path("/job/X/Data-Engineer-5_R1005697-1") == "R1005697"
    assert _req_id_from_path("/job/NoReqHere") == ""
    assert _req_id_from_path("") == ""


def test_parse_posted_on_variants():
    today = date.today()
    assert _parse_posted_on("Posted Today") == today
    assert _parse_posted_on("Posted Yesterday") == today - timedelta(days=1)
    assert _parse_posted_on("Posted 5 Days Ago") == today - timedelta(days=5)
    assert _parse_posted_on("Posted 30+ Days Ago") == today - timedelta(days=30)
    assert _parse_posted_on("Posted 2 Weeks Ago") == today - timedelta(weeks=2)
    assert _parse_posted_on("") is None
    assert _parse_posted_on("Posted sometime") is None


def test_career_job_id_slugifies():
    assert career_job_id("Capital One", "R1005697") == "career-capital-one-R1005697"


# --- rate-limit backoff ----------------------------------------------------


def test_workday_429_then_success(monkeypatch):
    sleeps = []
    monkeypatch.setattr(
        "src.ingestion.career_sites.base.time.sleep", lambda s: sleeps.append(s)
    )
    adapter = WorkdayAdapter(_company(rate_limit_seconds=5))
    adapter.session = MagicMock()
    adapter.session.post.side_effect = [
        _resp(429, headers={}),
        _resp(429, headers={"Retry-After": "7"}),
        # total=1 so the single posting completes the run (no 4th request).
        _resp(200, {"total": 1, "jobPostings": INTEL_PAGE_2["jobPostings"]}),
    ]
    raw = adapter.fetch("Data Engineer", limit=20)
    assert len(raw) == 1
    assert adapter.session.post.call_count == 3
    # sleeps: pre-request delay (5) + backoff 5*2^0 + pre-request delay (5)
    # + Retry-After 7 + pre-request delay (5). Exact order aside, the
    # backoff must have waited longer than the plain rate limit at least once.
    assert max(sleeps) >= 7
    assert 7.0 in sleeps  # Retry-After honored


def test_workday_429_gives_up(monkeypatch):
    monkeypatch.setattr("src.ingestion.career_sites.base.time.sleep", lambda s: None)
    adapter = WorkdayAdapter(_company(rate_limit_seconds=0))
    adapter.session = MagicMock()
    adapter.session.post.return_value = _resp(429, headers={})
    with pytest.raises(RuntimeError, match="Still rate-limited"):
        adapter.fetch("Data Engineer", limit=20)
    assert adapter.session.post.call_count == 6  # initial + 5 retries


# --- curl transport (Intel: Workday fingerprints the HTTP client) ---------
# Intel's Workday (wd1) returns 429 to Python requests AND to the
# container's curl binary (8.14.1/OpenSSL 3.5.9), while curl_cffi with
# Chrome impersonation returns 200 with the identical URL, headers and
# payload (verified 2026-12-07). use_curl routes a company through a
# curl_cffi Session instead of requests. No live network: the session is
# mocked; the live proof is the Intel-only run after merge.


def _curl_company():
    return _company(
        rate_limit_seconds=0,
        params={
            "tenant": "intel",
            "host": "wd1",
            "site": "External",
            "use_curl": True,
        },
    )


def test_workday_adapter_use_curl_flag():
    assert WorkdayAdapter(_company()).use_curl is False
    assert WorkdayAdapter(_curl_company()).use_curl is True


def test_config_intel_and_nea_use_curl():
    # Intel and NEA (both wd1 tenants) fingerprint the HTTP client;
    # they route through curl_cffi Chrome impersonation. Every other
    # company keeps plain requests.
    config_path = (
        Path(__file__).resolve().parents[1] / "config" / "career_sites.yaml"
    )
    config = load_career_sites_config(str(config_path))
    for slug in ("intel", "nea"):
        company = [c for c in config.companies if c.slug == slug][0]
        assert company.params.get("use_curl") is True
    assert all(
        not c.params.get("use_curl")
        for c in config.companies
        if c.slug not in ("intel", "nea")
    )


def test_curl_session_is_cffi():
    # use_curl swaps the session to curl_cffi (Chrome impersonation);
    # every other company keeps a plain requests Session.
    assert isinstance(WorkdayAdapter(_company()).session, requests.Session)
    assert isinstance(
        WorkdayAdapter(_curl_company()).session, cffi_requests.Session
    )


def test_cffi_post_success(monkeypatch):
    monkeypatch.setattr(
        "src.ingestion.career_sites.base.time.sleep", lambda s: None
    )
    adapter = WorkdayAdapter(_curl_company())
    adapter.session = MagicMock()
    adapter.session.post.return_value = _resp(
        200, {"total": 1, "jobPostings": INTEL_PAGE_2["jobPostings"]}
    )
    data = adapter._post_json(
        adapter.jobs_url,
        {"appliedFacets": {}, "limit": 20, "offset": 0, "searchText": "Data Engineer"},
    )
    assert data["total"] == 1
    call = adapter.session.post.call_args
    assert call.args[0].endswith("/wday/cxs/intel/External/jobs")
    assert call.kwargs["json"]["searchText"] == "Data Engineer"
    assert call.kwargs["timeout"] == 30


def test_cffi_429_then_success(monkeypatch):
    monkeypatch.setattr(
        "src.ingestion.career_sites.base.time.sleep", lambda s: None
    )
    adapter = WorkdayAdapter(_curl_company())
    adapter.session = MagicMock()
    adapter.session.post.side_effect = [
        _resp(429, headers={}),
        _resp(429, headers={"Retry-After": "7"}),
        _resp(200, {"total": 1, "jobPostings": INTEL_PAGE_2["jobPostings"]}),
    ]
    raw = adapter.fetch("Data Engineer", limit=20)
    assert len(raw) == 1
    assert raw[0]["bulletFields"][0] == "JR0286800"
    assert adapter.session.post.call_count == 3


def test_cffi_error_translates_to_requests(monkeypatch):
    # A curl_cffi transport error must become a requests ConnectionError
    # so _call_json retries it instead of failing the company run.
    monkeypatch.setattr(
        "src.ingestion.career_sites.base.time.sleep", lambda s: None
    )
    adapter = WorkdayAdapter(_curl_company())
    adapter.session = MagicMock()
    adapter.session.post.side_effect = [
        CffiRequestException("DNS error"),
        CffiRequestException("DNS error"),
        _resp(200, {"total": 1, "jobPostings": INTEL_PAGE_2["jobPostings"]}),
    ]
    raw = adapter.fetch("Data Engineer", limit=20)
    assert len(raw) == 1
    assert adapter.session.post.call_count == 3


def test_cffi_fetch_paginates(monkeypatch):
    monkeypatch.setattr(
        "src.ingestion.career_sites.base.time.sleep", lambda s: None
    )
    adapter = WorkdayAdapter(_curl_company())
    adapter.session = MagicMock()
    adapter.session.post.side_effect = [
        _resp(200, INTEL_PAGE_1),
        _resp(200, INTEL_PAGE_2),
    ]
    raw = adapter.fetch("Data Engineer", limit=20)
    assert len(raw) == 3
    assert [r["bulletFields"][0] for r in raw] == [
        "JR0283881",
        "JR0284841",
        "JR0286800",
    ]
    calls = adapter.session.post.call_args_list
    assert calls[0].kwargs["json"]["offset"] == 0
    assert calls[1].kwargs["json"]["offset"] == 2


# --- runner -----------------------------------------------------------------


def test_is_data_role_title():
    match = ("data engineer", "etl", "data scientist")
    assert run_career_site_scrape.is_data_role_title("Data Engineer", match)
    assert run_career_site_scrape.is_data_role_title("Senior Data Engineer, AI", match)
    assert run_career_site_scrape.is_data_role_title("ETL Developer", match)
    assert not run_career_site_scrape.is_data_role_title(
        "Sales Application Engineer - Data Center", match
    )
    assert not run_career_site_scrape.is_data_role_title("Data Entry Specialist", match)


def _fake_adapter_jobs():
    return [
        {
            "job_id": "career-intel-JR0283881",
            "title": "Data Scientist/Statistician",
            "company": "Intel",
            "location": "2 Locations",
            "job_url": "https://intel.wd1.myworkdayjobs.com/job/X_JR0283881",
            "source": "career-site",
            "description": "",
            "date_posted": None,
        },
        {
            "job_id": "career-intel-JR0284841",
            "title": "Director of Data Governance and Operations",
            "company": "Intel",
            "location": "3 Locations",
            "job_url": "https://intel.wd1.myworkdayjobs.com/job/X_JR0284841",
            "source": "career-site",
            "description": "",
            "date_posted": None,
        },
        {
            "job_id": "career-intel-JR0287952",
            "title": "Sales Application Engineer - Data Center",
            "company": "Intel",
            "location": "2 Locations",
            "job_url": "https://intel.wd1.myworkdayjobs.com/job/X_JR0287952",
            "source": "career-site",
            "description": "",
            "date_posted": None,
        },
    ]


def test_scrape_company_dedup_live(monkeypatch):
    fake_adapter = MagicMock()
    fake_adapter.scrape.return_value = _fake_adapter_jobs()
    monkeypatch.setattr(
        run_career_site_scrape, "get_adapter", lambda company: fake_adapter
    )
    cursor = FakeCursor(existing_ids={"career-intel-JR0283881"})
    monkeypatch.setattr(
        run_career_site_scrape,
        "get_db_connection",
        lambda: FakeConnection(cursor),
    )
    staged = {}

    def _fake_stage(conn, jobs, **kw):
        staged["jobs"] = jobs
        return {"saved": len(jobs), "skipped": 0, "updated": 0}

    monkeypatch.setattr(run_career_site_scrape, "stage_raw_jobs", _fake_stage)
    summary = run_career_site_scrape.scrape_company(
        _company(), ("data engineer", "data scientist"), limit=20, live=True,
        with_descriptions=False,
    )
    assert summary["fetched"] == 3
    # "Director of Data Governance and Operations" matches none of the
    # phrases, and the Sales Application Engineer matches none either —
    # only the scientist is a data role.
    assert summary["data_role"] == 1
    assert summary["skipped"] == 1  # JR0283881 already stored
    assert summary["new"] == 0  # ...and it was the only data-role job
    assert staged == {}


def test_scrape_company_stages_new(monkeypatch):
    fake_adapter = MagicMock()
    fake_adapter.scrape.return_value = _fake_adapter_jobs()
    monkeypatch.setattr(
        run_career_site_scrape, "get_adapter", lambda company: fake_adapter
    )
    cursor = FakeCursor(existing_ids=set())
    monkeypatch.setattr(
        run_career_site_scrape,
        "get_db_connection",
        lambda: FakeConnection(cursor),
    )
    staged = {}

    def _fake_stage(conn, jobs, **kw):
        staged["jobs"] = jobs
        return {"saved": len(jobs), "skipped": 0, "updated": 0}

    monkeypatch.setattr(run_career_site_scrape, "stage_raw_jobs", _fake_stage)
    summary = run_career_site_scrape.scrape_company(
        _company(), ("data engineer", "data scientist"), limit=20, live=True,
        with_descriptions=False,
    )
    assert summary["new"] == 1
    assert summary["skipped"] == 0
    assert [j["job_id"] for j in staged["jobs"]] == ["career-intel-JR0283881"]


def test_scrape_company_dry_run_writes_nothing(monkeypatch):
    fake_adapter = MagicMock()
    fake_adapter.scrape.return_value = _fake_adapter_jobs()
    monkeypatch.setattr(
        run_career_site_scrape, "get_adapter", lambda company: fake_adapter
    )
    monkeypatch.setattr(
        run_career_site_scrape,
        "get_db_connection",
        lambda: (_ for _ in ()).throw(AssertionError("dry-run must not touch the DB")),
    )
    summary = run_career_site_scrape.scrape_company(
        _company(), ("data engineer", "data scientist"), limit=20, live=False,
        with_descriptions=False,
    )
    assert summary["error"] is None
    assert summary["new"] == 1  # would-be new (not deduped in dry-run)


def test_scrape_company_failure_is_captured(monkeypatch):
    monkeypatch.setattr(
        run_career_site_scrape,
        "get_adapter",
        lambda company: (_ for _ in ()).throw(RuntimeError("ATS down")),
    )
    summary = run_career_site_scrape.scrape_company(
        _company(), ("data engineer",), limit=20, live=True
    )
    assert summary["error"] == "ATS down"
    assert summary["new"] == 0


def test_main_unknown_company(tmp_path):
    path = _write_config(
        tmp_path, "companies:\n  - {name: Intel, slug: intel, ats: workday}\n"
    )
    assert run_career_site_scrape.main(["--config", str(path), "--company", "Nope"]) == 2


def test_main_disabled_company(tmp_path):
    path = _write_config(
        tmp_path,
        "companies:\n  - {name: Starbucks, slug: sbux, ats: eightfold, enabled: false}\n",
    )
    assert run_career_site_scrape.main(["--config", str(path), "--company", "Starbucks"]) == 2


# --- stage_raw_jobs allow_provided_job_id -----------------------------------


def _career_job(**overrides):
    job = {
        "job_id": "career-intel-JR0283881",
        "title": "Data Scientist/Statistician",
        "company": "Intel",
        "location": "Phoenix, AZ",
        "job_url": "https://intel.wd1.myworkdayjobs.com/job/X_JR0283881",
        "source": "career-site",
        "description": "",
        "date_posted": None,
    }
    job.update(overrides)
    return job


def _insert_job_id(cursor):
    for sql, params in cursor.statements:
        if "INSERT INTO saved_jobs" in sql:
            return params[0]
    return None


def test_stage_honors_provided_job_id_when_allowed(monkeypatch):
    monkeypatch.setattr(
        "src.engine.pipeline_utils.find_duplicate",
        lambda conn, job_id, desc, title=None: None,
    )
    cursor = FakeCursor()
    stats = stage_raw_jobs(
        FakeConnection(cursor), [_career_job()], allow_provided_job_id=True
    )
    assert stats["saved"] == 1
    assert _insert_job_id(cursor) == "career-intel-JR0283881"


def test_stage_ignores_provided_job_id_by_default(monkeypatch):
    monkeypatch.setattr(
        "src.engine.pipeline_utils.find_duplicate",
        lambda conn, job_id, desc, title=None: None,
    )
    cursor = FakeCursor()
    stats = stage_raw_jobs(FakeConnection(cursor), [_career_job()])
    assert stats["saved"] == 1
    inserted = _insert_job_id(cursor)
    assert inserted != "career-intel-JR0283881"
    # slugify strips "/" (not a separator), so "Data Scientist/Statistician"
    # becomes "data-scientiststatistician".
    assert inserted.startswith("intel-data-scientiststatistician-")


# --- job-details fetch + description enrichment ---------------------------


def _intel_detail_text():
    """Real Intel JD text from the saved live fixture (no network)."""
    html = INTEL_JOB_DETAILS["jobPostingInfo"]["jobDescription"]
    return _html_to_text(html)


def _job_with_external_path():
    return {
        "job_id": "career-intel-JR0283881",
        "title": "Data Scientist/Statistician",
        "company": "Intel",
        "location": "2 Locations",
        "job_url": "https://intel.wd1.myworkdayjobs.com/job/US-Arizona-Phoenix/Data-Scientist-Statistician_JR0283881",
        "source": "career-site",
        "description": "",
        "date_posted": None,
        "metadata": {
            "req_id": "JR0283881",
            "external_path": "/job/US-Arizona-Phoenix/Data-Scientist-Statistician_JR0283881",
        },
    }


def test_html_to_text_strips_tags_and_nbsp():
    text = _html_to_text(
        "<h1>Job Details:</h1><p>Work with Python&nbsp;and SQL.</p>"
        "<ul><li>Build models</li><li>Ship them</li></ul>"
    )
    assert "<" not in text and ">" not in text
    assert "\xa0" not in text
    assert "Python and SQL" in text
    assert "Build models" in text
    assert _html_to_text("") == ""
    assert _html_to_text("   ") == ""


def test_workday_fetch_description(monkeypatch):
    # The fixture IS the real live response (saved 2026-12-02); the mock
    # only stands in for the network.
    monkeypatch.setattr(
        "src.ingestion.career_sites.base.time.sleep", lambda s: None
    )
    adapter = WorkdayAdapter(_company(rate_limit_seconds=0))
    adapter.session = MagicMock()
    adapter.session.get.return_value = _resp(200, INTEL_JOB_DETAILS)
    text = adapter.fetch_description(_job_with_external_path())
    assert len(text) > 1000  # real JD, not a placeholder
    assert "<" not in text and ">" not in text
    assert "statistics" in text.lower()
    assert "Python" in text
    url = adapter.session.get.call_args.args[0]
    assert url == (
        "https://intel.wd1.myworkdayjobs.com/wday/cxs/intel/External"
        "/job/US-Arizona-Phoenix/Data-Scientist-Statistician_JR0283881"
    )


def test_workday_fetch_description_empty_on_http_error(monkeypatch):
    monkeypatch.setattr(
        "src.ingestion.career_sites.base.time.sleep", lambda s: None
    )
    adapter = WorkdayAdapter(_company(rate_limit_seconds=0))
    adapter.session = MagicMock()
    error = _resp(404, {"errorCode": "S21"})
    error.raise_for_status.side_effect = RuntimeError("404 Client Error")
    adapter.session.get.return_value = error
    # Fail-open: "" (never raises) — the row stages with a placeholder.
    assert adapter.fetch_description(_job_with_external_path()) == ""


def test_workday_fetch_description_no_external_path():
    adapter = WorkdayAdapter(_company())
    job = _job_with_external_path()
    job["metadata"] = {"req_id": "JR0283881"}
    assert adapter.fetch_description(job) == ""


def test_workday_fetch_description_empty_job_description(monkeypatch):
    monkeypatch.setattr(
        "src.ingestion.career_sites.base.time.sleep", lambda s: None
    )
    adapter = WorkdayAdapter(_company(rate_limit_seconds=0))
    adapter.session = MagicMock()
    adapter.session.get.return_value = _resp(
        200, {"jobPostingInfo": {"id": "x", "jobDescription": ""}}
    )
    assert adapter.fetch_description(_job_with_external_path()) == ""


def test_enrich_descriptions_real_jd_extracts_skills(monkeypatch):
    # Real JD text + real extractor: proves the wiring end to end.
    text = _intel_detail_text()
    assert len(text) > 1000
    fake_adapter = MagicMock()
    fake_adapter.fetch_description.return_value = text
    job = _job_with_external_path()
    counts = run_career_site_scrape.enrich_descriptions(fake_adapter, [job])
    assert counts == {"described": 1, "failed": 0}
    assert job["description"] == text
    skills = job["metadata"]["jd_skill_ids"]
    assert isinstance(skills, list) and skills
    assert "python" in skills
    assert "sql" in skills


def test_enrich_descriptions_fail_open_per_job():
    fake_adapter = MagicMock()
    fake_adapter.fetch_description.side_effect = [
        RuntimeError("ATS down"),
        "x" * 200,  # real enough for _is_real_description (>= 150 chars)
    ]
    jobs = [_job_with_external_path(), _job_with_external_path()]
    jobs[1]["job_id"] = "career-intel-JR0284841"
    counts = run_career_site_scrape.enrich_descriptions(fake_adapter, jobs)
    assert counts == {"described": 1, "failed": 1}
    # Failed job: never dropped, keeps placeholder-bound state.
    assert jobs[0]["description"] == ""
    assert jobs[0]["metadata"]["jd_skill_ids"] == []
    # Other job: enriched normally.
    assert jobs[1]["description"] == "x" * 200
    assert jobs[1]["metadata"]["jd_skill_ids"] == []  # "xxx..." has no skills


def test_enrich_descriptions_short_text_is_not_real():
    fake_adapter = MagicMock()
    fake_adapter.fetch_description.return_value = "Too short"
    job = _job_with_external_path()
    counts = run_career_site_scrape.enrich_descriptions(fake_adapter, [job])
    assert counts == {"described": 0, "failed": 1}
    assert job["description"] == ""
    assert job["metadata"]["jd_skill_ids"] == []


def test_scrape_company_no_descriptions_skips_fetch(monkeypatch):
    fake_adapter = MagicMock()
    fake_adapter.scrape.return_value = _fake_adapter_jobs()
    monkeypatch.setattr(
        run_career_site_scrape, "get_adapter", lambda company: fake_adapter
    )
    summary = run_career_site_scrape.scrape_company(
        _company(), ("data engineer", "data scientist"), limit=20, live=False,
        with_descriptions=False,
    )
    assert summary["error"] is None
    assert summary["descriptions"] == 0
    assert summary["desc_failed"] == 0
    fake_adapter.fetch_description.assert_not_called()


def test_scrape_company_with_descriptions_stages_skills(monkeypatch):
    fake_adapter = MagicMock()
    fake_adapter.scrape.return_value = _fake_adapter_jobs()
    fake_adapter.fetch_description.return_value = _intel_detail_text()
    monkeypatch.setattr(
        run_career_site_scrape, "get_adapter", lambda company: fake_adapter
    )
    cursor = FakeCursor(existing_ids=set())
    monkeypatch.setattr(
        run_career_site_scrape,
        "get_db_connection",
        lambda: FakeConnection(cursor),
    )
    staged = {}

    def _fake_stage(conn, jobs, **kw):
        staged["jobs"] = jobs
        return {"saved": len(jobs), "skipped": 0, "updated": 0}

    monkeypatch.setattr(run_career_site_scrape, "stage_raw_jobs", _fake_stage)
    summary = run_career_site_scrape.scrape_company(
        _company(), ("data engineer", "data scientist"), limit=20, live=True,
        with_descriptions=True,
    )
    assert summary["new"] == 1
    assert summary["descriptions"] == 1
    assert summary["desc_failed"] == 0
    job = staged["jobs"][0]
    assert len(job["description"]) > 1000
    assert "python" in job["metadata"]["jd_skill_ids"]
    assert fake_adapter.fetch_description.call_count == 1  # only data-role jobs


def test_main_no_descriptions_flag(tmp_path, monkeypatch, capsys):
    path = _write_config(
        tmp_path,
        "title_match: ['data scientist']\n"
        "companies:\n"
        "  - {name: Intel, slug: intel, ats: workday}\n",
    )
    fake_adapter = MagicMock()
    fake_adapter.scrape.return_value = _fake_adapter_jobs()
    monkeypatch.setattr(
        run_career_site_scrape, "get_adapter", lambda company: fake_adapter
    )
    rc = run_career_site_scrape.main(
        ["--config", str(path), "--dry-run", "--no-descriptions"]
    )
    assert rc == 0
    fake_adapter.fetch_description.assert_not_called()
    assert "descriptions 0" in capsys.readouterr().out


def test_workday_transient_read_error_retries(monkeypatch):
    # IncompleteRead on a truncated chunked body (seen live on Workday
    # job-details through the egress proxy) must retry, not fail.
    import requests

    monkeypatch.setattr(
        "src.ingestion.career_sites.base.time.sleep", lambda s: None
    )
    adapter = WorkdayAdapter(_company(rate_limit_seconds=0))
    adapter.session = MagicMock()
    broken = _resp(200, INTEL_JOB_DETAILS)
    broken.json.side_effect = requests.exceptions.ChunkedEncodingError(
        "Connection broken: IncompleteRead(6667 bytes read)"
    )
    good = _resp(200, INTEL_JOB_DETAILS)
    adapter.session.get.side_effect = [broken, good]
    text = adapter.fetch_description(_job_with_external_path())
    assert len(text) > 1000
    assert adapter.session.get.call_count == 2


def test_workday_transient_error_gives_up(monkeypatch):
    import requests

    monkeypatch.setattr(
        "src.ingestion.career_sites.base.time.sleep", lambda s: None
    )
    adapter = WorkdayAdapter(_company(rate_limit_seconds=0))
    adapter.session = MagicMock()
    adapter.session.get.side_effect = requests.exceptions.ConnectionError(
        "Connection reset"
    )
    # Fail-open at the fetch_description level: "" after retries exhausted.
    assert adapter.fetch_description(_job_with_external_path()) == ""
    assert adapter.session.get.call_count == 6  # initial + 5 retries


# --- Eightfold parsing / normalization -----------------------------------

# Real Eightfold PCSX search response, fetched live 2026-12-02
# (Starbucks "Data Engineer"): 28 hits, 10 positions on the page.
# The fixture's first position is a Nashville Data Engineer Lead.


def _starbucks_company(**overrides):
    base = {
        "name": "Starbucks",
        "slug": "starbucks",
        "ats": "eightfold",
        "enabled": True,
        "search_text": "Data Engineer",
        "rate_limit_seconds": 5,
        "params": {"tenant": "starbucks", "domain": "starbucks.com"},
    }
    base.update(overrides)
    return CompanyConfig(**base)


def _starbucks_job():
    """A normalized Starbucks job, as adapter.normalize would produce
    it for the Seattle Sr DE (position 481079590281)."""
    return {
        "job_id": "career-starbucks-481079590281",
        "title": "data engineer sr- ST; Seattle, WA",
        "company": "Starbucks",
        "location": "Seattle, WA, US",
        "job_url": "https://starbucks.eightfold.ai/careers/job/481079590281",
        "source": "career-site",
        "description": "",
        "date_posted": "2026-11-16",
        "metadata": {
            "req_id": "481079590281",
            "position_id": "481079590281",
        },
    }


def _starbucks_page_2():
    """A second search page: 10 more positions, same count (28)."""
    positions = []
    for i, pos in enumerate(STARBUCKS_SEARCH["data"]["positions"]):
        clone = dict(pos)
        clone["id"] = 481080971200 + i
        clone["name"] = f"data engineer {i} - test"
        positions.append(clone)
    return {"data": {"count": 28, "positions": positions}}


def test_get_adapter_eightfold():
    adapter = get_adapter(_starbucks_company())
    assert isinstance(adapter, EightfoldAdapter)


def test_eightfold_adapter_missing_params():
    with pytest.raises(ValueError, match="missing required params"):
        EightfoldAdapter(_starbucks_company(params={"tenant": "starbucks"}))
    with pytest.raises(ValueError, match="missing required params"):
        EightfoldAdapter(_starbucks_company(params={"domain": "starbucks.com"}))


def test_eightfold_fetch_paginates(monkeypatch):
    monkeypatch.setattr(
        "src.ingestion.career_sites.base.time.sleep", lambda s: None
    )
    adapter = EightfoldAdapter(_starbucks_company(rate_limit_seconds=0))
    adapter.session = MagicMock()
    adapter.session.get.side_effect = [
        _resp(200, STARBUCKS_SEARCH),
        _resp(200, _starbucks_page_2()),
    ]
    raw = adapter.fetch("Data Engineer", limit=20)
    assert len(raw) == 20
    assert raw[0]["id"] == 481080971197
    assert raw[10]["id"] == 481080971200
    calls = adapter.session.get.call_args_list
    assert len(calls) == 2
    assert calls[0].args[0].endswith("/api/pcsx/search")
    assert calls[0].kwargs["params"] == {
        "domain": "starbucks.com",
        "query": "Data Engineer",
        "start": 0,
    }
    # Page size is a hard 10: the second page starts at 10.
    assert calls[1].kwargs["params"]["start"] == 10
    assert calls[1].kwargs["params"]["domain"] == "starbucks.com"


def test_eightfold_fetch_stops_at_limit(monkeypatch):
    # limit 5 < the 10 positions on page 1: one request, 5 returned.
    monkeypatch.setattr(
        "src.ingestion.career_sites.base.time.sleep", lambda s: None
    )
    adapter = EightfoldAdapter(_starbucks_company(rate_limit_seconds=0))
    adapter.session = MagicMock()
    adapter.session.get.return_value = _resp(200, STARBUCKS_SEARCH)
    raw = adapter.fetch("Data Engineer", limit=5)
    assert len(raw) == 5
    assert adapter.session.get.call_count == 1


def test_eightfold_normalize_search_position():
    adapter = EightfoldAdapter(_starbucks_company())
    position = STARBUCKS_SEARCH["data"]["positions"][0]
    job = adapter.normalize(position)
    assert job["job_id"] == "career-starbucks-481080971197"
    assert job["title"] == "data engineer lead - Nashville"
    assert job["company"] == "Starbucks"
    assert job["location"] == "1101 Church ST, Nashville, Tennessee, United States"
    assert job["job_url"] == (
        "https://starbucks.eightfold.ai/careers/job/481080971197"
    )
    assert job["source"] == "career-site"
    # postedTs 1790208012 = 2026-09-24 UTC.
    assert job["date_posted"] == "2026-09-24"
    assert job["metadata"]["req_id"] == "481080971197"
    assert job["metadata"]["position_id"] == "481080971197"
    assert job["metadata"]["display_job_id"] == "260079204"
    assert job["metadata"]["department"] == "Engineering"
    assert job["metadata"]["work_location_option"] == "onsite"


def test_eightfold_normalize_location_fallback():
    adapter = EightfoldAdapter(_starbucks_company())
    position = dict(STARBUCKS_SEARCH["data"]["positions"][0])
    position["locations"] = []
    job = adapter.normalize(position)
    assert job["location"] == "Nashville, TN, US"
    position["standardizedLocations"] = []
    job = adapter.normalize(position)
    assert job["location"] == "United States"


def test_eightfold_normalize_missing_id():
    adapter = EightfoldAdapter(_starbucks_company())
    with pytest.raises(ValueError, match="no id"):
        adapter.normalize({"name": "data engineer", "locations": []})


def test_posted_date_from_ts():
    # postedTs 1794846954 = 2026-11-16 UTC (the Seattle Sr DE details).
    assert _posted_date({"postedTs": 1794846954}) == "2026-11-16"
    # Falls back to creationTs when postedTs is absent.
    assert _posted_date({"creationTs": 1790200880}) == "2026-09-23"
    assert _posted_date({}) is None
    assert _posted_date({"postedTs": "not-a-timestamp"}) is None


def test_eightfold_fetch_description(monkeypatch):
    # The fixture IS the real live response (saved 2026-12-02); the mock
    # only stands in for the network.
    monkeypatch.setattr(
        "src.ingestion.career_sites.base.time.sleep", lambda s: None
    )
    adapter = EightfoldAdapter(_starbucks_company(rate_limit_seconds=0))
    adapter.session = MagicMock()
    adapter.session.get.return_value = _resp(200, STARBUCKS_JOB_DETAILS)
    text = adapter.fetch_description(_starbucks_job())
    assert len(text) > 1000  # real JD, not a placeholder
    assert "<" not in text and ">" not in text
    assert "Starbucks" in text
    assert "data engineer" in text.lower()
    assert "SQL" in text
    url = adapter.session.get.call_args.args[0]
    assert url == "https://starbucks.eightfold.ai/api/pcsx/position_details"
    params = adapter.session.get.call_args.kwargs["params"]
    assert params == {"domain": "starbucks.com", "position_id": "481079590281"}


def test_eightfold_fetch_description_empty_on_http_error(monkeypatch):
    monkeypatch.setattr(
        "src.ingestion.career_sites.base.time.sleep", lambda s: None
    )
    adapter = EightfoldAdapter(_starbucks_company(rate_limit_seconds=0))
    adapter.session = MagicMock()
    error = _resp(404, {"status": 404, "error": "not found"})
    error.raise_for_status.side_effect = RuntimeError("404 Client Error")
    adapter.session.get.return_value = error
    # Fail-open: "" (never raises) — the row stages with a placeholder.
    assert adapter.fetch_description(_starbucks_job()) == ""


def test_eightfold_fetch_description_no_position_id():
    adapter = EightfoldAdapter(_starbucks_company())
    job = _starbucks_job()
    job["metadata"] = {"req_id": "481079590281"}
    assert adapter.fetch_description(job) == ""


def test_eightfold_fetch_description_empty_job_description(monkeypatch):
    monkeypatch.setattr(
        "src.ingestion.career_sites.base.time.sleep", lambda s: None
    )
    adapter = EightfoldAdapter(_starbucks_company(rate_limit_seconds=0))
    adapter.session = MagicMock()
    adapter.session.get.return_value = _resp(
        200, {"data": {"id": "481079590281", "jobDescription": ""}}
    )
    assert adapter.fetch_description(_starbucks_job()) == ""


def test_eightfold_429_then_success(monkeypatch):
    sleeps = []
    monkeypatch.setattr(
        "src.ingestion.career_sites.base.time.sleep", lambda s: sleeps.append(s)
    )
    adapter = EightfoldAdapter(_starbucks_company(rate_limit_seconds=5))
    adapter.session = MagicMock()
    adapter.session.get.side_effect = [
        _resp(429, headers={}),
        _resp(429, headers={"Retry-After": "7"}),
        # count=1 so the single position completes the run.
        _resp(
            200,
            {"data": {"count": 1, "positions": [STARBUCKS_SEARCH["data"]["positions"][0]]}},
        ),
    ]
    raw = adapter.fetch("Data Engineer", limit=20)
    assert len(raw) == 1
    assert adapter.session.get.call_count == 3
    assert max(sleeps) >= 7
    assert 7.0 in sleeps  # Retry-After honored


def test_eightfold_429_gives_up(monkeypatch):
    monkeypatch.setattr(
        "src.ingestion.career_sites.base.time.sleep", lambda s: None
    )
    adapter = EightfoldAdapter(_starbucks_company(rate_limit_seconds=0))
    adapter.session = MagicMock()
    adapter.session.get.return_value = _resp(429, headers={})
    with pytest.raises(RuntimeError, match="Still rate-limited"):
        adapter.fetch("Data Engineer", limit=20)
    assert adapter.session.get.call_count == 6  # initial + 5 retries


def test_config_starbucks_enabled_live():
    # The real repo config: Starbucks must be enabled on the Eightfold
    # adapter (this is the flip this branch makes — it must not regress).
    config_path = (
        Path(__file__).resolve().parents[1] / "config" / "career_sites.yaml"
    )
    config = load_career_sites_config(config_path)
    starbucks = [c for c in config.companies if c.slug == "starbucks"]
    assert len(starbucks) == 1
    company = starbucks[0]
    assert company.enabled is True
    assert company.ats == "eightfold"
    assert company.params["tenant"] == "starbucks"
    assert company.params["domain"] == "starbucks.com"
    # And the adapter must actually resolve for it.
    assert isinstance(get_adapter(company), EightfoldAdapter)


def test_config_nea_enabled_live():
    # The real repo config: NEA must be enabled on the Workday adapter
    # with the verified tenant/host/site. NEA's wd1 tenant fingerprints
    # the HTTP client like Intel's (plain requests 429'd 6 of 13 runs
    # Dec 15-27; verified 2026-12-27 plain 429 vs curl_cffi 200), so
    # use_curl is on. Search widened to "Engineer" 2026-12-27.
    config_path = (
        Path(__file__).resolve().parents[1] / "config" / "career_sites.yaml"
    )
    config = load_career_sites_config(config_path)
    nea = [c for c in config.companies if c.slug == "nea"]
    assert len(nea) == 1
    company = nea[0]
    assert company.enabled is True
    assert company.ats == "workday"
    assert company.search_text == "Engineer"
    assert company.params["tenant"] == "nea"
    assert company.params["host"] == "wd1"
    assert company.params["site"] == "ExternalCareers"
    assert company.params.get("use_curl") is True
    assert company.rate_limit_seconds == 10
    # And the adapter must actually resolve for it.
    adapter = get_adapter(company)
    assert isinstance(adapter, WorkdayAdapter)
    assert adapter.use_curl is True


def test_main_scrapes_inside_scraper_proxy(monkeypatch):
    """main() routes every company's scrape through maybe_scraper_proxy.

    Regression test for the Intel 429s (Dec 2026): the career-site runner
    never entered the proxy context, so its traffic went direct from the
    VM's Oracle IP while the old JobSpy path used the residential proxy.
    """
    from types import SimpleNamespace

    entered = []

    class _RecordingProxy:
        def __enter__(self):
            entered.append(True)
            return self

        def __exit__(self, *exc):
            return False

    monkeypatch.setattr(
        run_career_site_scrape, "maybe_scraper_proxy",
        lambda: _RecordingProxy(),
    )
    config = SimpleNamespace(
        companies=[
            _company(),
            _company(name="Capital One", slug="capital-one"),
        ],
        title_match=("data engineer",),
    )
    monkeypatch.setattr(
        run_career_site_scrape,
        "load_career_sites_config",
        lambda path: config,
    )
    called = []

    def _fake_scrape(company, title_match, limit, live, with_descriptions):
        called.append(company.slug)
        return {
            "company": company.name,
            "fetched": 1,
            "data_role": 1,
            "new": 1,
            "skipped": 0,
            "descriptions": 1,
            "desc_failed": 0,
            "error": None,
        }

    monkeypatch.setattr(run_career_site_scrape, "scrape_company", _fake_scrape)
    assert run_career_site_scrape.main(["--dry-run"]) == 0
    assert called == ["intel", "capital-one"]
    assert entered == [True, True]  # once per company, around the scrape

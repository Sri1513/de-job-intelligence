# tests/test_career_sites.py
"""Unit tests for the config-driven career-site scraper.

Covers: config loading (valid + invalid), Workday response parsing and
normalization (fixture = the real Intel CXS response shape, verified
2026-12-01), job_id uniqueness, posted-date parsing, runner dedup,
rate-limit backoff, and the stage_raw_jobs allow_provided_job_id flag.
No live network, no live DB: HTTP is mocked, the DB is a FakeCursor.
"""
import sys
from datetime import date, timedelta
from pathlib import Path
from unittest.mock import MagicMock

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))

import run_career_site_scrape  # noqa: E402

from src.engine.pipeline_utils import stage_raw_jobs  # noqa: E402
from src.ingestion.career_sites import (  # noqa: E402
    CompanyConfig,
    get_adapter,
    load_career_sites_config,
)
from src.ingestion.career_sites.base import career_job_id  # noqa: E402
from src.ingestion.career_sites.workday import (  # noqa: E402
    WorkdayAdapter,
    _parse_posted_on,
    _req_id_from_path,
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
        "/job/US-Arizona-Phoenix/Data-Scientist-Statistician_JR0283881"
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
        _company(), ("data engineer", "data scientist"), limit=20, live=True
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
        _company(), ("data engineer", "data scientist"), limit=20, live=True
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
        _company(), ("data engineer", "data scientist"), limit=20, live=False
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

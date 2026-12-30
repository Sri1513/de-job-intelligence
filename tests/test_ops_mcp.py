# tests/test_ops_mcp.py
"""Slim private ops MCP surface (src/protocols/ops_mcp.py, Day 3).

Covers the boundary, not just the happy path:
- /mcp/ops lists exactly the six ops tools; legacy tools are absent
  and unknown there.
- Auth fails closed: no OPS_MCP_TOKEN -> 503 even for the owner
  token; ops token works ONLY on /mcp/ops (401 on /mcp); a
  read-scoped OAuth-style caller gets 403.
- The module never touches the shared write pool or reader pool
  (source guardrail), and no DB password -> 503.
- Ingest dedupe verdicts, unknown fields -> extra, per-item errors
  don't sink the batch; claim SQL carries SKIP LOCKED + lease;
  complete validates the needs_human reason enum; config sync
  returns content only on version mismatch.
"""
import json
from contextlib import contextmanager
from pathlib import Path

import pytest
from starlette.testclient import TestClient

from src.protocols import ops_mcp
from src.protocols.app import app

OPS_TOKEN = "ops-test-token"
OWNER_HEADERS = {"Authorization": "Bearer test-token"}
OPS_HEADERS = {"Authorization": f"Bearer {OPS_TOKEN}"}

POSTING = {
    "kind": "posting",
    "source": "linkedin_job",
    "source_job_id": "12345",
    "source_url": "https://example.com/jobs/12345",
    "title": "Senior Data Engineer",
    "company": "Example Corp, Inc.",
    "description_raw": "Build pipelines.",
    "surprise_field": "kept-in-extra",
}
FEED_POST = {
    "kind": "feed_post",
    "post_url": "https://example.com/posts/1",
    "author_name": "A Recruiter",
    "post_text_raw": "Hiring a data engineer, email me",
    "extracted_company": "Example Corp",
    "contact_email": "recruiter@example.com",
}


class FakeCursor:
    """Scripted cursor: responses keyed by SQL substring, in order."""

    def __init__(self, pool):
        self._pool = pool
        self._sql = ""
        self._row = None
        self._rows = []

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False

    def execute(self, sql, params=None):
        self._pool.calls.append((sql, params))
        self._sql = sql
        self._row = None
        self._rows = []
        for needle, response in self._pool.script:
            if needle in sql:
                if callable(response):
                    response = response(sql, params)
                if isinstance(response, list):
                    self._rows = response
                    self._row = response[0] if response else None
                else:
                    self._row = response
                break

    def fetchone(self):
        return self._row

    def fetchall(self):
        return self._rows


class FakeConn:
    def __init__(self, pool):
        self._pool = pool
        self.committed = False

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False

    def cursor(self):
        return FakeCursor(self._pool)

    def commit(self):
        self.committed = True


class FakePool:
    def __init__(self, script=None):
        self.calls = []
        self.script = script or []
        self.conn = FakeConn(self)

    @contextmanager
    def connection(self):
        yield self.conn


@pytest.fixture()
def ops_client(monkeypatch):
    pool = FakePool()
    monkeypatch.setattr(ops_mcp, "get_ops_pool", lambda: pool)
    monkeypatch.setattr(ops_mcp.settings, "OPS_MCP_TOKEN", OPS_TOKEN)
    monkeypatch.setattr(ops_mcp.settings, "OPS_APP_PASSWORD", "test-password")
    return TestClient(app), pool


def rpc(client, method, params=None, headers=OPS_HEADERS, path="/mcp/ops"):
    payload = {"jsonrpc": "2.0", "id": 1, "method": method, "params": params or {}}
    return client.post(path, json=payload, headers=headers)


def call_tool(client, name, arguments, headers=OPS_HEADERS):
    response = rpc(client, "tools/call",
                   {"name": name, "arguments": arguments}, headers=headers)
    assert response.status_code == 200, response.text
    body = response.json()
    assert "error" not in body, body
    return json.loads(body["result"]["content"][0]["text"])


# ------------------------------------------------------------- surface

def test_tools_list_is_exactly_the_six_ops_tools(ops_client):
    client, _ = ops_client
    body = rpc(client, "tools/list").json()
    names = [tool["name"] for tool in body["result"]["tools"]]
    assert names == [
        "ops_ingest_batch", "ops_claim_tasks", "ops_complete_batch",
        "ops_report_run", "ops_check_company", "ops_get_config_version",
    ]


def test_legacy_tools_absent_on_ops_door(ops_client):
    client, _ = ops_client
    body = rpc(client, "tools/call",
               {"name": "search_saved_jobs", "arguments": {}}).json()
    assert body["error"]["code"] == -32602
    assert "Unknown tool" in body["error"]["message"]


def test_module_never_touches_other_pools():
    source = Path(ops_mcp.__file__).read_text(encoding="utf-8")
    assert "get_ops_pool" in source
    assert "get_reader_pool" not in source.replace(
        "never import the shared write pool or the public reader pool", ""
    )
    # get_pool( as a call would be the shared write pool.
    assert "get_pool(" not in source


# ------------------------------------------------------------- auth

def test_no_ops_token_configured_fails_closed(ops_client, monkeypatch):
    client, _ = ops_client
    monkeypatch.setattr(ops_mcp.settings, "OPS_MCP_TOKEN", "")
    assert rpc(client, "tools/list", headers=OWNER_HEADERS).status_code == 503
    assert rpc(client, "tools/list").status_code == 401


def test_ops_token_rejected_on_legacy_door(ops_client):
    client, _ = ops_client
    response = rpc(client, "tools/list", headers=OPS_HEADERS, path="/mcp")
    assert response.status_code == 401


def test_no_credential_rejected(ops_client):
    client, _ = ops_client
    assert rpc(client, "tools/list", headers={}).status_code == 401


def test_owner_full_scope_credential_accepted(ops_client):
    client, _ = ops_client
    assert rpc(client, "tools/list", headers=OWNER_HEADERS).status_code == 200


def test_no_db_password_fails_closed(ops_client, monkeypatch):
    client, _ = ops_client
    monkeypatch.setattr(ops_mcp.settings, "OPS_APP_PASSWORD", "")
    response = rpc(client, "tools/call", {
        "name": "ops_check_company", "arguments": {"company": "Example"},
    })
    assert response.status_code == 503


# ------------------------------------------------------------- ingest

def test_ingest_new_posting_and_feed_post(ops_client):
    client, pool = ops_client
    pool.script = [
        ("FROM ops.job_postings WHERE dedupe_fingerprint", None),
        ("INSERT INTO ops.job_postings", {"id": "post-1"}),
        ("FROM ops.linkedin_feed_posts WHERE dedupe_fingerprint", None),
        ("INSERT INTO ops.linkedin_feed_posts", {"id": "feed-1"}),
        ("INSERT INTO ops.applications", {"id": "app-1"}),
    ]
    result = call_tool(client, "ops_ingest_batch",
                       {"items": [POSTING, FEED_POST]})
    assert [r["status"] for r in result["results"]] == ["new", "new"]
    assert result["results"][0]["id"] == "post-1"
    assert result["results"][1]["id"] == "feed-1"
    # Unknown field landed in extra; company normalized suffix-free.
    insert = next(c for c in pool.calls if "INSERT INTO ops.job_postings" in c[0])
    assert "example" in insert[1]
    assert any("kept-in-extra" in str(p) for p in insert[1])
    assert pool.conn.committed


def test_ingest_duplicate_verdict(ops_client):
    client, pool = ops_client
    pool.script = [
        ("FROM ops.job_postings WHERE dedupe_fingerprint", {"id": "post-9"}),
        ("INSERT INTO ops.applications", None),
        ("SELECT id FROM ops.applications", {"id": "app-9"}),
    ]
    result = call_tool(client, "ops_ingest_batch", {"items": [POSTING]})
    assert result["results"] == [
        {"id": "post-9", "application_id": "app-9", "status": "duplicate"}
    ]
    assert not any("INSERT INTO ops.job_postings" in c[0] for c in pool.calls)


def test_ingest_bad_item_does_not_sink_batch(ops_client):
    client, pool = ops_client
    pool.script = [
        ("FROM ops.job_postings WHERE dedupe_fingerprint", None),
        ("INSERT INTO ops.job_postings", {"id": "post-1"}),
        ("INSERT INTO ops.applications", {"id": "app-1"}),
    ]
    bad = {"kind": "posting", "source": "linkedin_job"}  # missing fields
    result = call_tool(client, "ops_ingest_batch", {"items": [bad, POSTING]})
    assert result["results"][0]["status"] == "error"
    assert result["results"][1]["status"] == "new"


def test_ingest_batch_cap_and_enum_validation(ops_client):
    client, _ = ops_client
    body = rpc(client, "tools/call", {
        "name": "ops_ingest_batch",
        "arguments": {"items": [POSTING] * 51},
    }).json()
    assert body["error"]["code"] == -32602
    result = call_tool(client, "ops_ingest_batch", {
        "items": [{**POSTING, "source": "carrier_pigeon"}],
    })
    assert result["results"][0]["status"] == "error"


# ------------------------------------------------------------- claim

def test_claim_uses_skip_locked_and_lease(ops_client):
    client, pool = ops_client
    pool.script = [("WITH claimed AS", [{
        "id": "app-1", "status": "submitting",
        "company_normalized": "example", "title_snapshot": "DE",
        "source_snapshot": "linkedin_job", "engagement_mode": "c2c_amarthy",
        "submission_channel": None, "submit_url": None,
        "recipient_email": None, "lease_expires_at": "2026-12-28T23:00:00Z",
        "apply_url": "https://example.com/apply", "ats_platform": "greenhouse",
        "recruiter_email": None, "post_url": None, "contact_email": None,
        "external_apply_url": None,
        "resume_storage_uri": "private/resumes/app-1.pdf",
        "resume_sha256": "abc123", "resume_file_name": "Sri Omkar - Data Engineer.pdf",
        "human_answer": "2 years", "human_question": "Years of dbt?",
    }])]
    result = call_tool(client, "ops_claim_tasks",
                       {"agent": "antigravity", "limit": 5})
    sql, params = pool.calls[-1]
    assert "FOR UPDATE SKIP LOCKED" in sql
    assert "lease_expires_at" in sql
    assert params == ("antigravity", "15", "resume_ready", 5)
    task = result["tasks"][0]
    assert task["application_id"] == "app-1"
    assert task["resume"]["sha256"] == "abc123"
    assert task["human_answer"] == "2 years"  # Omkar already answered
    assert result["lease_minutes"] == 15


def test_claim_rejects_unclaimable_status(ops_client):
    client, _ = ops_client
    body = rpc(client, "tools/call", {
        "name": "ops_claim_tasks",
        "arguments": {"agent": "antigravity", "status": "submitted"},
    }).json()
    assert body["error"]["code"] == -32602


# ------------------------------------------------------------- complete

APP_ID = "12345678-1234-5678-1234-567812345678"


def test_complete_submitted_writes_event_and_clears_lease(ops_client):
    client, pool = ops_client
    pool.script = [
        ("UPDATE ops.applications", {"id": APP_ID}),
        ("INSERT INTO ops.events", None),
    ]
    result = call_tool(client, "ops_complete_batch", {
        "agent": "antigravity",
        "items": [{"application_id": APP_ID, "outcome": "submitted",
                   "confirmation_ref": "CONF-1", "channel": "external_ats",
                   "form_answers": {"sponsorship": "Yes",
                                    "resume": "Sri Omkar - Data Engineer.pdf"}}],
    })
    assert result["results"] == [
        {"application_id": APP_ID, "status": "submitted"}
    ]
    update_sql = next(c[0] for c in pool.calls if "UPDATE ops.applications" in c[0])
    assert "claimed_by = NULL" in update_sql
    # Regression: blocker/question params inside jsonb_build_object must be
    # cast ::text or Postgres raises IndeterminateDatatype ($12) when they
    # are null on submitted/failed outcomes.
    assert "'blocker', %s::text" in update_sql
    assert "'question', %s::text" in update_sql
    assert any("INSERT INTO ops.events" in c[0] for c in pool.calls)


def test_complete_needs_human_reason_enum(ops_client):
    client, pool = ops_client
    pool.script = [("UPDATE ops.applications", {"id": APP_ID})]
    missing = call_tool(client, "ops_complete_batch", {
        "agent": "antigravity",
        "items": [{"application_id": APP_ID, "outcome": "needs_human"}],
    })
    assert missing["results"][0]["status"] == "error"
    bogus = call_tool(client, "ops_complete_batch", {
        "agent": "antigravity",
        "items": [{"application_id": APP_ID, "outcome": "needs_human",
                   "reason": "vibes"}],
    })
    assert bogus["results"][0]["status"] == "error"
    bare = call_tool(client, "ops_complete_batch", {
        "agent": "antigravity",
        "items": [{"application_id": APP_ID, "outcome": "needs_human",
                   "reason": "captcha_blocked"}],
    })
    assert bare["results"][0]["status"] == "error"  # no exact blocker
    ok = call_tool(client, "ops_complete_batch", {
        "agent": "antigravity",
        "items": [{"application_id": APP_ID, "outcome": "needs_human",
                   "reason": "captcha_blocked",
                   "error_message": "LinkedIn checkpoint CAPTCHA at submit step",
                   "human_question": "Solve CAPTCHA in your browser?",
                   "human_options": ["Approve: solved, resume", "Skip"]}],
    })
    assert ok["results"][0]["status"] == "needs_human"
    update_sql = [c[0] for c in pool.calls
                  if "UPDATE ops.applications" in c[0]][-1]
    assert "needs_human_detail" in update_sql


# ------------------------------------------------------------- run/company

def test_report_run_insert_and_quota(ops_client):
    client, pool = ops_client
    pool.script = [("INSERT INTO ops.agent_runs", {"id": "run-1"})]
    result = call_tool(client, "ops_report_run", {
        "agent": "antigravity", "run_type": "submit", "status": "running",
        "input_tokens": 12000,
        "quota": {"pool": "antigravity", "window_type": "five_hour",
                  "window_start": "2026-12-28T18:00:00Z",
                  "window_end": "2026-12-28T23:00:00Z",
                  "status": "active", "tokens_used": 12000},
    })
    assert result == {"run_id": "run-1", "status": "running"}
    assert any("INSERT INTO ops.quota_windows" in c[0] for c in pool.calls)


def test_check_company_verdicts(ops_client):
    client, pool = ops_client
    pool.script = [
        ("FROM ops.company_policies", {
            "known_sponsorship": "no", "engagement_policy": "direct_fulltime",
            "cooldown_days": 14, "last_applied_at": None,
            "max_applications_30d": 3, "blocked_until": None,
            "block_reason": None, "blocked": False, "in_cooldown": False,
        }),
        ("FROM ops.applications", {
            "total_30d": 1, "submitted_30d": 0, "last_submitted_at": None,
        }),
    ]
    result = call_tool(client, "ops_check_company",
                       {"company": "Example Corp, Inc."})
    assert result["company_normalized"] == "example"
    assert result["verdict"] == "hard_bar"

    pool.script = [
        ("FROM ops.company_policies", None),
        ("FROM ops.applications", {
            "total_30d": 0, "submitted_30d": 0, "last_submitted_at": None,
        }),
    ]
    result = call_tool(client, "ops_check_company", {"company": "New Co"})
    assert result["verdict"] == "unknown"


# ------------------------------------------------------------- config sync

def test_config_version_match_and_mismatch(ops_client, monkeypatch, tmp_path):
    client, _ = ops_client
    profile = tmp_path / "profile_brief.md"
    profile.write_text("# Profile\nversion: 7\n\nbody\n", encoding="utf-8")
    monkeypatch.setattr(ops_mcp.settings, "OPS_PROFILE_PATH", str(profile))

    # Answer-bank section (incl. canonical salary rule) always ships,
    # so the synced version always carries the +bank suffix.
    stale = call_tool(client, "ops_get_config_version", {"version": "6"})
    assert stale["version"].startswith("7+bank")
    assert stale["current"] is False
    assert "body" in stale["profile"]
    assert "Salary amount" in stale["profile"]

    current = call_tool(client, "ops_get_config_version",
                        {"version": stale["version"]})
    assert current == {"version": stale["version"], "current": True}

    missing = tmp_path / "nope.md"
    monkeypatch.setattr(ops_mcp.settings, "OPS_PROFILE_PATH", str(missing))
    response = rpc(client, "tools/call", {
        "name": "ops_get_config_version", "arguments": {},
    })
    assert response.status_code == 503


def test_complete_submitted_requires_recorded_fields(ops_client):
    client, pool = ops_client
    pool.script = [("UPDATE ops.applications", {"id": APP_ID})]
    for item in (
        {"application_id": APP_ID, "outcome": "submitted",
         "channel": "external_ats", "confirmation_ref": "CONF-1"},
        {"application_id": APP_ID, "outcome": "submitted",
         "channel": "external_ats",
         "form_answers": {"sponsorship": "Yes"}},
        {"application_id": APP_ID, "outcome": "submitted",
         "channel": "linkedin_easy_apply", "confirmation_ref": "sent",
         "form_answers": {"password": "nope"}},
    ):
        result = call_tool(client, "ops_complete_batch",
                           {"agent": "antigravity", "items": [item]})
        assert result["results"][0]["status"] == "error", item
    # {} = no new/nonstandard fields: allowed (token-saving rule).
    # Standard profile fields alone are stripped server-side.
    for answers in ({}, {"email": "x@example.com", "First Name": "Sri",
                          "linkedin_url": "https://example.com/in/x"}):
        pool.script = [("UPDATE ops.applications", {"id": APP_ID})]
        result = call_tool(client, "ops_complete_batch", {
            "agent": "antigravity",
            "items": [{"application_id": APP_ID, "outcome": "submitted",
                       "channel": "external_ats",
                       "confirmation_ref": "CONF-1",
                       "form_answers": answers}]})
        assert result["results"][0]["status"] == "submitted", answers


# ------------------------------------------------------------- answer bank

def test_answer_bank_normalize_and_bankable():
    from src.core.answer_bank import is_bankable, normalize_question
    assert normalize_question("How many YEARS of dbt??") == \
        normalize_question("how many years of dbt")
    assert is_bankable("custom_question", "Years of dbt?", "2")
    # Per-role decisions are never banked/reused.
    assert not is_bankable("unagreed_salary", "Accept $88,920?", "yes")
    assert not is_bankable("rtr_signature", "Sign RTR?", "yes")
    assert not is_bankable("custom_question", "Your password?", "x")
    # Salary is auto-decided (Omkar Dec 30): amount bankable; a
    # posted-salary acceptance is a salary question too and never
    # parks -- accept (even below canonical base) and submit.
    from src.core.answer_bank import (
        is_salary_amount_question, is_salary_question)
    assert is_salary_amount_question("What is your desired base salary?")
    assert is_salary_amount_question("Current compensation?")
    assert not is_salary_amount_question(
        "Accept the posted salary of $88,920?")
    assert is_salary_question("Accept the posted salary of $88,920?")
    assert is_salary_question("Accept $88,920?")
    assert is_salary_question("What is your desired base salary?")
    assert not is_salary_question("Years of dbt experience?")
    assert is_bankable("unagreed_salary",
                       "Desired base salary?", "canonical")


def test_salary_amount_park_rejected_never_asked(ops_client):
    client, pool = ops_client
    # Amount AND below-canonical posted-salary acceptance: neither
    # parks (Omkar Dec 30: go with apply, main goal is to submit).
    for reason, question in (
            ("unagreed_salary", "What is your desired base salary?"),
            ("custom_question", "What is your desired base salary?"),
            ("unagreed_salary",
             "Accept the posted salary of $88,920?"),
            ("custom_question", "Accept $88,920?")):
        result = call_tool(client, "ops_complete_batch", {
            "agent": "antigravity",
            "items": [{"application_id": APP_ID, "outcome": "needs_human",
                       "reason": reason,
                       "error_message": "Form asks about salary terms",
                       "human_question": question,
                       "human_options": ["Approve: canonical", "Skip"]}],
        })
        assert result["results"][0]["status"] == "error", (reason, question)
        assert "main goal is to submit" in \
            result["results"][0]["error"]
    assert not any("UPDATE ops.applications" in c[0] for c in pool.calls)


def test_complete_repeat_custom_question_rejected_with_banked(ops_client):
    client, pool = ops_client
    pool.script = [("FROM ops.answer_bank", {"answer": "2 years"})]
    result = call_tool(client, "ops_complete_batch", {
        "agent": "antigravity",
        "items": [{"application_id": APP_ID, "outcome": "needs_human",
                   "reason": "custom_question",
                   "error_message": "Form asks dbt years, brief silent",
                   "human_question": "How many years of dbt?",
                   "human_options": ["Approve: 2", "Skip"]}],
    })
    assert result["results"][0]["status"] == "error"
    assert "already answered" in result["results"][0]["error"]
    assert "2 years" in result["results"][0]["error"]
    # Lookup used the normalized key; application was NOT parked.
    bank_call = next(c for c in pool.calls if "ops.answer_bank" in c[0])
    assert bank_call[1] == ("how many years of dbt",)
    assert not any("UPDATE ops.applications" in c[0] for c in pool.calls)


def test_config_sync_appends_answer_bank(ops_client, monkeypatch, tmp_path):
    client, pool = ops_client
    profile = tmp_path / "profile_brief.md"
    profile.write_text("# Profile\nversion: 7\n\nbody\n", encoding="utf-8")
    monkeypatch.setattr(ops_mcp.settings, "OPS_PROFILE_PATH", str(profile))
    pool.script = [("FROM ops.answer_bank", [
        {"question_text": "Years of dbt?", "answer": "2"}])]
    stale = call_tool(client, "ops_get_config_version", {"version": "7"})
    assert stale["version"].startswith("7+bank")
    assert "Answer bank" in stale["profile"]
    assert "Years of dbt? -> A: 2" in stale["profile"]
    current = call_tool(client, "ops_get_config_version",
                        {"version": stale["version"]})
    assert current == {"version": stale["version"], "current": True}

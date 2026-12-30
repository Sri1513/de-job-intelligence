"""Private ops dashboard (src/ops_dashboard, Day 5).

Boundary first: login wall on every route incl. APIs, fail-closed
without ADMIN_API_TOKEN, DB only via ops_dashboard_user pool
(source guardrail). Then KPI/channel-yield shape, split queues,
Needs Human transitions + event, detail assembly. Mocked DB,
example.com fixtures only.
"""
import hashlib
from contextlib import contextmanager
from pathlib import Path

import pytest
from starlette.testclient import TestClient

from src.ops_dashboard import app as ops_dash

TOKEN = "test-owner-token"
AUTH = {"Authorization": f"Bearer {TOKEN}"}
APP_ID = "11111111-1111-1111-1111-111111111111"
ART_ID = "22222222-2222-2222-2222-222222222222"


class FakeCursor:
    def __init__(self, pool):
        self._pool = pool
        self._row = None
        self._rows = []

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False

    def execute(self, sql, params=None):
        self._pool.calls.append((sql, params))
        self._row, self._rows = None, []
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
        return self._rows if self._rows else (
            [self._row] if self._row else []
        )


class FakeConn:
    def __init__(self, pool):
        self._pool = pool
        self.committed = False
        self.row_factory = None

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
def client(monkeypatch):
    pool = FakePool()
    monkeypatch.setattr(ops_dash, "get_ops_dashboard_pool", lambda: pool)
    monkeypatch.setattr(ops_dash.settings, "ADMIN_API_TOKEN", TOKEN)
    return TestClient(ops_dash.app, follow_redirects=False), pool


def test_module_never_touches_other_pools():
    source = Path(ops_dash.__file__).read_text(encoding="utf-8")
    assert "get_ops_dashboard_pool" in source
    assert "get_ops_pool(" not in source
    assert "get_reader_pool" not in source.replace(
        "never import the shared write pool or the public reader pool", ""
    )
    assert "get_pool(" not in source


@pytest.mark.parametrize("path", [
    "/", "/queue/jobs", "/queue/feed", "/needs-human",
    f"/applications/{APP_ID}", "/agents", f"/artifacts/{ART_ID}",
])
def test_pages_redirect_to_login_unauthenticated(client, path):
    c, _ = client
    r = c.get(path)
    assert r.status_code == 303
    assert r.headers["location"] == "/login"


def test_api_and_posts_401_unauthenticated(client):
    c, _ = client
    assert c.get("/api/kpi").status_code == 401
    assert c.post(f"/needs-human/{APP_ID}/approve").status_code == 401
    assert c.post("/logout").status_code == 401


def test_fail_closed_without_token(client, monkeypatch):
    c, _ = client
    monkeypatch.setattr(ops_dash.settings, "ADMIN_API_TOKEN", "")
    assert c.get("/", headers=AUTH).status_code == 503
    assert c.get("/api/kpi", headers=AUTH).status_code == 503
    assert c.post("/login", data={"token": "anything"}).status_code == 401


def test_login_cookie_flow(client):
    c, pool = client
    pool.script = [("GROUP BY status", []),
                   ("AS n FROM ops.applications WHERE submitted_at", {"n": 0}),
                   ("GROUP BY source_snapshot", []),
                   ("ops.job_postings", [])]
    assert c.post("/login", data={"token": "wrong"}).status_code == 401
    r = c.post("/login", data={"token": TOKEN})
    assert r.status_code == 303
    assert "ops_session=" in r.headers["set-cookie"]
    assert "HttpOnly" in r.headers["set-cookie"]
    assert c.get("/").status_code == 200


def test_kpi_funnel_and_channel_yield(client):
    c, pool = client
    pool.script = [
        ("GROUP BY status", [
            {"status": "scraped", "n": 10}, {"status": "submitted", "n": 4},
            {"status": "interviewing", "n": 1},
            {"status": "needs_human", "n": 2},
        ]),
        ("AS n FROM ops.applications WHERE submitted_at", {"n": 3}),
        ("GROUP BY source_snapshot", [
            {"channel": "linkedin_feed", "total": 6, "submitted": 4,
             "replied": 2, "interviewing": 1},
            {"channel": "career_page", "total": 2, "submitted": 0,
             "replied": 0, "interviewing": 0},
        ]),
    ]
    body = c.get("/api/kpi", headers=AUTH).json()
    assert dict(body["funnel"])["scraped"] == 10
    assert body["submitted_today"] == 3
    assert body["needs_human"] == 2
    feed, career = body["channels"]
    assert feed["reply_rate"] == 50.0
    assert feed["interview_rate"] == 25.0
    assert career["interview_rate"] is None


def test_split_queues_hit_separate_tables(client):
    c, pool = client
    pool.script = [("ops.job_postings", [{
        "application_id": APP_ID, "status": "gated_out",
        "gate_reason": "Unable to sponsor visas",
        "skill_match_score": 80, "priority_score": 1,
        "submitted_at": None, "needs_human_reason": None,
        "title": "Data Engineer", "company": "Example Corp",
        "location_raw": "Remote", "workplace_type": "remote",
        "effective_posted_at": None, "applicant_count": 5,
        "recruiter_email": "recruiter@example.com",
        "apply_url": "https://example.com/apply", "source": "linkedin_job",
        "match_extra": None, "employment_type": "Full-time",
        "salary_min": None, "salary_max": None, "salary_period": None,
        "scraped_at": None, "known_sponsorship": "no",
        "blocked_until": None, "block_reason": "no H-1B",
        "outreach_sent_at": None, "outreach_status": None,
        "outreach_to": None,
        "description": "Build pipelines with Spark and Airflow.",
    }])]
    r = c.get("/queue/jobs?status=gated_out&date=all", headers=AUTH)
    assert r.status_code == 200 and "Example Corp" in r.text
    assert "80%" in r.text and "No sponsorship" in r.text
    assert "Posted: —" in r.text and "✉ none" in r.text
    assert "recruiter@example.com" in r.text
    assert "Fit Score" in r.text and "Role" in r.text and "AI Insights" not in r.text
    assert "Missing Skills" in r.text and "Actions" in r.text
    assert "<details" in r.text and "Job description" in r.text
    assert "Personal Notes" in r.text and "Save notes" in r.text and "🚫 Gated out" in r.text
    assert "Gated out — reason: Unable to sponsor visas" in r.text
    assert "Build pipelines with Spark" in r.text
    sql, params = pool.calls[-1]
    assert "ops.linkedin_feed_posts" not in sql
    assert "array_to_string(a.gate_reasons" in sql
    assert "Gate criteria not met" not in r.text
    assert params == ("gated_out",)

    pool.script = [("ops.linkedin_feed_posts", [{
        "application_id": APP_ID, "status": "scraped",
        "skill_match_score": None, "priority_score": None,
        "submitted_at": None, "needs_human_reason": None,
        "title": "Data Engineer", "company": "Example Corp",
        "location_raw": "Remote", "author_name": "A Recruiter",
        "author_headline": "Hiring", "contact_email": None,
        "has_email": False, "post_url": "https://example.com/p/1",
        "effective_posted_at": None, "scraped_at": None,
        "match_extra": "72", "known_sponsorship": "yes",
        "blocked_until": None, "block_reason": None,
        "outreach_sent_at": "2026-12-29 10:15", "outreach_status": "sent",
        "outreach_to": "recruiter@example.com",
        "follow_up_due_at": "2026-12-29 11:15", "follow_up_count": 0,
        "engagement_likes": 3,
        "engagement_comments": 1,
        "description": "Hiring a data engineer, DM me.",
    }])]
    r = c.get("/queue/feed?date=all", headers=AUTH)
    assert r.status_code == 200 and "A Recruiter" in r.text
    assert "72%" in r.text and "Sponsors" in r.text

    # Feed gated_out must show status + exact reason, not plain "Not emailed".
    pool.script = [("ops.linkedin_feed_posts", [{
        "application_id": APP_ID, "status": "gated_out",
        "gate_reason": "Visa: USC / GC Only",
        "skill_match_score": None, "priority_score": None,
        "submitted_at": None, "needs_human_reason": None,
        "title": "Azure Data Engineer", "company": "Succor Example",
        "location_raw": "Hamilton, NJ", "author_name": "A Recruiter",
        "author_headline": "Hiring", "contact_email": "rav@example.com",
        "has_email": True, "post_url": "https://example.com/p/2",
        "effective_posted_at": None, "scraped_at": None,
        "match_extra": None, "known_sponsorship": None,
        "blocked_until": None, "block_reason": None,
        "outreach_sent_at": None, "outreach_status": None,
        "outreach_to": None, "follow_up_due_at": None,
        "follow_up_count": 0, "engagement_likes": 0,
        "engagement_comments": 0,
        "description": "Visa: USC / GC Only",
    }])]
    r = c.get("/queue/feed?status=gated_out&date=all", headers=AUTH)
    assert r.status_code == 200
    assert "Status: gated_out" in r.text
    assert "Gated out — reason: Visa: USC / GC Only" in r.text
    assert "Not emailed — gated out" in r.text
    assert "✉ Email sent" in r.text and "bg-green-600" in r.text
    assert "Status: submitted" not in r.text
    assert "Follow-up due" in r.text and "✅ Applied" not in r.text
    assert "Status:" not in r.text
    assert "Hiring a data engineer, DM me." in r.text
    assert "ops.job_postings" not in pool.calls[-1][0]


def test_submitted_status_pill_is_green(client):
    c, pool = client
    pool.script = [("ops.job_postings", [{
        "application_id": APP_ID, "status": "submitted",
        "skill_match_score": 65, "submitted_at": "2026-12-29 20:20",
        "needs_human_reason": None, "title": "Data Engineer",
        "company": "Minutehouse", "location_raw": "Houston, TX",
        "workplace_type": "remote", "effective_posted_at": None,
        "applicant_count": 100, "recruiter_email": None,
        "apply_url": "https://example.com/apply", "source": "linkedin_job",
        "match_extra": None, "employment_type": "Full-time",
        "salary_min": None, "salary_max": None, "salary_period": None,
        "scraped_at": None, "known_sponsorship": "unknown",
        "blocked_until": None, "block_reason": None, "gate_reason": None,
        "outreach_sent_at": None, "outreach_status": None,
        "outreach_to": None, "description": "Build pipelines.",
    }])]
    r = c.get("/queue/jobs?status=submitted&date=all", headers=AUTH)
    assert r.status_code == 200
    assert 'bg-green-600 text-white border-green-500">Status: submitted' in r.text


def test_default_date_falls_back_to_latest_scraped(client):
    # Dec 30 regression: batch scraped Dec 29, default=today hid all.
    import datetime as _dt
    c, pool = client
    yesterday = _dt.datetime.now(ops_dash.ET).date() - _dt.timedelta(days=1)
    pool.script = [("max(d) AS latest", {"latest": yesterday})]
    assert ops_dash.parse_on_date(None) == yesterday
    assert ops_dash.parse_on_date("all") is None
    assert ops_dash.parse_on_date("2026-12-29") == _dt.date(2026, 12, 29)
    # Nothing scraped yet -> today, not a crash.
    pool.script = [("max(d) AS latest", {"latest": None})]
    assert ops_dash.parse_on_date(None) == _dt.datetime.now(ops_dash.ET).date()


@pytest.mark.parametrize("action,target", [
    ("approve", "gated"), ("reject", "gated_out"), ("skip", "skipped"),
    ("completed", "submitted"),
])
def test_needs_human_transitions_write_event(client, action, target):
    c, pool = client
    pool.script = [("UPDATE ops.applications",
                    {"id": APP_ID, "status": target})]
    r = c.post(f"/needs-human/{APP_ID}/{action}", headers=AUTH)
    assert r.status_code == 303
    update_sql, update_params = next(
        c for c in pool.calls if "UPDATE ops.applications" in c[0])
    assert "needs_human_reason = NULL" in update_sql
    assert update_params == (action, action, target, action, action,
                             action, "", "", "", action, APP_ID)
    assert "submitted_at = CASE" in update_sql
    assert "human_answer" in update_sql
    # Regression Dec 30: uncast params in jsonb_build_object raised
    # psycopg IndeterminateDatatype -> approve 500. Mock pool never
    # parses SQL, so assert the casts are present in the SQL text.
    assert "'human_answer', %s::text" in update_sql
    assert "'human_action', %s::text" in update_sql
    # Approve with artifact resumes as resume_ready, not gated.
    assert "resume_artifact_id IS NOT NULL" in update_sql
    assert "THEN 'resume_ready'" in update_sql
    assert any("INSERT INTO ops.events" in s for s, _ in pool.calls)
    assert pool.conn.committed


def test_needs_human_double_tap_conflict_and_bad_action(client):
    c, pool = client
    pool.script = [("UPDATE ops.applications", None)]
    assert c.post(f"/needs-human/{APP_ID}/approve",
                  headers=AUTH).status_code == 409
    assert c.post(f"/needs-human/{APP_ID}/explode",
                  headers=AUTH).status_code == 404


def test_detail_assembly(client):
    c, pool = client
    pool.script = [
        ("FROM ops.applications WHERE id", {
            "id": APP_ID, "title_snapshot": "Data Engineer",
            "company_normalized": "example corp",
            "source_snapshot": "linkedin_feed", "status": "submitted",
            "needs_human_reason": None, "confirmation_ref": "CONF-1",
            "submitted_at": None, "job_posting_id": None,
            "feed_post_id": "33333333-3333-3333-3333-333333333333",
            "resume_artifact_id": ART_ID,
            "form_answers_snapshot": {"sponsorship": "yes"},
        }),
        ("FROM ops.linkedin_feed_posts WHERE id", {
            "author_name": "A Recruiter", "author_headline": "Hiring",
            "contact_email": "recruiter@example.com",
            "post_url": "https://example.com/p/1",
            "post_text_raw": "Hiring a data engineer",
        }),
        ("FROM ops.resume_artifacts", {
            "id": ART_ID, "file_name": "Resume.pdf", "sha256": "a" * 64,
            "file_size_bytes": 123, "page_count": 4,
            "template_version": "v1", "rendered_at": None,
        }),
        ("FROM ops.outreach_messages", []),
        ("FROM ops.events", []),
        ("FROM ops.interviews", []),
    ]
    r = c.get(f"/applications/{APP_ID}", headers=AUTH)
    assert r.status_code == 200
    assert "CONF-1" in r.text and "Resume.pdf" in r.text
    assert "nonstandard submitted fields" in r.text
    assert "sponsorship" in r.text
    assert f"/artifacts/{ART_ID}" in r.text


def test_artifact_download_hash_verified(client, monkeypatch, tmp_path):
    c, pool = client
    data = b"%PDF-1.4 test"
    (tmp_path / f"{ART_ID}.pdf").write_bytes(data)
    monkeypatch.setattr(
        ops_dash.settings, "OPS_ARTIFACT_DIR", str(tmp_path))
    pool.script = [("FROM ops.resume_artifacts", {
        "id": ART_ID, "file_name": "Resume.pdf",
        "storage_uri": f"{ART_ID}.pdf",
        "sha256": hashlib.sha256(data).hexdigest(),
    })]
    r = c.get(f"/artifacts/{ART_ID}", headers=AUTH)
    assert r.status_code == 200 and r.content == data

    pool.script = [("FROM ops.resume_artifacts", {
        "id": ART_ID, "file_name": "Resume.pdf",
        "storage_uri": f"{ART_ID}.pdf", "sha256": "0" * 64,
    })]
    assert c.get(f"/artifacts/{ART_ID}", headers=AUTH).status_code == 409


def test_date_first_default_and_picker(client):
    c, pool = client
    pool.script = [("ops.job_postings", [])]
    r = c.get("/queue/jobs", headers=AUTH)
    assert r.status_code == 200
    sql, params = pool.calls[-1]
    assert "j.scraped_at AT TIME ZONE" in sql
    assert len(params) == 1  # today (ET), no status
    assert 'type="date"' in r.text and "All dates" in r.text

    pool.script = [("GROUP BY status", []),
                   ("AS n FROM ops.applications WHERE submitted_at", {"n": 0}),
                   ("GROUP BY source_snapshot", []),
                   ("ops.job_postings", [])]
    r = c.get("/?date=2026-12-28", headers=AUTH)
    assert r.status_code == 200 and "2026-12-28" in r.text
    assert "Formal jobs" in r.text  # table main, funnel strip below


def test_notes_save_persists_and_requires_auth(client):
    c, pool = client
    assert c.post(f"/applications/{APP_ID}/notes",
                  data={"notes": "x"}).status_code == 401
    pool.script = [("UPDATE ops.applications", {"id": APP_ID})]
    r = c.post(f"/applications/{APP_ID}/notes", headers=AUTH,
               data={"notes": "Call recruiter Friday"},
               )
    assert r.status_code == 303
    sql, params = [call for call in pool.calls
                   if "jsonb_set" in call[0]][0]
    assert "'{notes}'" in sql and params == ("Call recruiter Friday", APP_ID)
def test_glass_theme_matches_jobs_dashboard(client):
    c, pool = client
    pool.script = [("ops.job_postings", [])]
    r = c.get("/queue/jobs", headers=AUTH)
    assert r.status_code == 200
    # Exact clear-theme vars + wallpaper/veil from jobs dashboard.html
    assert 'data-glass="clear"' in r.text
    assert "--dj-glass-bg: rgba(15, 23, 42, 0.18)" in r.text
    assert "--dj-glass-blur: blur(6px) saturate(1.25)" in r.text
    assert "--dj-veil-bg: rgba(2, 6, 23, 0.26)" in r.text
    assert 'id="dj-wallpaper-layer"' in r.text and 'id="dj-wallpaper-veil"' in r.text
    # studio modal copied verbatim carries bg-slate-900 like jobs;
    # page containers stay glass (dj-glass-tile present)
    assert "dj-glass-tile" in r.text


def test_glass_studio_copied_from_jobs(client):
    c, pool = client
    pool.script = [("ops.job_postings", [])]
    r = c.get("/queue/jobs", headers=AUTH)
    assert r.status_code == 200
    for marker in ("macOS Glass &amp; Wallpaper Studio", "glass-studio-btn",
                   "appearance-modal", "1. Tile Glass Style",
                   "2. Screen Fit", "3. Repo Wallpaper Gallery",
                   "bg-file-landscape", "bg-file-portrait",
                   "bg-custom-url", "Save to Repo Gallery",
                   "dj_appearance_v1"):
        assert marker in r.text, marker
    for mode in ("foggy", "clear", "frosted", "solid"):
        assert f'data-glass-option="{mode}"' in r.text
    # logo sits top-right corner of the nav, after Log out, in an ml-auto group
    assert 'class="ml-auto flex' in r.text
    assert r.text.index("Log out") < r.text.index('id="ops-logo"')
    assert '/static/ops-logo.png' in r.text  # distinct neon Genesis Ops logo
    assert '/static/ops-favicon-32x32.png' in r.text
    # Glass & Wallpaper button moved down: below the nav, floated right
    # beside the page heading (e.g. "LinkedIn feed posts")
    assert r.text.index('id="ops-logo"') < r.text.index("</nav>") \
        < r.text.index("glass-studio-btn")
    assert 'class="float-right ml-4 mb-2"' in r.text


def test_backgrounds_gallery_and_upload_auth(client):
    c, _ = client
    assert c.get("/api/backgrounds").status_code == 401
    assert c.post("/api/backgrounds/upload", json={}).status_code == 401
    r = c.get("/api/backgrounds", headers=AUTH)
    assert r.status_code == 200
    ids = [b["id"] for b in r.json()["backgrounds"]]
    assert "auto-nature" in ids and "glow" in ids
    # public wallpaper asset (login backdrop), no auth needed
    assert c.get("/static/lockscreen-bg.webp").status_code == 200


def test_needs_human_page_shows_why_question_options(client):
    c, pool = client
    pool.script = [("needs_human_detail", [{
        "application_id": APP_ID, "status": "needs_human",
        "company_normalized": "acme", "title_snapshot": "Data Engineer",
        "source_snapshot": "linkedin", "needs_human_reason": "custom_question",
        "last_error_code": None, "last_error_message": "Step 3 asks shift",
        "updated_at": None, "recipient_email": None, "submit_url": "https://example.com/apply/1",
        "needs_human_detail": {"blocker": "TalentGlade Step 3: shift?",
                               "question": "Which shift?",
                               "options": ["Approve: any shift", "Reject"]},
    }])]
    r = c.get("/needs-human", headers=AUTH)
    assert r.status_code == 200
    for text in ("Reason — why waiting", "Form question needs your answer",
                 "TalentGlade Step 3: shift?", "What I need from you",
                 "Which shift?", "Approve: any shift",
                 "Approve &amp; resume", "re-queued at gate"):
        assert text in r.text, text


def test_needs_human_segregated_sections(client):
    from src.ops_dashboard.app import classify_needs_human
    assert classify_needs_human({"needs_human_reason": "login_expired",
        "blocker": "Workday account creation"}) == "friday_email"
    assert classify_needs_human({"needs_human_reason": "custom_question",
        "blocker": "Please retry the submit step"}) == "antigravity_retryable"
    assert classify_needs_human({"needs_human_reason": "login_expired",
        "blocker": "Antigravity has no Gmail access"}) == "friday_email"
    assert classify_needs_human({"needs_human_reason": "custom_question",
        "blocker": "years of DBT?"}) == "omkar_answer"
    assert classify_needs_human({"needs_human_reason": "captcha_blocked",
        "blocker": "reCAPTCHA"}) == "omkar_manual"
    assert classify_needs_human({"needs_human_reason": "login_expired",
        "blocker": "Apply redirects to talent community"}) == "omkar_manual"
    # Friday-first WAF rows are Friday's, even stored captcha_blocked.
    assert classify_needs_human({"needs_human_reason": "captcha_blocked",
        "blocker": "NOT_DOING_AT_ALL -> FRIDAY_MUSE_CHROME_FIRST | "
                   "Workday WAF Security Check",
        "human_question": "Friday tries first via native Chrome "
                          "Muse extension."}) == "friday_email"
    assert classify_needs_human({"needs_human_reason": "captcha_blocked",
        "blocker": "Workday WAF blocked headless Chrome"}) == "friday_email"
    # True manual challenges stay Omkar's.
    assert classify_needs_human({"needs_human_reason": "captcha_blocked",
        "blocker": "HTTP 403 + DataDome CAPTCHA"}) == "omkar_manual"
    assert classify_needs_human({"needs_human_reason": "login_expired",
        "blocker": "DO_NOT_RETRY | AI-prohibited warning in JD",
        "human_question": "Manual apply or skip?"}) == "omkar_manual"
    # A redirect mention alone is a decision, not manual work.
    assert classify_needs_human({"needs_human_reason": "citizen_gc_only",
        "blocker": "role-only no-sponsorship hard bar, redirected "
                   "to login.ibm.com account wall",
        "human_question": "Confirm skip?"}) == "omkar_answer"
    c, pool = client
    pool.script = [("needs_human_detail", [{
        "application_id": APP_ID, "status": "needs_human",
        "company_normalized": "acme", "title_snapshot": "Data Engineer",
        "source_snapshot": "linkedin_job",
        "needs_human_reason": "captcha_blocked",
        "last_error_code": None, "last_error_message": "reCAPTCHA",
        "updated_at": None, "recipient_email": None, "submit_url": "https://example.com/apply/1",
        "needs_human_detail": {"blocker": "reCAPTCHA gate",
                               "question": "Complete manually or skip?",
                               "options": []},
    }])]
    r = c.get("/needs-human", headers=AUTH)
    assert r.status_code == 200
    for text in ("Antigravity-retryable", "Friday-portal-or-email",
                 "Omkar-answer", "Omkar-manual", "Open apply link",
                 "https://example.com/apply/1", "Reason — why waiting",
                 "reCAPTCHA gate", "#bucket-omkar_manual",
                 "Mark completed / submitted", "/completed"):
        assert text in r.text, text


def test_approve_custom_question_banks_answer_salary_does_not(client):
    c, pool = client
    pool.script = [
        ("needs_human_detail'->>'question' AS q",
         {"needs_human_reason": "custom_question",
          "q": "How many years of dbt?"}),
        ("UPDATE ops.applications", {"id": APP_ID, "status": "resume_ready"}),
    ]
    r = c.post(f"/needs-human/{APP_ID}/approve", headers=AUTH,
               data={"answer": "2 years"})
    assert r.status_code == 303
    bank = [params for sql, params in pool.calls
            if "INSERT INTO ops.answer_bank" in sql]
    assert bank == [("how many years of dbt", "How many years of dbt?",
                     "2 years", APP_ID)]

    pool.calls.clear()
    pool.script = [
        ("needs_human_detail'->>'question' AS q",
         {"needs_human_reason": "unagreed_salary",
          "q": "Accept posted $88,920?"}),
        ("UPDATE ops.applications", {"id": APP_ID, "status": "resume_ready"}),
    ]
    r = c.post(f"/needs-human/{APP_ID}/approve", headers=AUTH,
               data={"answer": "Accept posted and submit"})
    assert r.status_code == 303
    assert not any("ops.answer_bank" in sql for sql, _ in pool.calls)

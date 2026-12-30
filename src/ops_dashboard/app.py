# src/ops_dashboard/app.py
"""Private ops dashboard -- Day 5 of the job-application orchestration.

Served as its OWN container (ops-dashboard, 127.0.0.1:5002) behind
ops.sriomkar.com + Cloudflare Access (docs/ops-dashboard.md). This
is Omkar's eyes in place of the per-application tap: KPI funnel,
split formal-job / feed-post queues, Needs Human inbox, application
detail, agent health.

Security boundary (the public /screenshots lesson, inverted):
- EVERY route except /login and /healthz (no data) requires auth:
  signed session cookie from the login form, or Bearer token for
  API callers. Both check ADMIN_API_TOKEN, the existing owner
  pattern from src/dashboard/app.py. Unset token = fail-closed
  (503), never open. OPS_DASHBOARD_PASSWORD is the DB role
  credential and is never accepted as a login.
- DB access ONLY as ops_dashboard_user via get_ops_dashboard_pool:
  SELECT everywhere in ops, UPDATE ops.applications, INSERT
  ops.events (016). No scout tables, no history rewrite.
- Resume download reuses Day 4 hash verification
  (src.core.ops_artifacts.load_verified_artifact) over a
  read-only private/artifacts mount.
"""
import hashlib
import hmac
import json
import logging
from datetime import date, datetime
from pathlib import Path
from zoneinfo import ZoneInfo

from psycopg.rows import dict_row
from starlette.applications import Starlette
from starlette.middleware.base import BaseHTTPMiddleware
from starlette.requests import Request
from starlette.responses import HTMLResponse, JSONResponse, RedirectResponse, Response
from starlette.routing import Mount, Route
from starlette.staticfiles import StaticFiles
from starlette.templating import Jinja2Templates

from src.core.answer_bank import is_bankable, normalize_question
from src.core.config import settings
from src.core.database import get_ops_dashboard_pool
from src.core.ops_artifacts import (
    ArtifactMismatch,
    ArtifactMissing,
    load_verified_artifact,
)

logger = logging.getLogger("de-job-intelligence.ops-dashboard")
BASE_DIR = Path(__file__).resolve().parent
templates = Jinja2Templates(directory=str(BASE_DIR / "templates"))

SESSION_COOKIE = "ops_session"
FUNNEL_STATUSES = [
    "scraped", "gated", "tailoring", "resume_ready", "submitting",
    "submitted", "verified_landed", "replied", "interviewing",
]
ALL_STATUSES = FUNNEL_STATUSES + [
    "gated_out", "failed", "needs_human", "skipped", "withdrawn",
]
# Needs Human actions -> resulting status. Approve re-queues the
# application at the gate (Friday/Antigravity pick it up again);
# a replied row under review keeps 'replied' (handled in SQL).
NEEDS_HUMAN_ACTIONS = {
    "approve": "gated",
    "reject": "gated_out",
    "skip": "skipped",
    # Omkar did it himself (Omkar-manual bucket) -> submitted.
    "completed": "submitted",
}
NEEDS_HUMAN_LABELS = {
    "rtr_signature": "RTR signature needed",
    "unagreed_salary": "Salary/rate decision needed",
    "personal_document_upload": "Personal document upload needed",
    "citizen_gc_only": "Citizen/Green-Card-only bar",
    "clearance_required": "Security clearance required",
    "captcha_blocked": "CAPTCHA / bot challenge blocked it",
    "login_expired": "Login expired / account step blocked it",
    "custom_question": "Form question needs your answer",
    "no_email_dm_required": "No recruiter email — DM decision needed",
    "reply_needs_review": "Recruiter replied — review needed",
}
# Segregated Needs Human sections (Omkar 2026-12-30): who resolves it.
NEEDS_HUMAN_SECTIONS = [
    ("antigravity_retryable", "🤖 Antigravity-retryable",
     "Retry cases only — you initiate the retry, Antigravity does "
     "not auto-retry or loop."),
    ("friday_email", "✉️ Friday-portal-or-email",
     "Friday steps in first: native-Chrome portal apply (vault "
     "password) or feed/recruiter email via Gmail — no action "
     "from you unless she also cannot get through."),
    ("omkar_answer", "💬 Omkar-answer",
     "Needs your answer/decision below — Approve saves it and the "
     "pipeline resumes with it."),
    ("omkar_manual", "🖐️ Omkar-manual",
     "Captcha, AI-prohibited, or no-form cases only you can do "
     "manually — or Reject/Skip."),
]
# Explicit routing written by Antigravity/Friday into the blocker:
# Friday tries native Chrome first, so these are never Omkar-manual
# even when the stored reason is captcha_blocked (Workday WAF rows).
_FRIDAY_FIRST_SIGNALS = ("friday_muse_chrome_first", "friday chrome first",
                         "friday tries first", "friday to finish",
                         "friday via", "friday should", "route to friday",
                         "native chrome", "muse extension",
                         "not_doing_at_all")
# Friday already tried and also could not get through -> Omkar-manual.
_FRIDAY_FAILED_SIGNALS = ("friday also cannot", "friday cannot",
                          "friday could not", "friday failed")
# True manual-only blockers. Bare "captcha"/"redirect"/"essay" are
# deliberately absent: WAF security checks are Friday-first, a
# redirect can be a confirm-skip question, and Friday can write an
# essay. Specific challenge products stay manual.
_MANUAL_SIGNALS = ("recaptcha", "hcaptcha", "datadome", "turnstile",
                   "prohibit", "ai tools", "no form", "talent community",
                   "complete manually", "apply manually", "manual apply")
# Portal walls Friday's native-Chrome session may pass.
_FRIDAY_PORTAL_SIGNALS = ("waf", "security check", "bot screen")
_FRIDAY_SIGNALS = ("no gmail", "sent by friday", "account creation",
                   "create account", "sign in", "login", "form bounce",
                   "otp", "verification code")
_RETRY_SIGNALS = ("retry", "try again")
_NO_RETRY_SIGNALS = ("do_not_retry", "do not retry", "never retry",
                     "no retry", "not retry")


def classify_needs_human(row: dict) -> str:
    reason = row.get("needs_human_reason") or ""
    text = " ".join(str(row.get(k) or "") for k in
                    ("blocker", "human_question",
                     "last_error_message")).lower()
    if any(s in text for s in _FRIDAY_FIRST_SIGNALS) and not any(
            s in text for s in _FRIDAY_FAILED_SIGNALS):
        return "friday_email"
    # Hard-bar / decision rows are Omkar's call even when the note
    # mentions a login wall in passing (e.g. login.ibm.com).
    if reason in ("citizen_gc_only", "clearance_required",
                  "rtr_signature", "personal_document_upload",
                  "unagreed_salary", "reply_needs_review"):
        return "omkar_answer"
    if any(s in text for s in _MANUAL_SIGNALS):
        return "omkar_manual"
    if any(s in text for s in _FRIDAY_PORTAL_SIGNALS):
        return "friday_email"
    if any(s in text for s in _RETRY_SIGNALS) and not any(
            s in text for s in _NO_RETRY_SIGNALS):
        return "antigravity_retryable"
    if reason == "captcha_blocked":
        return "omkar_manual"
    if reason == "login_expired" or any(
            s in text for s in _FRIDAY_SIGNALS) or (
            row.get("source_snapshot") == "linkedin_feed"
            and row.get("recipient_email")):
        return "friday_email"
    return "omkar_answer"


# ---------------------------------------------------------------- auth
def _session_value() -> str:
    """Cookie value derived from the owner token; rotating the
    token invalidates every session. Empty token -> empty value,
    which never matches (fail-closed)."""
    token = settings.ADMIN_API_TOKEN
    if not token:
        return ""
    return hmac.new(
        token.encode(), b"ops-dashboard-session-v1", hashlib.sha256
    ).hexdigest()


def _is_authed(request: Request) -> bool:
    token = settings.ADMIN_API_TOKEN
    if not token:
        return False
    auth = request.headers.get("authorization", "")
    scheme, _, credential = auth.partition(" ")
    if scheme.lower() == "bearer" and credential:
        return hmac.compare_digest(credential, token)
    cookie = request.cookies.get(SESSION_COOKIE, "")
    return bool(cookie) and hmac.compare_digest(cookie, _session_value())


class AuthWallMiddleware(BaseHTTPMiddleware):
    """Login wall on every route incl. APIs. Only /login (the
    form itself) and /healthz (no data, container health) pass."""

    async def dispatch(self, request, call_next):
        # /static = public wallpaper/icon assets shared with jobs
        # dashboard (login page wallpaper); no private data there.
        if request.url.path in ("/login", "/healthz") or \
                request.url.path.startswith("/static/"):
            return await call_next(request)
        if not settings.ADMIN_API_TOKEN:
            return JSONResponse(
                {"error": "dashboard auth not configured"}, status_code=503
            )
        if _is_authed(request):
            return await call_next(request)
        if request.url.path.startswith("/api/") or request.method != "GET":
            return JSONResponse({"error": "authentication required"},
                                status_code=401)
        return RedirectResponse("/login", status_code=303)


async def healthz(request: Request) -> JSONResponse:
    return JSONResponse({"ok": True})


async def login_get(request: Request) -> HTMLResponse:
    return templates.TemplateResponse(request, "login.html", {"error": None})


async def login_post(request: Request) -> Response:
    form = await request.form()
    token = settings.ADMIN_API_TOKEN
    supplied = str(form.get("token", ""))
    if not token or not hmac.compare_digest(supplied, token):
        return templates.TemplateResponse(
            request, "login.html",
            {"error": "Wrong token — try again."}, status_code=401,
        )
    response = RedirectResponse("/", status_code=303)
    response.set_cookie(
        SESSION_COOKIE, _session_value(), httponly=True,
        samesite="lax", max_age=60 * 60 * 24 * 7,
        secure=request.url.scheme == "https"
        or request.headers.get("x-forwarded-proto") == "https",
    )
    return response


async def logout(request: Request) -> Response:
    response = RedirectResponse("/login", status_code=303)
    response.delete_cookie(SESSION_COOKIE)
    return response


# ------------------------------------------------------------------ db
def _query(sql: str, params: tuple = ()) -> list[dict]:
    pool = get_ops_dashboard_pool()
    with pool.connection() as conn:
        conn.row_factory = dict_row
        with conn.cursor() as cur:
            cur.execute(sql, params)
            return [dict(r) for r in cur.fetchall()]


def _query_one(sql: str, params: tuple = ()) -> dict | None:
    rows = _query(sql, params)
    return rows[0] if rows else None


# --------------------------------------------------------------- queries
ET = ZoneInfo("America/New_York")


def parse_on_date(value: str | None) -> date | None:
    """Date-first filter: explicit date wins; 'all' = no filter.

    Default (no param): today (ET) when anything was scraped today,
    else the most recent scraped date — the pipeline works yesterday's
    batch the next morning, and defaulting to an empty today hid all
    jobs (Dec 30, 2026: 44 jobs scraped Dec 29, dashboard blank).
    """
    if value == "all":
        return None
    if value:
        try:
            return date.fromisoformat(value)
        except ValueError:
            pass
    today = datetime.now(ET).date()
    row = _query_one(
        "SELECT max(d) AS latest FROM ("
        "SELECT (scraped_at AT TIME ZONE 'America/New_York')::date AS d "
        "FROM ops.job_postings "
        "UNION ALL "
        "SELECT (scraped_at AT TIME ZONE 'America/New_York')::date "
        "FROM ops.linkedin_feed_posts) s"
    )
    latest = (row or {}).get("latest")
    if isinstance(latest, datetime):
        latest = latest.date()
    if isinstance(latest, date) and latest < today:
        return latest
    return today


def _date_clause(column: str, on_date: date | None) -> tuple[str, tuple]:
    if on_date is None:
        return "", ()
    return (f"({column} AT TIME ZONE 'America/New_York')::date = %s",
            (on_date,))


def kpi_data(on_date: date | None = None) -> dict:
    clause, params = _date_clause("created_at", on_date)
    where = f"WHERE {clause} " if clause else ""
    counts = {
        r["status"]: r["n"]
        for r in _query(
            "SELECT status, count(*) AS n FROM ops.applications "
            + where + "GROUP BY status", params
        )
    }
    sub_clause, sub_params = _date_clause("submitted_at", on_date)
    today = _query_one(
        "SELECT count(*) AS n FROM ops.applications "
        "WHERE submitted_at IS NOT NULL"
        + (f" AND {sub_clause}" if sub_clause else ""), sub_params
    )
    # Interview yield per channel: Omkar's priority metric.
    channels = _query(
        "SELECT source_snapshot AS channel, count(*) AS total, "
        "count(*) FILTER (WHERE submitted_at IS NOT NULL) AS submitted, "
        "count(*) FILTER (WHERE status IN ('replied','interviewing')) AS replied, "
        "count(*) FILTER (WHERE status = 'interviewing') AS interviewing "
        "FROM ops.applications " + where +
        "GROUP BY source_snapshot ORDER BY submitted DESC, total DESC",
        params,
    )
    for c in channels:
        base = c["submitted"] or 0
        c["reply_rate"] = round(100.0 * c["replied"] / base, 1) if base else None
        c["interview_rate"] = (
            round(100.0 * c["interviewing"] / base, 1) if base else None
        )
    return {
        "funnel": [(s, counts.get(s, 0)) for s in FUNNEL_STATUSES],
        "counts": counts,
        "submitted_today": (today or {}).get("n", 0),
        "needs_human": counts.get("needs_human", 0),
        "channels": channels,
        "selected_date": on_date.isoformat() if on_date else "all",
    }


def queue_jobs(status: str | None, on_date: date | None = None) -> list[dict]:
    sql = (
        "SELECT a.id AS application_id, a.status, a.skill_match_score, "
        "a.extra->>'match_score' AS match_extra, "
        "a.extra->'missing_skills' AS missing_skills, a.extra->>'notes' AS personal_notes, "
        "COALESCE(NULLIF(a.extra->>'gate_reason',''), NULLIF(array_to_string(a.gate_reasons, '; '),''), a.extra->>'gate_note', a.last_error_message) AS gate_reason, "
        "a.priority_score, a.submitted_at, a.needs_human_reason, "
        "j.title, j.company, j.location_raw, j.workplace_type, "
        "j.employment_type, j.salary_min, j.salary_max, j.salary_period, "
        "j.effective_posted_at, j.scraped_at, j.applicant_count, "
        "j.recruiter_email, j.apply_url, j.source, j.source_job_id, "
        "COALESCE(j.description_clean, j.description_raw) AS description, "
        "cp.known_sponsorship, cp.blocked_until, cp.block_reason, "
        "om.outreach_sent_at, om.outreach_status, om.outreach_to, "
        "om.follow_up_due_at, om.follow_up_count, om.follow_up_state, "
        "om.follow_up_sent_at "
        "FROM ops.applications a JOIN ops.job_postings j "
        "ON j.id = a.job_posting_id "
        "LEFT JOIN ops.company_policies cp "
        "ON cp.company_normalized = a.company_normalized "
        # Initial row only: a followup_1 row must not move the
        # "Emailed" timestamp; its state rides on the initial row.
        "LEFT JOIN LATERAL (SELECT o.sent_at AS outreach_sent_at, "
        "o.extra->>'status' AS outreach_status, o.to_address AS outreach_to, "
        "o.follow_up_due_at, o.follow_up_count, "
        "o.extra->>'follow_up_state' AS follow_up_state, "
        "o.extra->>'follow_up_sent_at' AS follow_up_sent_at "
        "FROM ops.outreach_messages o WHERE o.application_id = a.id "
        "AND o.direction = 'outbound' "
        "AND COALESCE(o.extra->>'kind', 'initial') = 'initial' "
        "ORDER BY o.sent_at DESC NULLS LAST LIMIT 1) om ON TRUE "
    )
    conditions, params = [], ()
    if status:
        conditions.append("a.status = %s")
        params += (status,)
    clause, date_params = _date_clause("j.scraped_at", on_date)
    if clause:
        conditions.append(clause)
        params += date_params
    if conditions:
        sql += "WHERE " + " AND ".join(conditions) + " "
    sql += "ORDER BY j.effective_posted_at DESC NULLS LAST, a.created_at DESC LIMIT 200"
    return _query(sql, params)


def queue_feed(status: str | None, on_date: date | None = None) -> list[dict]:
    sql = (
        "SELECT a.id AS application_id, a.status, a.skill_match_score, "
        "a.extra->>'match_score' AS match_extra, "
        "a.extra->'missing_skills' AS missing_skills, a.extra->>'notes' AS personal_notes, "
        "COALESCE(NULLIF(a.extra->>'gate_reason',''), NULLIF(array_to_string(a.gate_reasons, '; '),''), a.extra->>'gate_note', a.last_error_message) AS gate_reason, "
        "a.priority_score, a.submitted_at, a.needs_human_reason, "
        "f.extracted_title AS title, f.extracted_company AS company, "
        "f.extracted_location AS location_raw, f.author_name, "
        "f.author_headline, f.contact_email, f.has_email, f.post_url, "
        "f.posted_at AS effective_posted_at, f.scraped_at, "
        "f.engagement_likes, f.engagement_comments, "
        "f.post_text_raw AS description, "
        "cp.known_sponsorship, cp.blocked_until, cp.block_reason, "
        "om.outreach_sent_at, om.outreach_status, om.outreach_to, "
        "om.follow_up_due_at, om.follow_up_count, om.follow_up_state, "
        "om.follow_up_sent_at "
        "FROM ops.applications a JOIN ops.linkedin_feed_posts f "
        "ON f.id = a.feed_post_id "
        "LEFT JOIN ops.company_policies cp "
        "ON cp.company_normalized = a.company_normalized "
        # Initial row only: a followup_1 row must not move the
        # "Emailed" timestamp; its state rides on the initial row.
        "LEFT JOIN LATERAL (SELECT o.sent_at AS outreach_sent_at, "
        "o.extra->>'status' AS outreach_status, o.to_address AS outreach_to, "
        "o.follow_up_due_at, o.follow_up_count, "
        "o.extra->>'follow_up_state' AS follow_up_state, "
        "o.extra->>'follow_up_sent_at' AS follow_up_sent_at "
        "FROM ops.outreach_messages o WHERE o.application_id = a.id "
        "AND o.direction = 'outbound' "
        "AND COALESCE(o.extra->>'kind', 'initial') = 'initial' "
        "ORDER BY o.sent_at DESC NULLS LAST LIMIT 1) om ON TRUE "
    )
    conditions, params = [], ()
    if status:
        conditions.append("a.status = %s")
        params += (status,)
    clause, date_params = _date_clause("f.scraped_at", on_date)
    if clause:
        conditions.append(clause)
        params += date_params
    if conditions:
        sql += "WHERE " + " AND ".join(conditions) + " "
    sql += "ORDER BY f.posted_at DESC NULLS LAST, a.created_at DESC LIMIT 200"
    return _query(sql, params)


def needs_human_rows() -> list[dict]:
    return _query(
        "SELECT a.id AS application_id, a.status, a.company_normalized, "
        "a.title_snapshot, a.source_snapshot, a.needs_human_reason, "
        "a.last_error_code, a.last_error_message, a.updated_at, "
        "a.recipient_email, a.submit_url, "
        "a.extra->'needs_human_detail' AS needs_human_detail "
        "FROM ops.applications a "
        "WHERE a.status = 'needs_human' OR a.needs_human_reason IS NOT NULL "
        "ORDER BY a.updated_at DESC LIMIT 200"
    )


def application_detail(app_id: str) -> dict | None:
    app_row = _query_one(
        "SELECT * FROM ops.applications WHERE id = %s", (app_id,)
    )
    if not app_row:
        return None
    posting = feed = None
    if app_row.get("job_posting_id"):
        posting = _query_one(
            "SELECT * FROM ops.job_postings WHERE id = %s",
            (app_row["job_posting_id"],),
        )
    if app_row.get("feed_post_id"):
        feed = _query_one(
            "SELECT * FROM ops.linkedin_feed_posts WHERE id = %s",
            (app_row["feed_post_id"],),
        )
    artifact = None
    if app_row.get("resume_artifact_id"):
        artifact = _query_one(
            "SELECT id, file_name, sha256, file_size_bytes, page_count, "
            "template_version, rendered_at FROM ops.resume_artifacts "
            "WHERE id = %s",
            (app_row["resume_artifact_id"],),
        )
    outreach = _query(
        "SELECT direction, channel, to_address, cc_address, subject, "
        "body_preview, gmail_message_id, gmail_thread_id, sent_at, "
        "reply_received_at, follow_up_due_at, follow_up_count, "
        "extra->>'kind' AS kind, extra->>'follow_up_state' AS follow_up_state, "
        "extra->>'follow_up_sent_at' AS follow_up_sent_at "
        "FROM ops.outreach_messages "
        "WHERE application_id = %s ORDER BY sent_at NULLS LAST",
        (app_id,),
    )
    events = _query(
        "SELECT event_type, severity, actor, message, created_at "
        "FROM ops.events WHERE application_id = %s "
        "ORDER BY created_at DESC LIMIT 100",
        (app_id,),
    )
    interviews = _query(
        "SELECT stage, scheduled_at, timezone, interviewer_name, outcome "
        "FROM ops.interviews WHERE application_id = %s "
        "ORDER BY scheduled_at NULLS LAST",
        (app_id,),
    )
    return {
        "app": app_row, "posting": posting, "feed": feed,
        "artifact": artifact, "outreach": outreach,
        "events": events, "interviews": interviews,
        "form_answers_recorded":
            app_row.get("form_answers_snapshot") is not None,
        "form_answers": [
            {"field": str(k), "value": v if isinstance(v, str)
             else json.dumps(v, default=str)}
            for k, v in (app_row.get("form_answers_snapshot") or {}).items()
        ],
    }


def agent_health() -> dict:
    runs = _query(
        "SELECT DISTINCT ON (agent) agent, run_type, model_name, status, "
        "started_at, finished_at, heartbeat_at, items_attempted, "
        "items_succeeded, items_failed, items_needs_human, "
        "input_tokens, output_tokens, error_summary "
        "FROM ops.agent_runs ORDER BY agent, started_at DESC"
    )
    quotas = _query(
        "SELECT pool, window_type, window_start, window_end, status, "
        "tokens_used, token_budget_hint, weekly_burn_pct, "
        "expected_resume_at FROM ops.quota_windows "
        "WHERE status IN ('active','exhausted','resetting') "
        "ORDER BY window_end"
    )
    orphans = _query_one(
        "SELECT count(*) AS n FROM ops.applications "
        "WHERE claimed_by IS NOT NULL AND lease_expires_at < now()"
    )
    return {"runs": runs, "quotas": quotas,
            "lease_orphans": (orphans or {}).get("n", 0)}


# ---------------------------------------------------------------- pages
async def home(request: Request) -> HTMLResponse:
    on_date = parse_on_date(request.query_params.get("date"))
    return templates.TemplateResponse(
        request, "home.html",
        {"kpi": kpi_data(on_date), "rows": queue_jobs(None, on_date),
         "kind": "jobs",
         "selected_date": on_date.isoformat() if on_date else "all"},
    )


async def api_kpi(request: Request) -> JSONResponse:
    on_date = parse_on_date(request.query_params.get("date"))
    return JSONResponse(
        json.loads(json.dumps(kpi_data(on_date), default=str)))


async def queue_page(request: Request) -> HTMLResponse:
    kind = request.path_params["kind"]  # jobs | feed
    status = request.query_params.get("status") or None
    if status and status not in ALL_STATUSES:
        status = None
    on_date = parse_on_date(request.query_params.get("date"))
    rows = (queue_jobs(status, on_date) if kind == "jobs"
            else queue_feed(status, on_date))
    return templates.TemplateResponse(
        request, "queue.html",
        {"kind": kind, "rows": rows, "status": status,
         "statuses": ALL_STATUSES,
         "selected_date": on_date.isoformat() if on_date else "all"},
    )


async def needs_human_page(request: Request) -> HTMLResponse:
    rows = needs_human_rows()
    for r in rows:
        detail = r.get("needs_human_detail") or {}
        if isinstance(detail, str):
            try:
                detail = json.loads(detail)
            except ValueError:
                detail = {}
        r["reason_label"] = NEEDS_HUMAN_LABELS.get(
            r.get("needs_human_reason") or "",
            (r.get("needs_human_reason") or "Waiting on you")
            .replace("_", " "))
        r["blocker"] = detail.get("blocker") or r.get("last_error_message")
        r["human_question"] = detail.get("question")
        r["human_options"] = detail.get("options") or []
        r["section"] = classify_needs_human(r)
    sections = [
        {"key": key, "title": title, "desc": desc,
         "rows": [r for r in rows if r["section"] == key]}
        for key, title, desc in NEEDS_HUMAN_SECTIONS
    ]
    return templates.TemplateResponse(
        request, "needs_human.html", {"rows": rows, "sections": sections}
    )


async def needs_human_action(request: Request) -> Response:
    app_id = request.path_params["app_id"]
    action = request.path_params["action"]
    if action not in NEEDS_HUMAN_ACTIONS:
        return JSONResponse({"error": "unknown action"}, status_code=404)
    target = NEEDS_HUMAN_ACTIONS[action]
    form = await request.form()
    answer = str(form.get("answer", "")).strip()[:2000]
    confirmation = str(form.get("confirmation", "")).strip()[:500]
    pool = get_ops_dashboard_pool()
    with pool.connection() as conn:
        conn.row_factory = dict_row
        with conn.cursor() as cur:
            cur.execute(
                "SELECT needs_human_reason, "
                "extra->'needs_human_detail'->>'question' AS q "
                "FROM ops.applications WHERE id = %s", (app_id,))
            prior = cur.fetchone() or {}
            # Approve on a replied-under-review row keeps 'replied';
            # every action clears reason + lease. Only rows actually
            # awaiting a human move (idempotent double-tap = no-op).
            cur.execute(
                "UPDATE ops.applications SET "
                # Approve resumes: with a tailored artifact already
                # registered it must land resume_ready (claimable),
                # not gated (dead-end, Ridgeford Dec 29 loop).
                "status = CASE WHEN status = 'replied' AND %s = 'approve' "
                "THEN 'replied' "
                "WHEN %s = 'approve' AND resume_artifact_id IS NOT NULL "
                "THEN 'resume_ready' ELSE %s END, "
                "needs_human_reason = NULL, claimed_by = NULL, "
                # Completed = Omkar submitted it manually himself.
                "submitted_at = CASE WHEN %s = 'completed' "
                "THEN now() ELSE submitted_at END, "
                "submission_channel = CASE WHEN %s = 'completed' "
                "THEN 'external_ats' ELSE submission_channel END, "
                "confirmation_ref = CASE WHEN %s = 'completed' "
                "AND %s::text <> '' THEN %s::text "
                "ELSE confirmation_ref END, "
                # ::text casts required: jsonb_build_object is
                # variadic-any, untyped params raise
                # IndeterminateDatatype (Dec 30 approve 500).
                "extra = extra || jsonb_build_object("
                "'human_answer', %s::text, 'human_action', %s::text), "
                "claimed_at = NULL, lease_expires_at = NULL, "
                "updated_at = now() "
                "WHERE id = %s AND (status = 'needs_human' "
                "OR needs_human_reason IS NOT NULL) "
                "RETURNING id, status",
                (action, action, target, action, action, action,
                 confirmation, confirmation, answer, action, app_id),
            )
            row = cur.fetchone()
            if row and action == "approve" and is_bankable(
                    prior.get("needs_human_reason"), prior.get("q"), answer):
                # Canonical answer bank (Omkar Dec 30): a new question
                # answered once is auto-reused, never asked again.
                # Savepoint so a pre-019 database still approves.
                cur.execute("SAVEPOINT bank")
                try:
                    cur.execute(
                        "INSERT INTO ops.answer_bank (question_key, "
                        "question_text, answer, source_application_id) "
                        "VALUES (%s, %s, %s, %s) "
                        "ON CONFLICT (question_key) DO UPDATE SET "
                        "question_text = EXCLUDED.question_text, "
                        "answer = EXCLUDED.answer, "
                        "source_application_id = "
                        "EXCLUDED.source_application_id, "
                        "updated_at = now()",
                        (normalize_question(prior["q"]), prior["q"],
                         answer, app_id),
                    )
                    cur.execute("RELEASE SAVEPOINT bank")
                except Exception:
                    cur.execute("ROLLBACK TO SAVEPOINT bank")
                    logger.warning("answer bank upsert failed (019?)")
            if row:
                # Audit row; savepoint so a pre-016 database (no
                # INSERT grant yet) still records the decision.
                cur.execute("SAVEPOINT evt")
                try:
                    cur.execute(
                        "INSERT INTO ops.events (application_id, "
                        "event_type, actor, message, payload) VALUES "
                        "(%s, 'needs_human_action', 'omkar', %s, %s::jsonb)",
                        (app_id, f"dashboard {action}",
                         json.dumps({"action": action, "answer": answer,
                                     "new_status": row["status"]})),
                    )
                    cur.execute("RELEASE SAVEPOINT evt")
                except Exception:
                    cur.execute("ROLLBACK TO SAVEPOINT evt")
                    logger.warning("event insert failed (migration 016?)")
        conn.commit()
    if not row:
        return JSONResponse(
            {"error": "not awaiting human or not found"}, status_code=409
        )
    return RedirectResponse("/needs-human", status_code=303)


async def notes_save(request: Request) -> Response:
    """Persist Omkar's personal notes on the application (extra.notes).
    Auth wall already enforced; dashboard role holds UPDATE on
    ops.applications (migration 014)."""
    app_id = request.path_params["app_id"]
    form = await request.form()
    notes = str(form.get("notes", ""))[:4000]
    pool = get_ops_dashboard_pool()
    with pool.connection() as conn:
        conn.row_factory = dict_row
        with conn.cursor() as cur:
            cur.execute(
                "UPDATE ops.applications SET "
                "extra = jsonb_set(COALESCE(extra, '{}'::jsonb), "
                "'{notes}', to_jsonb(%s::text)), updated_at = now() "
                "WHERE id = %s RETURNING id",
                (notes, app_id),
            )
            row = cur.fetchone()
            if row:
                cur.execute("SAVEPOINT evt")
                try:
                    cur.execute(
                        "INSERT INTO ops.events (application_id, "
                        "event_type, actor, message, payload) VALUES "
                        "(%s, 'notes_updated', 'omkar', 'dashboard notes', "
                        "%s::jsonb)",
                        (app_id, json.dumps({"chars": len(notes)})),
                    )
                    cur.execute("RELEASE SAVEPOINT evt")
                except Exception:
                    cur.execute("ROLLBACK TO SAVEPOINT evt")
                    logger.warning("event insert failed (migration 016?)")
        conn.commit()
    if not row:
        return JSONResponse({"error": "not found"}, status_code=404)
    referer = request.headers.get("referer", "")
    target = "/"
    if referer:
        from urllib.parse import urlparse
        parsed = urlparse(referer)
        if parsed.path.startswith("/") and not parsed.path.startswith("//"):
            target = parsed.path + (f"?{parsed.query}" if parsed.query else "")
    return RedirectResponse(target, status_code=303)


async def detail_page(request: Request) -> HTMLResponse:
    detail = application_detail(request.path_params["app_id"])
    if not detail:
        return HTMLResponse("not found", status_code=404)
    return templates.TemplateResponse(request, "detail.html", detail)


async def agents_page(request: Request) -> HTMLResponse:
    return templates.TemplateResponse(
        request, "agents.html", {"health": agent_health()}
    )


async def artifact_download(request: Request) -> Response:
    row = _query_one(
        "SELECT id, file_name, storage_uri, sha256 "
        "FROM ops.resume_artifacts WHERE id = %s",
        (request.path_params["artifact_id"],),
    )
    if not row:
        return JSONResponse({"error": "artifact not found"}, status_code=404)
    try:
        data = load_verified_artifact(row)
    except ArtifactMissing:
        return JSONResponse({"error": "artifact file missing"}, status_code=404)
    except ArtifactMismatch:
        return JSONResponse({"error": "sha256 mismatch"}, status_code=409)
    return Response(
        data, media_type="application/pdf",
        headers={"Content-Disposition":
                 f'attachment; filename="{row["file_name"]}"'},
    )


async def api_backgrounds(request: Request) -> JSONResponse:
    """Glass Studio gallery: same built-ins + repo backgrounds as jobs."""
    from src.dashboard.app import api_backgrounds as _jobs_backgrounds
    return await _jobs_backgrounds(request)


async def api_upload_background(request: Request) -> JSONResponse:
    """Save-to-repo-gallery upload, behind the ops auth wall (session
    cookie). Reuses jobs validation/sanitizing via the undecorated
    handler; its bearer-token decorator is replaced by ops auth."""
    from src.dashboard.app import api_upload_background as _jobs_upload
    return await _jobs_upload.__wrapped__(request)


app = Starlette(
    routes=[
        Route("/healthz", healthz),
        Route("/login", login_get, methods=["GET"]),
        Route("/login", login_post, methods=["POST"]),
        Route("/logout", logout, methods=["POST"]),
        Route("/", home),
        Route("/api/kpi", api_kpi),
        Route("/queue/{kind}", queue_page),
        Route("/needs-human", needs_human_page),
        Route("/needs-human/{app_id}/{action}", needs_human_action,
              methods=["POST"]),
        Route("/applications/{app_id}", detail_page),
        Route("/applications/{app_id}/notes", notes_save,
              methods=["POST"]),
        Route("/agents", agents_page),
        Route("/artifacts/{artifact_id}", artifact_download),
        Route("/api/backgrounds", api_backgrounds, methods=["GET"]),
        Route("/api/backgrounds/upload", api_upload_background,
              methods=["POST"]),
        Mount("/static", app=StaticFiles(
            directory=str(BASE_DIR.parent / "dashboard" / "static")),
            name="static"),
    ],
)
app.add_middleware(AuthWallMiddleware)

# src/dashboard/app.py
import base64
import contextlib
import functools
import hmac
import io
import json
import logging
import os
import re
import tempfile
from datetime import date, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from urllib.parse import quote
from zoneinfo import ZoneInfo

from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import FileResponse, HTMLResponse, JSONResponse, Response
from starlette.routing import Mount, Route
from starlette.staticfiles import StaticFiles
from starlette.templating import Jinja2Templates

from src.core.config import settings
from src.core.database import get_db_connection
from src.dashboard.admin import admin_routes
from src.dashboard.market_chat import market_chat_stream_view, market_chat_view
from src.dashboard.portfolio_chat import (
    portfolio_chat_preflight,
    portfolio_chat_stream_view,
    portfolio_chat_view,
)
from src.dashboard.portfolio_contact import ensure_contact_requests_table

logger = logging.getLogger("de-job-intelligence.dashboard")

# Near top of src/dashboard/app.py
BASE_DIR = Path(__file__).resolve().parent
PROJECT_ROOT = BASE_DIR.parent.parent
TEMPLATES_DIR = BASE_DIR / "templates"
STATIC_DIR = BASE_DIR / "static"
BACKGROUNDS_DIR = STATIC_DIR / "backgrounds"
BACKGROUNDS_DIR.mkdir(parents=True, exist_ok=True)
SCREENSHOTS_DIR = PROJECT_ROOT / "data" / "screenshots"
SCREENSHOTS_DIR.mkdir(parents=True, exist_ok=True)

templates = Jinja2Templates(directory=str(TEMPLATES_DIR))


def _has_write_auth(request: Request) -> bool:
    """Bearer-token check for dashboard write endpoints.

    Reuses ADMIN_API_TOKEN (same secret as the /api/admin/* diagnostics API).
    Fail-closed: when the token is unset, no write is authorized.
    """
    token = settings.ADMIN_API_TOKEN
    if not token:
        return False
    auth = request.headers.get("authorization", "")
    scheme, _, credential = auth.partition(" ")
    if scheme.lower() != "bearer" or not credential:
        return False
    return hmac.compare_digest(credential, token)


def _require_write_auth(handler):
    """Decorator: reject unauthenticated callers of mutating endpoints."""

    @functools.wraps(handler)
    async def wrapper(request: Request) -> JSONResponse:
        if not _has_write_auth(request):
            return JSONResponse(
                {
                    "success": False,
                    "error": "Authentication required. Log in to perform this action.",
                },
                status_code=401,
            )
        return await handler(request)

    return wrapper


def redact_job_for_public(job: dict) -> dict:
    """Strips private job state for unauthenticated readers.

    The dashboard link is public, so anything revealing Omkar's own
    actions or notes stays behind the dashboard token: personal notes,
    the visa/sponsorship analysis, and the applied state (status,
    pipeline status, applied timestamp). Public fields (title, company,
    fit, description, AI notes) are untouched. A non-'saved' status
    becomes None so the frontend renders a locked badge instead of
    inventing a neutral value.
    """
    job = dict(job)
    job["personal_notes"] = ""
    job["sponsorship"] = None
    job["apply_status"] = None
    job["applied_at"] = None
    if job.get("status") != "saved":
        job["status"] = None
    return job


def redact_alert_for_public(alert: dict) -> dict:
    """Strips the WhatsApp message body for unauthenticated readers.

    The alert list itself stays public; opening a message needs the token.
    """
    alert = dict(alert)
    alert["whatsapp_raw"] = None
    # Follow-up/reply state is private: visible only after login.
    alert["follow_up_sent_at"] = None
    alert["replied_at"] = None
    return alert


def redact_application_for_public(app: dict) -> dict:
    """Strips private application state for unauthenticated readers.

    Sprint 2, Batch 5: /api/applications carries the same public
    field-stripping as /api/jobs (PR #50). The showcase fields (title,
    company, location, job URL, fit score) and the aggregate stats
    stay public; everything revealing Omkar's own application state
    goes behind the dashboard token: the pipeline status, the applied
    timestamp, his agent notes, the review-screenshot link, the manual
    application details (portal, recruiter, rate, notes), and the
    engine tracker (already None for public readers at build time;
    listed here so this function is the complete public contract).
    A None apply_status makes the frontend render a locked badge
    instead of inventing a neutral value (same pattern as /api/jobs).

    KNOWN LIMIT (not fixed here): the review screenshots themselves
    are served by the public /screenshots StaticFiles mount with
    guessable filenames ({job_id}_review.png). Stripping the URL
    from this API removes the clickable link, but anyone who knows
    the naming scheme can still fetch a screenshot directly. Gating
    the mount needs a cookie or signed-URL mechanism (an <img> tag
    cannot send the bearer header), so that is a separate design
    decision, not part of this batch.
    """
    app = dict(app)
    app["apply_status"] = None
    app["applied_at"] = None
    app["apply_notes"] = ""
    app["screenshot_url"] = None
    app["manual_application"] = None
    app["engine_tracker"] = None
    return app


def serialize_for_json(obj):
    """Recursively serializes timestamps and decimals for JSON transport."""
    if isinstance(obj, (datetime, date)):
        return obj.isoformat()
    if isinstance(obj, Decimal):
        return float(obj)
    if isinstance(obj, dict):
        return {k: serialize_for_json(v) for k, v in obj.items()}
    if isinstance(obj, list):
        return [serialize_for_json(i) for i in obj]
    return obj


_LLM_LINK_HEADER = (
    '<https://jobs.sriomkar.com/llms.txt>; rel="alternate"; type="text/plain", '
    '<https://jobs.sriomkar.com/llms-full.txt>; rel="alternate"; type="text/markdown"'
)


def _parse_accept_quality(accept_header: str, target_type: str) -> float:
    best = -1.0
    for raw_range in accept_header.split(","):
        part = raw_range.strip().lower()
        if not part:
            continue
        segments = [seg.strip() for seg in part.split(";")]
        if segments[0] != target_type:
            continue
        q = 1.0
        for param in segments[1:]:
            if param.startswith("q="):
                try:
                    q = float(param[2:])
                except ValueError:
                    pass
        if q > best:
            best = q
    return best


def _prefers_markdown(accept_header: str) -> bool:
    if not accept_header:
        return False
    lower = accept_header.lower()
    if "text/markdown" not in lower:
        return False
    md_q = _parse_accept_quality(lower, "text/markdown")
    if md_q <= 0:
        return False
    html_q = _parse_accept_quality(lower, "text/html")
    return html_q < 0 or md_q >= html_q


async def dashboard_view(request: Request) -> Response:
    """Renders the main dashboard shell (or Markdown llms-full.txt for AI agents)."""
    if _prefers_markdown(request.headers.get("accept", "")):
        llms_full = STATIC_DIR / "llms-full.txt"
        if llms_full.exists():
            content = "" if request.method == "HEAD" else llms_full.read_text(encoding="utf-8")
            return Response(
                content=content,
                media_type="text/markdown; charset=utf-8",
                headers={
                    "Vary": "Accept",
                    "Link": _LLM_LINK_HEADER,
                    "X-Content-Source": "llms-full.txt",
                    "Access-Control-Allow-Origin": "*",
                    "Cache-Control": "public, max-age=3600",
                },
            )

    category = request.query_params.get("category", "data_engineering")
    response = templates.TemplateResponse(
        request,
        "dashboard.html",
        {"current_category": category},
    )
    existing_vary = response.headers.get("Vary")
    response.headers["Vary"] = f"{existing_vary}, Accept" if existing_vary else "Accept"
    response.headers.append("Link", _LLM_LINK_HEADER)
    return response


async def applications_view(request: Request) -> HTMLResponse:
    """Renders the Human-in-the-Loop Application Review Queue."""
    return templates.TemplateResponse(
        request,
        "applications.html",
        {},
    )


async def logs_view(request: Request) -> HTMLResponse:
    """Renders the token-gated service log viewer.

    The page shell is public like other reads; the log data itself stays
    behind the /api/admin/* Bearer-token check, and the page redirects to
    /login when no dashboard token is in sessionStorage.
    """
    return templates.TemplateResponse(
        request,
        "logs.html",
        {},
    )


async def api_applications(request: Request) -> JSONResponse:
    """Returns application review records and high-level status counts."""
    status_filter = request.query_params.get("status", "ALL")
    # Tracker detail is private: only logged-in readers see it (PR #50
    # gating). Public readers get engine_tracker=None on every row.
    authed = _has_write_auth(request)

    query = """
        SELECT 
            job_id, title, company, location, job_url, fit_score,
            apply_status, applied_at, review_screenshot_path, apply_notes, saved_at,
            metadata
        FROM saved_jobs
        WHERE (%s = 'ALL' OR apply_status = %s)
          AND (apply_status IS NOT NULL AND apply_status != 'IDLE')
        ORDER BY applied_at DESC NULLS LAST, saved_at DESC;
    """

    counts_query = """
        SELECT 
            COUNT(*) FILTER (WHERE apply_status = 'PENDING_REVIEW') AS pending,
            COUNT(*) FILTER (WHERE apply_status = 'QUEUED') AS queued,
            COUNT(*) FILTER (WHERE apply_status = 'SUBMITTED') AS submitted,
            COUNT(*) FILTER (WHERE apply_status = 'FAILED') AS failed,
            COUNT(*) FILTER (WHERE apply_status = 'MANUAL') AS manual
        FROM saved_jobs;
    """

    applications = []
    stats = {"pending": 0, "queued": 0, "submitted": 0, "failed": 0, "manual": 0}

    try:
        with get_db_connection() as conn, conn.cursor() as cur:
            cur.execute(counts_query)
            counts_row = cur.fetchone()
            if counts_row:
                stats = {k: int(v or 0) for k, v in dict(counts_row).items()}

            cur.execute(query, (status_filter, status_filter))
            rows = cur.fetchall()

            for row in rows:
                r_dict = dict(row)
                # Surface ONLY the manual-application details: the rest of
                # metadata (personal notes etc.) stays out of this response,
                # since this page is not behind the token gate.
                raw_meta = r_dict.get("metadata")
                if isinstance(raw_meta, str):
                    try:
                        meta = json.loads(raw_meta)
                    except Exception:
                        meta = {}
                elif isinstance(raw_meta, dict):
                    meta = raw_meta
                else:
                    meta = {}
                manual_application = meta.get("manual_application")
                screenshot = r_dict.get("review_screenshot_path")

                # Verify file actually exists on disk before generating URL
                has_valid_file = False
                screenshot_filename = None
                if screenshot:
                    p = Path(screenshot)
                    screenshot_filename = p.name
                    if p.exists() or (SCREENSHOTS_DIR / screenshot_filename).exists():
                        has_valid_file = True

                applications.append(
                    {
                        "job_id": r_dict.get("job_id"),
                        "title": r_dict.get("title") or "Untitled",
                        "company": r_dict.get("company") or "Unknown Company",
                        "location": r_dict.get("location") or "Remote",
                        "job_url": r_dict.get("job_url") or "#",
                        "fit_score": r_dict.get("fit_score") or 0,
                        "apply_status": r_dict.get("apply_status") or "IDLE",
                        "applied_at": serialize_for_json(r_dict.get("applied_at")),
                        "screenshot_url": f"/screenshots/{screenshot_filename}"
                        if has_valid_file
                        else None,
                        "apply_notes": r_dict.get("apply_notes") or "No notes available.",
                        "manual_application": manual_application,
                        "engine_tracker": meta.get("engine_tracker") if authed else None,
                    }
                )
    except Exception as exc:
        logger.error(f"Error querying /api/applications: {exc}", exc_info=True)
        return JSONResponse({"stats": stats, "applications": []}, status_code=500)

    # Sprint 2, Batch 5: public readers get the showcase fields only.
    # The stats are aggregate counts (already public on /engine-progress).
    if not authed:
        applications = [redact_application_for_public(a) for a in applications]
    return JSONResponse({"stats": stats, "applications": applications})


@_require_write_auth
async def api_update_application_status(request: Request) -> JSONResponse:
    """Updates apply_status (e.g. SUBMITTED, QUEUED, DISMISSED) for a job."""
    try:
        data = await request.json()
        job_id = data.get("job_id")
        new_status = data.get("status")
        notes = data.get("notes")

        if not job_id or not new_status:
            return JSONResponse(
                {"status": "error", "message": "job_id and status are required"}, status_code=400
            )

        query = """
            UPDATE saved_jobs 
            SET apply_status = %s,
                apply_notes = COALESCE(%s, apply_notes)
            WHERE job_id = %s;
        """
        with get_db_connection() as conn, conn.cursor() as cur:
            cur.execute(query, (new_status, notes, job_id))
            conn.commit()

        return JSONResponse({"status": "success", "message": f"Updated {job_id} to '{new_status}'"})
    except Exception as exc:
        logger.error(f"Error updating application status: {exc}", exc_info=True)
        return JSONResponse({"status": "error", "message": str(exc)}, status_code=500)


def _escape_like(value: str) -> str:
    """Escape SQL LIKE wildcards so query params match literally."""
    return value.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


async def api_jobs(request: Request) -> JSONResponse:
    """Returns jobs with isolated AI evaluation notes and metadata personal notes.

    Unauthenticated readers get the showcase fields only; personal notes,
    visa, and applied state need the dashboard token (redact_job_for_public).

    Paginated with keyset cursors: pass `limit` (default 50 when present,
    clamped to 1..100) to get `{jobs, next_cursor, has_more}` newest-first;
    pass `cursor` (from a previous page's `next_cursor`) for the next page.
    Without `limit`, the legacy full-list array is returned unchanged, so
    existing consumers keep working. Newly ingested jobs appear on refresh,
    not mid-paging (keyset stability).
    """
    category = request.query_params.get("category", "data_engineering")
    limit, cursor_saved_at, cursor_job_id = _jobs_page_params(request)
    keyset_sql, keyset_params = _jobs_keyset_clause(cursor_saved_at, cursor_job_id)

    params: list = [f"%{_escape_like(category)}%", *keyset_params]
    query = """
        SELECT job_id, title, company, location, employment_type, sponsorship,
               fit_score, status, metadata, job_url, saved_at, notes, applied_at,
               apply_status, description
        FROM saved_jobs
        WHERE job_category ILIKE %s ESCAPE '\\'
    """
    query += keyset_sql
    query += """
        ORDER BY saved_at DESC NULLS LAST, job_id DESC
    """
    if limit is not None:
        query += " LIMIT %s"
        params.append(limit + 1)

    jobs = []
    try:
        with get_db_connection() as conn, conn.cursor() as cur:
            cur.execute(query, tuple(params))
            rows = cur.fetchall()
            has_more = limit is not None and len(rows) > limit
            if has_more:
                rows = rows[:limit]

            for row in rows:
                meta = row.get("metadata") or {}
                if isinstance(meta, str):
                    try:
                        meta = json.loads(meta)
                    except Exception:
                        meta = {}

                date_val = meta.get("date_posted")
                if not date_val or date_val == "N/A":
                    date_val = (
                        str(row.get("saved_at")).split(" ")[0]
                        if row.get("saved_at")
                        else "Recently"
                    )

                ai_notes = row.get("notes") or "No AI notes generated."
                personal_notes = meta.get("personal_notes", "")

                # Strip HTML from the stored description (JobSpy scrapes raw
                # posting HTML) and cap it — the card shows it collapsed.
                raw_desc = row.get("description") or ""
                desc_text = re.sub(r"<[^>]+>", " ", raw_desc)
                desc_text = re.sub(r"\s+", " ", desc_text).strip()[:3000]

                jobs.append(
                    {
                        "job_id": row.get("job_id") or "N/A",
                        "title": row.get("title") or "Untitled",
                        "company": row.get("company") or "Unknown Company",
                        "location": row.get("location") or "Remote",
                        "employment_type": row.get("employment_type") or "Unknown",
                        "sponsorship": row.get("sponsorship") or "Not Mentioned",
                        "fit_score": row.get("fit_score") or "0",
                        "status": row.get("status") or "saved",
                        "apply_status": row.get("apply_status") or "IDLE",
                        "applied_at": serialize_for_json(row.get("applied_at")),
                        "metadata": serialize_for_json(meta),
                        "date_posted": date_val,
                        "job_url": row.get("job_url") or "#",
                        "saved_at": serialize_for_json(row.get("saved_at")),
                        "ai_notes": ai_notes,
                        "personal_notes": personal_notes,
                        "description": desc_text,
                    }
                )
    except Exception as exc:
        logger.error(f"Error querying /api/jobs: {exc}", exc_info=True)
        if limit is not None:
            return JSONResponse(
                {"jobs": [], "next_cursor": None, "has_more": False}, status_code=500
            )
        return JSONResponse([], status_code=500)

    if not _has_write_auth(request):
        # _has_write_auth doubles as the logged-in check here: same token,
        # read-only use. Public readers get the showcase fields only.
        jobs = [redact_job_for_public(job) for job in jobs]

    if limit is None:
        return JSONResponse(jobs)

    next_cursor = None
    if has_more and rows:
        next_cursor = _encode_jobs_cursor(
            serialize_for_json(rows[-1].get("saved_at")), rows[-1].get("job_id")
        )
    return JSONResponse({"jobs": jobs, "next_cursor": next_cursor, "has_more": has_more})


# Keyset pagination for /api/jobs (newest-first, 50 per page by default).
# job_id is unique (ON CONFLICT (job_id) DO NOTHING), so (saved_at, job_id)
# is a stable keyset even though many rows share one insert timestamp
# (CURRENT_TIMESTAMP is per-transaction). Rows with NULL saved_at sort last
# (NULLS LAST) and are handled explicitly below.
JOBS_PAGE_SIZE_DEFAULT = 50
JOBS_PAGE_SIZE_MAX = 100
JOBS_PAGINATION_INDEX_SQL = (
    "CREATE INDEX IF NOT EXISTS idx_saved_jobs_category_saved_at "
    "ON saved_jobs (job_category, saved_at DESC NULLS LAST, job_id DESC)"
)


def _encode_jobs_cursor(saved_at_iso, job_id) -> str:
    """Opaque page cursor: the last returned row's (saved_at, job_id) pair."""
    payload = json.dumps({"saved_at": saved_at_iso, "job_id": job_id})
    return base64.urlsafe_b64encode(payload.encode()).decode().rstrip("=")


def _decode_jobs_cursor(cursor: str):
    """Decodes a cursor to (saved_at datetime|None, job_id str|None).

    Invalid cursors fail open to the first page (None, None) instead of
    erroring, so a stale bookmarked cursor never breaks the list.
    """
    try:
        padded = cursor + "=" * (-len(cursor) % 4)
        data = json.loads(base64.urlsafe_b64decode(padded).decode())
        saved_at_raw = data.get("saved_at")
        saved_at = (
            datetime.fromisoformat(saved_at_raw).replace(tzinfo=None)
            if saved_at_raw
            else None
        )
        job_id = data.get("job_id")
        if not job_id:
            return None, None
        return saved_at, job_id
    except Exception:
        return None, None


def _jobs_page_params(request: Request):
    """Parses limit/cursor query params. Returns (limit|None, saved_at, job_id).

    limit None means the legacy unpaginated response (no `limit` param given).
    """
    raw_limit = request.query_params.get("limit")
    if raw_limit is None:
        return None, None, None
    try:
        limit = int(raw_limit)
    except (TypeError, ValueError):
        limit = JOBS_PAGE_SIZE_DEFAULT
    limit = max(1, min(JOBS_PAGE_SIZE_MAX, limit))
    raw_cursor = request.query_params.get("cursor")
    saved_at, job_id = _decode_jobs_cursor(raw_cursor) if raw_cursor else (None, None)
    return limit, saved_at, job_id


def _jobs_keyset_clause(saved_at, job_id):
    """WHERE fragment + params selecting rows sorting after the cursor in
    (saved_at DESC NULLS LAST, job_id DESC) order."""
    if job_id is None:
        return "", ()
    if saved_at is None:
        return "AND saved_at IS NULL AND job_id < %s", (job_id,)
    return (
        "AND (saved_at < %s OR (saved_at = %s AND job_id < %s) OR saved_at IS NULL)",
        (saved_at, saved_at, job_id),
    )


def _ensure_jobs_pagination_index():
    """Best-effort: create the keyset-pagination index so /api/jobs pages
    stay fast as saved_jobs grows. Never blocks startup: any failure (e.g.
    the DB user lacks CREATE rights) is logged and the dashboard serves
    normally — pagination works without the index, just slower at large
    table sizes. CI deploy does not run migrations, so this is what actually
    lands the index; migrations/003_* records it (plus a manual fallback)."""
    try:
        with get_db_connection() as conn, conn.cursor() as cur:
            cur.execute(JOBS_PAGINATION_INDEX_SQL)
            conn.commit()
    except Exception as exc:
        logger.warning(f"Jobs pagination index not created (serving without it): {exc}")


@_require_write_auth
async def api_update_job_notes(request: Request) -> JSONResponse:
    """Updates ONLY the personal_notes key inside the metadata JSON column."""
    try:
        data = await request.json()
        job_id = data.get("job_id")
        new_personal_notes = data.get("notes", "")

        with get_db_connection() as conn, conn.cursor() as cur:
            cur.execute("SELECT metadata FROM saved_jobs WHERE job_id = %s;", (job_id,))
            row = cur.fetchone()
            if not row:
                return JSONResponse(
                    {"status": "error", "message": "Job not found"}, status_code=404
                )

            meta = row.get("metadata") if isinstance(row, dict) else row[0]
            if isinstance(meta, str):
                try:
                    meta = json.loads(meta)
                except Exception:
                    meta = {}
            elif not isinstance(meta, dict):
                meta = {}

            meta["personal_notes"] = new_personal_notes

            cur.execute(
                "UPDATE saved_jobs SET metadata = %s WHERE job_id = %s;",
                (json.dumps(meta), job_id),
            )
            conn.commit()

        return JSONResponse(
            {"status": "success", "message": f"Updated metadata personal notes for {job_id}"}
        )
    except Exception as exc:
        logger.error(f"Error updating metadata personal notes: {exc}", exc_info=True)
        return JSONResponse({"status": "error", "message": str(exc)}, status_code=500)


@_require_write_auth
async def api_update_job_status(request: Request) -> JSONResponse:
    """Marks a job applied (or another status) from the dashboard.

    Writes BOTH the legacy display column `status` (read by dashboard UI) and
    the worker state-machine column `apply_status` so the two can never
    disagree. See MIGRATION_NOTES.md.

    The dashboard button is the manual path: marking 'applied' records
    apply_status='MANUAL' (never 'SUBMITTED', which is reserved for engine
    submissions), so the review pool stops mixing his applications with
    the engine's. Optional `application` details (portal, work_type,
    recruiter, rate, notes) are merged into metadata JSON — no migration
    needed — and surface on both dashboards.
    """
    try:
        data = await request.json()
        job_id = data.get("job_id")
        new_status = data.get("status", "applied")
        details = data.get("application") or {}
        details = {k: v for k, v in details.items() if v} if isinstance(details, dict) else {}

        with get_db_connection() as conn, conn.cursor() as cur:
            if new_status.lower() == "applied":
                cur.execute(
                    "SELECT metadata FROM saved_jobs WHERE job_id = %s;", (job_id,)
                )
                row = cur.fetchone()
                meta = None
                if row:
                    meta = row.get("metadata") if isinstance(row, dict) else row[0]
                    if isinstance(meta, str):
                        try:
                            meta = json.loads(meta)
                        except Exception:
                            meta = {}
                    elif not isinstance(meta, dict):
                        meta = {}
                    if details:
                        meta["manual_application"] = details
                if meta is not None:
                    cur.execute(
                        "UPDATE saved_jobs SET status = %s, apply_status = 'MANUAL', "
                        "applied_at = CURRENT_TIMESTAMP, metadata = %s WHERE job_id = %s;",
                        (new_status, json.dumps(meta), job_id),
                    )
                else:
                    cur.execute(
                        "UPDATE saved_jobs SET status = %s, apply_status = 'MANUAL', "
                        "applied_at = CURRENT_TIMESTAMP WHERE job_id = %s;",
                        (new_status, job_id),
                    )
            else:
                cur.execute(
                    "UPDATE saved_jobs SET status = %s, apply_status = %s, "
                    "applied_at = NULL WHERE job_id = %s;",
                    (new_status, new_status.upper(), job_id),
                )
            conn.commit()
        return JSONResponse(
            {"status": "success", "message": f"Updated job {job_id} to '{new_status}'"}
        )
    except Exception as exc:
        logger.error(f"Error updating job status: {exc}", exc_info=True)
        return JSONResponse({"status": "error", "message": str(exc)}, status_code=500)


# ---------------------------------------------------------------------------
# Friday-engine progress tracker.
#
# The Friday-first apply engine finds roles by browsing Omkar's own
# LinkedIn/Indeed sessions (notifications, recommendations, profile-filtered
# searches) instead of the JobSpy-scraped pipeline feed, then filters JDs,
# picks a top 5, tailors resumes, drafts cover letters, and messages
# recruiters. This tracker records each pursued role's progress so he can
# see what is working and improve the next applications.
#
# Storage follows the MANUAL-lane precedent: one `engine_tracker` key
# inside the existing metadata JSON column — no migration. A tracker row
# may be a pipeline job (existing saved_jobs row) or a browser-found role
# (upserted as a minimal row with job_category='friday_engine', which
# never matches the data_engineering/devops feeds, so it cannot pollute
# the main jobs views).
#
# Gating follows PR #50: tracker detail (recruiter, response content,
# rejection reasons) is private. Unauthenticated reads of
# /api/engine-progress get stage counts only; /api/applications carries
# the tracker only for logged-in readers. Writes need the Bearer token
# via @_require_write_auth, same as every other mutating endpoint.
# ---------------------------------------------------------------------------

ENGINE_TRACKER_STAGES = (
    "picked",
    "sponsorship-checked",
    "tailored",
    "applied",
    "recruiter-contacted",
    "responded",
    "rejected",
    "offer",
)

ENGINE_TRACKER_PORTALS = (
    "Indeed",
    "Dice",
    "LinkedIn-discovery",
    "career page",
    "recruiter",
)

ENGINE_TRACKER_OUTCOMES = ("open", "responded", "rejected", "offer")

ENGINE_TRACKER_FIELDS = (
    "source_portal",
    "stage",
    "resume_version",
    "cover_letter",
    "recruiter",
    "recruiter_contacted_at",
    "response",
    "responded_at",
    "outcome",
    "rejection_reason",
)


def _parse_metadata(raw) -> dict:
    """Parses a metadata column value (dict, JSON string, or other)."""
    if isinstance(raw, dict):
        return raw
    if isinstance(raw, str):
        try:
            parsed = json.loads(raw)
            return parsed if isinstance(parsed, dict) else {}
        except Exception:
            return {}
    return {}


def _sanitize_tracker(payload) -> dict:
    """Whitelists tracker fields and validates the enums.

    Raises ValueError on an unknown stage, portal, or outcome. Empty
    strings/None are dropped (so sending "" clears a field); cover_letter
    is coerced to bool and False is kept, since "no cover letter" is a
    meaningful value, not an absence.
    """
    if not isinstance(payload, dict):
        raise ValueError("tracker must be an object")
    clean = {}
    for field in ENGINE_TRACKER_FIELDS:
        if field not in payload:
            continue
        value = payload[field]
        if field == "cover_letter":
            clean[field] = bool(value)
            continue
        if value is None or value == "":
            continue
        clean[field] = value
    stage = clean.get("stage")
    if stage is not None and stage not in ENGINE_TRACKER_STAGES:
        raise ValueError(
            f"unknown stage '{stage}'; expected one of {', '.join(ENGINE_TRACKER_STAGES)}"
        )
    portal = clean.get("source_portal")
    if portal is not None and portal not in ENGINE_TRACKER_PORTALS:
        raise ValueError(
            f"unknown source_portal '{portal}'; expected one of {', '.join(ENGINE_TRACKER_PORTALS)}"
        )
    outcome = clean.get("outcome")
    if outcome is not None and outcome not in ENGINE_TRACKER_OUTCOMES:
        raise ValueError(
            f"unknown outcome '{outcome}'; expected one of {', '.join(ENGINE_TRACKER_OUTCOMES)}"
        )
    return clean


def _tracker_outcome(stage, outcome):
    """Derives outcome from stage when the caller did not set one."""
    if outcome:
        return outcome
    if stage == "rejected":
        return "rejected"
    if stage == "offer":
        return "offer"
    if stage == "responded":
        return "responded"
    return "open"


async def api_engine_progress(request: Request) -> JSONResponse:
    """Returns Friday-engine tracked roles and stage counts.

    Authenticated readers get full tracker detail; public readers get
    stage counts only (no per-role rows, so recruiter/response/rejection
    detail never leaks to the showcase view).
    """
    stage_filter = request.query_params.get("stage", "ALL")
    authed = _has_write_auth(request)

    query = """
        SELECT job_id, title, company, location, job_url, fit_score,
               apply_status, applied_at, saved_at, metadata
        FROM saved_jobs
        WHERE metadata IS NOT NULL;
    """
    roles = []
    stage_counts = {stage: 0 for stage in ENGINE_TRACKER_STAGES}
    try:
        with get_db_connection() as conn, conn.cursor() as cur:
            cur.execute(query)
            rows = cur.fetchall()
    except Exception as exc:
        logger.error(f"Error querying /api/engine-progress: {exc}", exc_info=True)
        return JSONResponse({"stage_counts": stage_counts, "roles": []}, status_code=500)

    for row in rows:
        r_dict = dict(row)
        meta = _parse_metadata(r_dict.get("metadata"))
        tracker = meta.get("engine_tracker")
        if not isinstance(tracker, dict):
            continue
        stage = tracker.get("stage") or "picked"
        if stage in stage_counts:
            stage_counts[stage] += 1
        if not authed:
            continue
        if stage_filter != "ALL" and stage != stage_filter:
            continue
        roles.append(
            {
                "job_id": r_dict.get("job_id"),
                "title": r_dict.get("title") or "Untitled",
                "company": r_dict.get("company") or "Unknown Company",
                "location": r_dict.get("location") or "Remote",
                "job_url": r_dict.get("job_url") or "#",
                "fit_score": r_dict.get("fit_score") or 0,
                "apply_status": r_dict.get("apply_status") or "IDLE",
                "applied_at": serialize_for_json(r_dict.get("applied_at")),
                "engine_tracker": tracker,
            }
        )

    # Newest tracker activity first; rows without updated_at sort last.
    roles.sort(key=lambda r: r["engine_tracker"].get("updated_at") or "", reverse=True)
    if not authed:
        return JSONResponse({"stage_counts": stage_counts, "roles": []})
    return JSONResponse({"stage_counts": stage_counts, "roles": roles})


def _finops_json_list(value):
    """Coerce a json_agg column to a list. psycopg returns parsed JSON,
    but mocks and older drivers may return a string, so accept both."""
    if value is None:
        return []
    if isinstance(value, str):
        try:
            parsed = json.loads(value)
        except Exception:
            return []
        return parsed if isinstance(parsed, list) else []
    return value if isinstance(value, list) else []


def _finops_money(value):
    """Coerce a NUMERIC cost to a JSON-safe float, rounded to 6 places."""
    try:
        return round(float(value or 0), 6)
    except (TypeError, ValueError):
        return 0.0


async def api_finops(request: Request) -> JSONResponse:
    """LLM cost & failover telemetry, aggregated from the telemetry ledger.

    Reframed from the Sprint 1 spec ("Cost per Application"): the apply
    engine is dormant, so there is no per-application cost to show. What
    the ledger actually records is every LLM call the platform makes
    (market chat, portfolio chat, tailoring, queue) with provider, model,
    tokens, cost, and failover state. This endpoint serves aggregates
    only — no per-call rows, no job_ids, no error text — so it is safe
    for the public showcase view. A single query keeps the endpoint
    trivially testable (one fetchone) and cheap on the reader.
    """
    query = """
        SELECT
            (SELECT count(*) FROM scout.llm_telemetry_ledger) AS total_calls,
            (SELECT coalesce(sum(estimated_cost_usd), 0)
             FROM scout.llm_telemetry_ledger) AS total_cost_usd,
            (SELECT count(*) FROM scout.llm_telemetry_ledger
             WHERE fallback_triggered) AS fallbacks,
            (SELECT count(*) FROM scout.llm_telemetry_ledger
             WHERE status = 'error') AS errors,
            (SELECT min(created_at) FROM scout.llm_telemetry_ledger) AS first_call_at,
            (SELECT max(created_at) FROM scout.llm_telemetry_ledger) AS last_call_at,
            (SELECT coalesce(json_agg(t), '[]'::json) FROM (
                SELECT provider, model, count(*) AS calls,
                       coalesce(sum(estimated_cost_usd), 0) AS cost_usd,
                       count(*) FILTER (WHERE fallback_triggered) AS fallbacks
                FROM scout.llm_telemetry_ledger
                GROUP BY provider, model ORDER BY calls DESC
            ) t) AS by_model,
            (SELECT coalesce(json_agg(t), '[]'::json) FROM (
                SELECT fallback_reason AS reason, count(*) AS calls
                FROM scout.llm_telemetry_ledger
                WHERE fallback_triggered
                GROUP BY fallback_reason ORDER BY calls DESC
            ) t) AS by_fallback_reason,
            (SELECT coalesce(json_agg(t), '[]'::json) FROM (
                SELECT to_char(created_at::date, 'YYYY-MM-DD') AS day,
                       count(*) AS calls,
                       coalesce(sum(estimated_cost_usd), 0) AS cost_usd,
                       count(*) FILTER (WHERE fallback_triggered) AS fallbacks
                FROM scout.llm_telemetry_ledger
                GROUP BY created_at::date ORDER BY day DESC LIMIT 30
            ) t) AS daily
    """
    empty = {
        "total_calls": 0,
        "total_cost_usd": 0.0,
        "fallbacks": 0,
        "errors": 0,
        "first_call_at": None,
        "last_call_at": None,
        "by_model": [],
        "by_fallback_reason": [],
        "daily": [],
    }
    try:
        with get_db_connection() as conn, conn.cursor() as cur:
            cur.execute(query)
            row = cur.fetchone()
    except Exception as exc:
        logger.error(f"Error querying /api/finops: {exc}", exc_info=True)
        return JSONResponse(empty, status_code=500)
    if not isinstance(row, dict):
        return JSONResponse(empty)
    by_model = [
        {
            "provider": m.get("provider"),
            "model": m.get("model"),
            "calls": int(m.get("calls") or 0),
            "cost_usd": _finops_money(m.get("cost_usd")),
            "fallbacks": int(m.get("fallbacks") or 0),
        }
        for m in _finops_json_list(row.get("by_model"))
        if isinstance(m, dict)
    ]
    by_reason = [
        {"reason": r.get("reason"), "calls": int(r.get("calls") or 0)}
        for r in _finops_json_list(row.get("by_fallback_reason"))
        if isinstance(r, dict)
    ]
    daily = [
        {
            "day": d.get("day"),
            "calls": int(d.get("calls") or 0),
            "cost_usd": _finops_money(d.get("cost_usd")),
            "fallbacks": int(d.get("fallbacks") or 0),
        }
        for d in _finops_json_list(row.get("daily"))
        if isinstance(d, dict)
    ]
    # Daily is newest-first from SQL; the chart wants oldest-first.
    daily.sort(key=lambda d: d["day"] or "")
    return JSONResponse(
        {
            "total_calls": int(row.get("total_calls") or 0),
            "total_cost_usd": _finops_money(row.get("total_cost_usd")),
            "fallbacks": int(row.get("fallbacks") or 0),
            "errors": int(row.get("errors") or 0),
            "first_call_at": serialize_for_json(row.get("first_call_at")),
            "last_call_at": serialize_for_json(row.get("last_call_at")),
            "by_model": by_model,
            "by_fallback_reason": by_reason,
            "daily": daily,
        }
    )


@_require_write_auth
async def api_update_tracker(request: Request) -> JSONResponse:
    """Creates or patches the engine_tracker metadata for one job.

    PATCH semantics: only the tracker fields present in the request are
    changed; everything else in metadata (personal_notes,
    manual_application, other tracker fields) is preserved. A job_id with
    no saved_jobs row is upserted as a minimal friday_engine row when
    title and company are supplied — that is how browser-found roles
    (never scraped into the pipeline) enter the tracker.
    """
    try:
        data = await request.json()
        job_id = data.get("job_id")
        if not job_id:
            return JSONResponse(
                {"status": "error", "message": "job_id is required"}, status_code=400
            )
        try:
            patch = _sanitize_tracker(data.get("tracker") or {})
        except ValueError as exc:
            return JSONResponse({"status": "error", "message": str(exc)}, status_code=400)

        with get_db_connection() as conn, conn.cursor() as cur:
            cur.execute("SELECT metadata FROM saved_jobs WHERE job_id = %s;", (job_id,))
            row = cur.fetchone()
            if row:
                meta = _parse_metadata(
                    row.get("metadata") if isinstance(row, dict) else row[0]
                )
                tracker = meta.get("engine_tracker")
                if not isinstance(tracker, dict):
                    tracker = {}
                tracker.update(patch)
                tracker["outcome"] = _tracker_outcome(
                    tracker.get("stage"), tracker.get("outcome")
                )
                tracker["updated_at"] = datetime.now().isoformat()
                meta["engine_tracker"] = tracker
                cur.execute(
                    "UPDATE saved_jobs SET metadata = %s WHERE job_id = %s;",
                    (json.dumps(meta), job_id),
                )
            else:
                title = data.get("title")
                company = data.get("company")
                if not title or not company:
                    return JSONResponse(
                        {
                            "status": "error",
                            "message": "job not found; provide title and company to track a new role",
                        },
                        status_code=404,
                    )
                tracker = dict(patch)
                tracker["outcome"] = _tracker_outcome(
                    tracker.get("stage"), tracker.get("outcome")
                )
                tracker["updated_at"] = datetime.now().isoformat()
                meta = {"engine_tracker": tracker}
                cur.execute(
                    "INSERT INTO saved_jobs (job_id, title, company, location, "
                    "job_url, job_category, status, metadata, saved_at) VALUES "
                    "(%s, %s, %s, %s, %s, 'friday_engine', 'saved', %s, "
                    "CURRENT_TIMESTAMP);",
                    (
                        job_id,
                        title,
                        company,
                        data.get("location") or "Remote",
                        data.get("job_url") or "#",
                        json.dumps(meta),
                    ),
                )
            conn.commit()

        return JSONResponse(
            {"status": "success", "job_id": job_id, "engine_tracker": tracker}
        )
    except Exception as exc:
        logger.error(f"Error updating engine tracker: {exc}", exc_info=True)
        return JSONResponse({"status": "error", "message": str(exc)}, status_code=500)


async def engine_progress_view(request: Request) -> HTMLResponse:
    """Renders the Friday-engine progress board (stage counts + tracked roles)."""
    return templates.TemplateResponse(
        request,
        "engine_progress.html",
        {},
    )


async def audit_view(request: Request) -> HTMLResponse:
    """Renders the Skill Audit & Gap Analysis view."""
    category = request.query_params.get("category", "data_engineering")
    query = """
        SELECT title, company, job_category, metadata, job_url, saved_at
        FROM saved_jobs
        WHERE job_category ILIKE %s ESCAPE '\\'
        ORDER BY saved_at DESC NULLS LAST;
    """
    audit_jobs = []
    try:
        with get_db_connection() as conn, conn.cursor() as cur:
            cur.execute(query, (f"%{_escape_like(category)}%",))
            rows = cur.fetchall()
            for row in rows:
                meta = row.get("metadata") or {}
                if isinstance(meta, str):
                    try:
                        meta = json.loads(meta)
                    except Exception:
                        meta = {}
                audit_jobs.append(
                    {
                        "title": row.get("title") or "Untitled",
                        "company": row.get("company") or "Unknown Company",
                        "job_category": row.get("job_category") or category,
                        "matched_skills": meta.get("matched_skills", []),
                        "missing_skills": meta.get("missing_skills", []),
                        "ai_extracted_skills": meta.get("ai_extracted_skills", []),
                        "job_url": row.get("job_url") or "#",
                        "saved_at": serialize_for_json(row.get("saved_at")),
                    }
                )
    except Exception as exc:
        logger.error(f"Error querying /audit: {exc}", exc_info=True)

    return templates.TemplateResponse(
        request,
        "audit.html",
        {"audit_jobs": audit_jobs, "current_category": category},
    )


async def whatsapp_alerts_view(request: Request) -> HTMLResponse:
    """Renders the dedicated WhatsApp Job Alerts dashboard view."""
    return templates.TemplateResponse(request, "whatsapp_alerts.html", {})


async def api_whatsapp_alerts(request: Request) -> JSONResponse:
    """Returns active WhatsApp outreach tracking records.

    The list is public; message bodies need the dashboard token
    (redact_alert_for_public)."""
    query = """
        SELECT o.outreach_id, o.short_id, o.company_name, o.job_title, 
               o.recruiter_name, o.status, o.created_at, o.resume_doc_url, 
               o.gmail_draft_id, o.metadata, o.follow_up_sent_at, o.replied_at,
               h.name as helper_name, h.email as helper_email
        FROM scout.outreach_tracking o
        LEFT JOIN scout.helpers h ON o.helper_id = h.helper_id
        WHERE o.is_current = TRUE
        ORDER BY o.created_at DESC;
    """
    alerts = []
    try:
        with get_db_connection() as conn, conn.cursor() as cur:
            cur.execute(query)
            rows = cur.fetchall()
            for row in rows:
                raw_meta = row.get("metadata")
                if isinstance(raw_meta, str):
                    try:
                        meta = json.loads(raw_meta)
                    except Exception:
                        meta = {}
                elif isinstance(raw_meta, dict):
                    meta = raw_meta
                else:
                    meta = {}

                whatsapp_message = (
                    meta.get("whatsapp_raw")
                    or meta.get("whatsapp_text")
                    or "No raw message recorded."
                )

                alerts.append(
                    {
                        "outreach_id": row.get("outreach_id"),
                        "short_id": row.get("short_id") or "unkx",
                        "company_name": row.get("company_name") or "Unknown",
                        "job_title": row.get("job_title") or "Data Engineer",
                        "recruiter_name": row.get("recruiter_name") or "Hiring Team",
                        "status": row.get("status") or "Drafted",
                        "created_at": serialize_for_json(row.get("created_at")),
                        "resume_doc_url": row.get("resume_doc_url") or "#",
                        "gmail_draft_id": row.get("gmail_draft_id") or "",
                        "helper_name": row.get("helper_name") or "Unknown",
                        "helper_email": row.get("helper_email") or "",
                        "recipient_email": meta.get("recipient_email") or "N/A",
                        "whatsapp_raw": whatsapp_message,
                        "follow_up_sent_at": serialize_for_json(
                            row.get("follow_up_sent_at")
                        ),
                        "replied_at": serialize_for_json(row.get("replied_at")),
                    }
                )
    except Exception as exc:
        logger.error(f"Error fetching WhatsApp alerts: {exc}", exc_info=True)
        return JSONResponse([], status_code=500)

    if not _has_write_auth(request):
        # Same token as the logged-in check. The alert list stays public;
        # message bodies need the token.
        alerts = [redact_alert_for_public(alert) for alert in alerts]

    return JSONResponse(alerts)


@_require_write_auth
async def api_update_outreach_status(request: Request) -> JSONResponse:
    """Updates the status of an outreach record."""
    try:
        data = await request.json()
        outreach_id = data.get("outreach_id")
        new_status = data.get("status", "Sent")

        with get_db_connection() as conn, conn.cursor() as cur:
            cur.execute(
                "UPDATE scout.outreach_tracking SET status = %s WHERE outreach_id = %s;",
                (new_status, outreach_id),
            )
            conn.commit()
        return JSONResponse(
            {"status": "success", "message": f"Updated outreach ID {outreach_id} to '{new_status}'"}
        )
    except Exception as exc:
        logger.error(f"Error updating outreach status: {exc}", exc_info=True)
        return JSONResponse({"status": "error", "message": str(exc)}, status_code=500)


async def skills_analytics_view(request: Request) -> HTMLResponse:
    """Renders the Top Skills Demographics & Analytics dashboard view."""
    category = request.query_params.get("category", "data_engineering")
    return templates.TemplateResponse(
        request, "skills_analytics.html", {"current_category": category}
    )


# ---------------------------------------------------------------------------
# Dynamic countdown lock screen (/lockscreen).
# Minimal, removable after the Handshake contest: no MCP tool, no image
# rendering. The deadline is a query param when given; when omitted it is
# derived server-side as posted_at + 7 days (migration 009, branch
# friday/job-posted-date-capture) — the job row supplies company/title/
# location/fit/posted_at. Milestone dates are the deadline minus 16/14/
# 13/13/6/3 days (for Pax8, Nov 30: saved Nov 14, fit check Nov 16,
# package + its one sub-line + submit Nov 17, follow-up Nov 24, reply
# expected Nov 27); an optional ?bg=<name> picks the background (glow
# default, mist, fog — allowlist, unknown falls back). A milestone
# counts as done once its date has passed. Done-state is date-derived
# on purpose: the Pax8 row still reads apply_status IDLE (it was
# submitted outside the apply engine), so the apply_status column cannot
# tell the truth here. Flip settings.LOCKSCREEN_ENABLED off to remove the
# route (404 as if absent). The page is responsive: a fixed 390x844
# design scaled by JS to fit any viewport (phone, tablet, desktop), so
# one URL serves every screen.
# ---------------------------------------------------------------------------
LOCKSCREEN_MILESTONE_STEPS = (
    # (days before deadline, label, sub-item of the tailored package,
    #  milestone key in scout.job_milestones)
    # "Fit Check Passed" (was "Gate passed" — pipeline jargon judges
    # don't know). The three package sub-steps collapsed 2026-11-23
    # into one sub-line: five rows all reading the same date was dense
    # for a lock-screen glance, and they are one day's work.
    (16, "Job saved", False, "saved"),
    (14, "Fit Check Passed", False, "fit_check"),
    (13, "Tailored package built", False, "package_built"),
    (13, "Resume · Cover letter · Outreach", True, "package_assets"),
    (13, "Application submitted", False, "submitted"),
    (6, "Follow up if no receipt", False, "follow_up"),
    (3, "Reply expected", False, "reply_expected"),
)

# Background choices for /lockscreen (?bg=<name>). Allowlist only — an
# unknown name falls back to the default. All Pexels, free license
# (photo IDs: glow 17917581, mist 1-mist-peaks, fog 2-dolomites-fog,
# forest 40990378 twilight evergreens, rain 1184454 stormy sky).
LOCKSCREEN_BACKGROUNDS = {
    "glow": "lockscreen-bg.webp",
    "mist": "lockscreen-bg-mist.jpg",
    "fog": "lockscreen-bg-fog.webp",
    "forest": "lockscreen-bg-forest.jpg",
    "rain": "lockscreen-bg-rain.jpg",
}

# A custom background (?bgurl=<https image URL>) is rendered with |safe in
# the template's <style> block, so it must pass this strict check first:
# https only (http would be blocked as mixed content on the https page),
# no quotes, parens, angle brackets, backticks, backslashes or whitespace
# (those could break out of the CSS url("...")), max 2048 chars. Anything
# else falls back to the ?bg= choice. The server never fetches the URL —
# the phone's browser loads the image directly, so a non-image link just
# shows the dark fallback colour instead of a photo.
_BG_URL_RE = re.compile(r"^https://[A-Za-z0-9\-._~:/?#@!$&*+,;=%]+$")


def _valid_lockscreen_bg_url(raw: str | None) -> str | None:
    if not raw or len(raw) > 2048:
        return None
    return raw if _BG_URL_RE.match(raw) else None


def _parse_lockscreen_deadline(raw: str | None) -> datetime | None:
    """Parse the deadline query param. Requires an explicit UTC offset so
    the countdown is unambiguous; naive values are rejected. An unencoded
    "+" offset decodes to a space in the query string, so retry with spaces
    restored to "+" before giving up."""
    if not raw:
        return None
    for candidate in (raw, raw.replace(" ", "+")):
        try:
            parsed = datetime.fromisoformat(candidate)
        except ValueError:
            continue
        if parsed.tzinfo is None:
            return None
        return parsed
    return None


# Derived deadlines end at 23:59 in the owner's local time — the same
# convention as the explicit deadlines in the contest links (-05:00).
# ZoneInfo follows EST/EDT, so the offset tracks the season.
LOCKSCREEN_DERIVED_TZ = ZoneInfo("America/New_York")


def _derive_lockscreen_deadline(posted_at: date | datetime | None) -> datetime | None:
    """Deadline for a job with no explicit ?deadline=: posted date + 7
    days, end of day. NULL posted date -> None (the caller 400s; the
    saved date is never a substitute — owner decision 2026-11-22)."""
    if posted_at is None:
        return None
    if isinstance(posted_at, datetime):
        posted_at = posted_at.date()
    close = posted_at + timedelta(days=7)
    return datetime(
        close.year, close.month, close.day, 23, 59, 0, tzinfo=LOCKSCREEN_DERIVED_TZ
    )


async def lockscreen_view(request: Request) -> Response:
    """Renders a live countdown lock screen for one saved job.

    GET /lockscreen?job_id=<id>[&deadline=<ISO with offset>]. Public read,
    showcase fields only (company, title, location, fit score). An explicit
    deadline always wins; when omitted it derives as posted_at + 7 days.
    Unknown job -> 404; naive deadline, or omitted deadline with no posted
    date -> 400; flag off -> 404.
    """
    if not settings.LOCKSCREEN_ENABLED:
        return JSONResponse(
            {"status": "error", "message": "Not found"}, status_code=404
        )
    job_id = request.query_params.get("job_id", "")
    if not job_id:
        return JSONResponse(
            {
                "status": "error",
                "message": "job_id is required, e.g. ?job_id=li-1",
            },
            status_code=400,
        )
    # An explicit deadline is validated before the lookup (a naive one
    # 400s even for an unknown job, as before). When omitted, the
    # deadline derives from the row's posted_at after the lookup.
    raw_deadline = request.query_params.get("deadline")
    deadline = None
    if raw_deadline is not None:
        deadline = _parse_lockscreen_deadline(raw_deadline)
        if deadline is None:
            return JSONResponse(
                {
                    "status": "error",
                    "message": "deadline must be an ISO timestamp with a "
                    "timezone offset, e.g. 2026-11-30T23:59:00-05:00",
                },
                status_code=400,
            )
    try:
        with get_db_connection() as conn, conn.cursor() as cur:
            cur.execute(
                "SELECT job_id, title, company, location, fit_score, posted_at "
                "FROM scout.saved_jobs WHERE job_id = %s;",
                (job_id,),
            )
            row = cur.fetchone()
    except Exception as exc:
        logger.error(f"Error loading lockscreen job: {exc}", exc_info=True)
        return JSONResponse(
            {"status": "error", "message": str(exc)}, status_code=500
        )
    if row is None:
        return JSONResponse(
            {"status": "error", "message": "Job not found"}, status_code=404
        )
    job = dict(row)
    if deadline is None:
        deadline = _derive_lockscreen_deadline(job.get("posted_at"))
        if deadline is None:
            return JSONResponse(
                {
                    "status": "error",
                    "message": "no deadline given and this job has no "
                    "posted date to derive one from",
                },
                status_code=400,
            )
    today = date.today()
    # Milestone done-states come from scout.job_milestones — marked by
    # the owner or Gemini (mark_job_milestone MCP tool) — not from the
    # calendar. The old rule (done once the milestone date passed) lied:
    # with a Nov 28 deadline it showed "Application submitted" checked
    # for a job never applied to (owner decision 2026-11-23). Migration
    # 012 seeds the table from current state, so existing pages render
    # exactly as before. If the table is missing (migration not run
    # yet), fall back to the old date-derived checks so the page stays
    # up during the deploy gap.
    try:
        with get_db_connection() as conn, conn.cursor() as cur:
            cur.execute(
                "SELECT milestone_key, done FROM scout.job_milestones "
                "WHERE job_id = %s;",
                (job_id,),
            )
            marked = {
                (r["milestone_key"] if isinstance(r, dict) else r[0]): bool(
                    r["done"] if isinstance(r, dict) else r[1]
                )
                for r in cur.fetchall()
            }
        table_ok = True
    except Exception as exc:
        logger.warning(
            "job_milestones unreadable, falling back to date-derived "
            f"milestones: {exc}"
        )
        marked = {}
        table_ok = False
    milestones = []
    for offset_days, text, sub, key in LOCKSCREEN_MILESTONE_STEPS:
        milestone_date = deadline.date() - timedelta(days=offset_days)
        if table_ok:
            # 'saved' is done by definition: the job row exists, and
            # staging marks it. Any other missing row reads as not done.
            done = marked.get(key, key == "saved")
        else:
            done = milestone_date < today
        milestones.append(
            {
                "text": text,
                "date": f"{milestone_date.strftime('%b')} {milestone_date.day}",
                "done": done,
                "sub": sub,
            }
        )
    bg_file = LOCKSCREEN_BACKGROUNDS.get(
        request.query_params.get("bg", "glow"), LOCKSCREEN_BACKGROUNDS["glow"]
    )
    # A custom image URL overrides the named choice (validated above;
    # anything invalid falls back to the named background).
    bg_url = _valid_lockscreen_bg_url(request.query_params.get("bgurl"))
    # &fit=hide drops the "· Fit N/100" from the title tile (a display
    # choice — the score itself is never rewritten; it stays in the DB
    # row and on the dashboard). Anything else shows it.
    show_fit = request.query_params.get("fit", "") != "hide"
    next_index = next(
        (i for i, item in enumerate(milestones) if not item["done"]),
        len(milestones),
    )
    # The runway bar spans from the first milestone (job saved) to the
    # deadline, so it shows real progress instead of 0% on day one
    # (the old deadline-minus-14 start left the bar empty even though
    # the first milestone was already done).
    start = deadline - timedelta(days=16)
    return templates.TemplateResponse(
        request,
        "lockscreen.html",
        {
            "company": job["company"],
            "title": job["title"],
            "location": job["location"] or "",
            "fit_score": job["fit_score"],
            "deadline_iso": deadline.isoformat(),
            "start_iso": start.isoformat(),
            "deadline_display": f"{deadline.strftime('%b')} {deadline.day}, "
            f"{deadline.year}",
            "start_display": f"{start.strftime('%b')} {start.day}",
            "deadline_short": f"{deadline.strftime('%b')} {deadline.day}",
            "milestones": milestones,
            "next_index": next_index,
            "bg_file": bg_file,
            "bg_url": bg_url,
            "show_fit": show_fit,
        },
    )


# Default "next dream job in line" ordering for /api/lockscreen/current
# (owner can change it): still open, known posted date, deadline not
# passed; highest fit first, earliest derived deadline breaks ties.
# fit_score is stored as TEXT, so the numeric comparison goes through
# the same safe-cast pattern as the MCP layer (non-numeric scores sort
# last instead of erroring the query).
LOCKSCREEN_CURRENT_QUERY = """
    SELECT job_id, title, company, location, fit_score, posted_at
    FROM scout.saved_jobs
    WHERE apply_status = 'IDLE'
      AND posted_at IS NOT NULL
      AND posted_at + 7 >= CURRENT_DATE
    ORDER BY
      CASE WHEN fit_score::text ~ '^[0-9]+(\\.[0-9]+)?$'
        THEN fit_score::numeric ELSE NULL END DESC NULLS LAST,
      posted_at ASC
    LIMIT 1;
"""


# Public origin of the dashboard, for lockscreen URLs built outside a
# request (the MCP pin tool has no request to read base_url from).
# Same origin as MCP_ALLOWED_ORIGINS in src/core/config.py.
LOCKSCREEN_SITE_URL = "https://jobs.sriomkar.com"


# Pinned-job first pick for /api/lockscreen/current (branch
# friday/lockscreen-pin, owner decision 2026-11-23: both ways stay).
# The pin wins while it still qualifies — IDLE, posted date known,
# deadline not passed, not verified gone in the deadline queue — else
# it is ignored and the caller falls through to the auto pick below.
# A stale pin therefore never 404s the endpoint while an auto job
# exists. "Today" is DB CURRENT_DATE (UTC) vs the NY end-of-day
# deadline, the known minor edge shared with the auto query — not
# changed here.
LOCKSCREEN_PINNED_QUERY = """
    SELECT s.job_id, s.title, s.company, s.location, s.fit_score, s.posted_at
    FROM scout.lockscreen_pin p
    JOIN scout.saved_jobs s ON s.job_id = p.job_id
    WHERE p.id = 1
      AND s.apply_status = 'IDLE'
      AND s.posted_at IS NOT NULL
      AND s.posted_at + 7 >= CURRENT_DATE
      AND NOT EXISTS (
          SELECT 1 FROM scout.deadline_queue dq
          WHERE dq.job_id = s.job_id
            AND dq.state = 'done'
            AND dq.outcome IN ('closed', 'rejected', 'applied')
      )
    LIMIT 1;
"""


def fetch_current_lockscreen_job(cur) -> dict | None:
    """Pin-first current-job resolution, shared by the endpoint and the
    daily worker: the pinned job when it still qualifies, else the
    default auto pick. One source of truth — the two callers must never
    disagree about which job is current."""
    cur.execute(LOCKSCREEN_PINNED_QUERY)
    row = cur.fetchone()
    if row is not None:
        return dict(row)
    cur.execute(LOCKSCREEN_CURRENT_QUERY)
    row = cur.fetchone()
    return dict(row) if row else None


async def api_lockscreen_current(request: Request) -> JSONResponse:
    """The next dream job in line: the pinned job first when it still
    qualifies (see LOCKSCREEN_PINNED_QUERY), else the top open job with
    a known posted date whose 7-day deadline has not passed, under the
    default ordering rule (see LOCKSCREEN_CURRENT_QUERY). Public GET,
    showcase fields only — title, company, location, fit, the derived
    deadline, and the lockscreen URL (job_id only; the deadline derives
    server-side, so the URL carries no deadline param). No live job ->
    404; flag off -> 404.
    """
    if not settings.LOCKSCREEN_ENABLED:
        return JSONResponse(
            {"status": "error", "message": "Not found"}, status_code=404
        )
    try:
        with get_db_connection() as conn, conn.cursor() as cur:
            job = fetch_current_lockscreen_job(cur)
    except Exception as exc:
        logger.error(
            f"Error loading current lockscreen job: {exc}", exc_info=True
        )
        return JSONResponse(
            {"status": "error", "message": str(exc)}, status_code=500
        )
    if job is None:
        return JSONResponse(
            {"status": "error", "message": "No open job with a live deadline"},
            status_code=404,
        )
    deadline = _derive_lockscreen_deadline(job.get("posted_at"))
    if deadline is None:  # Unreachable: the query filters NULL posted_at.
        return JSONResponse(
            {"status": "error", "message": "No open job with a live deadline"},
            status_code=404,
        )
    # The dashboard sits behind Cloudflare, which terminates TLS at the
    # proxy: the request reaches the app as plain http, so request.base_url
    # is http:// even though the site is always served over https. The phone
    # wallpaper app rejects non-https lockscreen URLs (its validator
    # requires https://), so force https here.
    base = str(request.base_url).rstrip("/")
    if base.startswith("http://"):
        base = "https://" + base[len("http://"):]
    return JSONResponse(
        {
            "job_id": job["job_id"],
            "title": job["title"],
            "company": job["company"],
            "location": job["location"],
            "fit_score": job["fit_score"],
            "deadline": deadline.isoformat(),
            "deadline_display": f"{deadline.strftime('%b')} {deadline.day}, "
            f"{deadline.year}",
            "lockscreen_url": f"{base}/lockscreen?job_id={quote(job['job_id'], safe='')}",
        }
    )


async def api_skills_demographics(request: Request) -> JSONResponse:
    """Aggregates skill frequencies and normalizes aliases."""
    category = request.query_params.get("category", "data_engineering")
    limit_param = request.query_params.get("limit", "10")

    query = "SELECT metadata FROM saved_jobs WHERE job_category ILIKE %s ESCAPE '\\';"

    skill_aliases = {
        "spark": "Apache Spark",
        "apache spark": "Apache Spark",
        "spark sql": "Apache Spark",
        "pyspark": "PySpark",
        "airflow": "Apache Airflow",
        "apache airflow": "Apache Airflow",
        "aws": "AWS",
        "amazon web services": "AWS",
        "gcp": "GCP",
        "google cloud platform": "GCP",
        "azure": "Azure",
        "microsoft azure": "Azure",
        "sql": "SQL",
        "python": "Python",
        "dbt": "dbt",
        "ci/cd": "CI/CD",
        "cicd": "CI/CD",
        "postgresql": "PostgreSQL",
        "postgres": "PostgreSQL",
        "power bi": "Power BI",
        "aws glue": "AWS Glue",
    }

    def normalize_skill(raw_skill: str) -> str:
        cleaned = raw_skill.strip().lower()
        return skill_aliases.get(cleaned, raw_skill.strip().title())

    skill_counts = {}
    try:
        with get_db_connection() as conn, conn.cursor() as cur:
            cur.execute(query, (f"%{_escape_like(category)}%",))
            rows = cur.fetchall()
            for row in rows:
                meta = row.get("metadata") or {}
                if isinstance(meta, str):
                    try:
                        meta = json.loads(meta)
                    except Exception:
                        meta = {}

                skills = meta.get("ai_extracted_skills") or []
                for skill in skills:
                    canonical_skill = normalize_skill(skill)
                    skill_counts[canonical_skill] = skill_counts.get(canonical_skill, 0) + 1

        sorted_skills = sorted(skill_counts.items(), key=lambda x: x[1], reverse=True)

        if limit_param != "all":
            try:
                limit_val = int(limit_param)
                sorted_skills = sorted_skills[:limit_val]
            except ValueError:
                sorted_skills = sorted_skills[:10]

        labels = [item[0] for item in sorted_skills]
        counts = [item[1] for item in sorted_skills]

        return JSONResponse({"labels": labels, "counts": counts})
    except Exception as exc:
        logger.error(f"Error computing skills demographics: {exc}", exc_info=True)
        return JSONResponse({"labels": [], "counts": []}, status_code=500)


# In src/dashboard/app.py


@_require_write_auth
async def api_queue_application(request: Request) -> JSONResponse:
    """Queues a job for autonomous application processing. POST only."""
    try:
        try:
            data = await request.json()
        except Exception:
            return JSONResponse(
                {"success": False, "error": "JSON body with job_id is required."},
                status_code=400,
            )
        job_id = data.get("job_id")

        if not job_id:
            return JSONResponse({"success": False, "error": "job_id is required"}, status_code=400)

        with get_db_connection() as conn, conn.cursor() as cur:
            cur.execute("SELECT apply_status FROM saved_jobs WHERE job_id = %s;", (job_id,))
            row = cur.fetchone()
            current = row.get("apply_status") if row else None

        if current == "SUBMITTED":
            return JSONResponse(
                {"success": False, "error": "Job already submitted; refusing to re-queue."},
                status_code=409,
            )
        if current in ("QUEUED", "IN_PROGRESS"):
            return JSONResponse({"success": True, "message": f"Job {job_id} is already queued."})

        query = """
            UPDATE saved_jobs 
            SET apply_status = 'QUEUED',
                apply_notes = 'Queued from dashboard for autonomous application'
            WHERE job_id = %s;
        """
        with get_db_connection() as conn, conn.cursor() as cur:
            cur.execute(query, (job_id,))
            conn.commit()

        return JSONResponse({"success": True, "message": f"Job {job_id} queued successfully."})
    except Exception as exc:
        logger.error(f"Error queueing application {job_id}: {exc}", exc_info=True)
        return JSONResponse({"success": False, "error": str(exc)}, status_code=500)


async def service_worker(request: Request) -> FileResponse:
    """Serve the PWA service worker from root so its scope covers the whole site."""
    return FileResponse(
        str(PROJECT_ROOT / "src" / "dashboard" / "static" / "sw.js"),
        media_type="application/javascript",
    )


async def login_view(request: Request) -> HTMLResponse:
    """Renders the login page. Reads stay public; writes need the token."""
    return templates.TemplateResponse(
        request, "login.html", {"next": request.query_params.get("next", "/")}
    )


async def api_login(request: Request) -> JSONResponse:
    """Verifies a dashboard token. Returns 200 when it matches ADMIN_API_TOKEN."""
    try:
        data = await request.json()
    except Exception:
        return JSONResponse({"success": False}, status_code=400)
    token = (data.get("token") or "").strip()
    expected = settings.ADMIN_API_TOKEN
    if expected and token and hmac.compare_digest(token, expected):
        return JSONResponse({"success": True})
    return JSONResponse({"success": False}, status_code=401)


async def llms_txt_view(request: Request) -> Response:
    """Serves the curated AI index (/llms.txt) for LLM agents and search crawlers."""
    path = STATIC_DIR / "llms.txt"
    if not path.exists():
        return Response("Not found", status_code=404)
    content = "" if request.method == "HEAD" else path.read_text(encoding="utf-8")
    return Response(
        content=content,
        media_type="text/markdown; charset=utf-8",
        headers={
            "Access-Control-Allow-Origin": "*",
            "Cache-Control": "public, max-age=3600",
        },
    )


async def llms_full_txt_view(request: Request) -> Response:
    """Serves the full plain-Markdown portal documentation (/llms-full.txt)."""
    path = STATIC_DIR / "llms-full.txt"
    if not path.exists():
        return Response("Not found", status_code=404)
    content = "" if request.method == "HEAD" else path.read_text(encoding="utf-8")
    return Response(
        content=content,
        media_type="text/markdown; charset=utf-8",
        headers={
            "Access-Control-Allow-Origin": "*",
            "Cache-Control": "public, max-age=3600",
        },
    )


async def robots_txt_view(request: Request) -> Response:
    """Serves /robots.txt welcoming search engines and AI crawlers while blocking admin routes."""
    body = (
        "# Welcome search engines and AI agents.\n"
        "# Curated AI index: https://jobs.sriomkar.com/llms.txt\n"
        "# Full Markdown reference: https://jobs.sriomkar.com/llms-full.txt\n\n"
        "User-agent: *\n"
        "Allow: /\n"
        "Disallow: /api/admin/\n\n"
        "User-agent: GPTBot\n"
        "Allow: /\n"
        "Disallow: /api/admin/\n\n"
        "User-agent: OAI-SearchBot\n"
        "Allow: /\n"
        "Disallow: /api/admin/\n\n"
        "User-agent: ClaudeBot\n"
        "Allow: /\n"
        "Disallow: /api/admin/\n\n"
        "User-agent: anthropic-ai\n"
        "Allow: /\n"
        "Disallow: /api/admin/\n\n"
        "User-agent: PerplexityBot\n"
        "Allow: /\n"
        "Disallow: /api/admin/\n\n"
        "User-agent: Google-Extended\n"
        "Allow: /\n"
        "Disallow: /api/admin/\n\n"
        "Sitemap: https://jobs.sriomkar.com/sitemap.xml\n"
    )
    return Response(
        content="" if request.method == "HEAD" else body,
        media_type="text/plain; charset=utf-8",
        headers={"Cache-Control": "public, max-age=3600"},
    )


async def sitemap_xml_view(request: Request) -> Response:
    """Serves /sitemap.xml for public dashboard pages and AI Markdown endpoints."""
    urls = [
        ("https://jobs.sriomkar.com/", "1.0"),
        ("https://jobs.sriomkar.com/applications", "0.8"),
        ("https://jobs.sriomkar.com/engine-progress", "0.8"),
        ("https://jobs.sriomkar.com/audit", "0.7"),
        ("https://jobs.sriomkar.com/skills-analytics", "0.7"),
        ("https://jobs.sriomkar.com/llms.txt", "0.7"),
        ("https://jobs.sriomkar.com/llms-full.txt", "0.7"),
    ]
    entries = "\n".join(
        f"  <url>\n    <loc>{loc}</loc>\n    <priority>{prio}</priority>\n  </url>"
        for loc, prio in urls
    )
    xml = (
        '<?xml version="1.0" encoding="UTF-8"?>\n'
        '<urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">\n'
        f"{entries}\n"
        "</urlset>\n"
    )
    return Response(
        content="" if request.method == "HEAD" else xml,
        media_type="application/xml; charset=utf-8",
        headers={"Cache-Control": "public, max-age=3600"},
    )


_ALLOWED_BG_EXTS = {".jpg", ".jpeg", ".png", ".webp"}
_MIME_TO_BG_EXT = {
    "image/jpeg": ".jpg",
    "image/jpg": ".jpg",
    "image/png": ".png",
    "image/webp": ".webp",
}
_MAX_BG_UPLOAD_BYTES = 8 * 1024 * 1024

BUILTIN_BACKGROUNDS = [
    {
        "id": "auto-nature",
        "name": "Auto Orientation (Alpine ↔ Forest)",
        "url": "/static/lockscreen-bg.webp",
        "landscape_url": "/static/lockscreen-bg.webp",
        "portrait_url": "/static/lockscreen-bg-forest.jpg",
        "orientation": "auto",
        "builtin": True,
    },
    {
        "id": "glow",
        "name": "Alpine Glow",
        "url": "/static/lockscreen-bg.webp",
        "landscape_url": "/static/lockscreen-bg.webp",
        "portrait_url": "/static/lockscreen-bg.webp",
        "orientation": "landscape",
        "builtin": True,
    },
    {
        "id": "forest",
        "name": "Twilight Forest (Vertical)",
        "url": "/static/lockscreen-bg-forest.jpg",
        "landscape_url": "/static/lockscreen-bg-forest.jpg",
        "portrait_url": "/static/lockscreen-bg-forest.jpg",
        "orientation": "portrait",
        "builtin": True,
    },
    {
        "id": "fog",
        "name": "Dolomites Fog",
        "url": "/static/lockscreen-bg-fog.webp",
        "landscape_url": "/static/lockscreen-bg-fog.webp",
        "portrait_url": "/static/lockscreen-bg-fog.webp",
        "orientation": "landscape",
        "builtin": True,
    },
    {
        "id": "rain",
        "name": "Stormy Sky",
        "url": "/static/lockscreen-bg-rain.jpg",
        "landscape_url": "/static/lockscreen-bg-rain.jpg",
        "portrait_url": "/static/lockscreen-bg-rain.jpg",
        "orientation": "landscape",
        "builtin": True,
    },
    {
        "id": "mist",
        "name": "Misty Peaks",
        "url": "/static/lockscreen-bg-mist.jpg",
        "landscape_url": "/static/lockscreen-bg-mist.jpg",
        "portrait_url": "/static/lockscreen-bg-mist.jpg",
        "orientation": "landscape",
        "builtin": True,
    },
]


def _humanize_bg_label(stem: str) -> str:
    return " ".join(part.capitalize() for part in re.split(r"[-_]+", stem) if part) or "Custom Wallpaper"


def _list_repo_backgrounds() -> list[dict]:
    if not BACKGROUNDS_DIR.exists():
        return []

    paired: dict[str, dict[str, str]] = {}
    standalone: list[dict] = []

    for entry in sorted(BACKGROUNDS_DIR.iterdir(), key=lambda p: p.name.lower()):
        if not entry.is_file() or entry.name.startswith("."):
            continue
        ext = entry.suffix.lower()
        if ext not in _ALLOWED_BG_EXTS:
            continue
        url = f"/static/backgrounds/{entry.name}"
        stem_lower = entry.stem.lower()
        if stem_lower.endswith("-landscape"):
            base_key = entry.stem[: -len("-landscape")].lower()
            paired.setdefault(base_key, {})["landscape"] = url
        elif stem_lower.endswith("-portrait"):
            base_key = entry.stem[: -len("-portrait")].lower()
            paired.setdefault(base_key, {})["portrait"] = url
        else:
            standalone.append(
                {
                    "id": f"repo-{entry.name}",
                    "name": _humanize_bg_label(entry.stem),
                    "url": url,
                    "landscape_url": url,
                    "portrait_url": url,
                    "orientation": "auto",
                    "builtin": False,
                }
            )

    items: list[dict] = []
    for base_key in sorted(paired):
        pair = paired[base_key]
        land = pair.get("landscape")
        port = pair.get("portrait")
        if land and port:
            items.append(
                {
                    "id": f"repo-pair-{base_key}",
                    "name": f"{_humanize_bg_label(base_key)} (Auto H/V)",
                    "url": land,
                    "landscape_url": land,
                    "portrait_url": port,
                    "orientation": "auto",
                    "builtin": False,
                }
            )
        elif land:
            items.append(
                {
                    "id": f"repo-{base_key}-landscape",
                    "name": f"{_humanize_bg_label(base_key)} (Horizontal)",
                    "url": land,
                    "landscape_url": land,
                    "portrait_url": land,
                    "orientation": "landscape",
                    "builtin": False,
                }
            )
        elif port:
            items.append(
                {
                    "id": f"repo-{base_key}-portrait",
                    "name": f"{_humanize_bg_label(base_key)} (Vertical)",
                    "url": port,
                    "landscape_url": port,
                    "portrait_url": port,
                    "orientation": "portrait",
                    "builtin": False,
                }
            )

    items.extend(standalone)
    return items


def _validate_uploaded_image(raw: bytes, ext: str) -> tuple[bool, str]:
    if not raw:
        return False, "Uploaded image is empty."
    if len(raw) > _MAX_BG_UPLOAD_BYTES:
        return False, f"Image exceeds {_MAX_BG_UPLOAD_BYTES // (1024 * 1024)} MB limit."

    expected_formats = {".jpg": "JPEG", ".jpeg": "JPEG", ".png": "PNG", ".webp": "WEBP"}
    expected_fmt = expected_formats.get(ext.lower())
    if not expected_fmt:
        return False, "Unsupported image extension. Allowed: .jpg, .jpeg, .png, .webp."

    if expected_fmt == "JPEG" and not raw.startswith(b"\xff\xd8\xff"):
        return False, "Invalid JPEG file header."
    if expected_fmt == "PNG" and not raw.startswith(b"\x89PNG\r\n\x1a\n"):
        return False, "Invalid PNG file header."
    if expected_fmt == "WEBP" and not (
        len(raw) >= 12 and raw[:4] == b"RIFF" and raw[8:12] == b"WEBP"
    ):
        return False, "Invalid WEBP file header."

    try:
        from PIL import Image

        with Image.open(io.BytesIO(raw)) as img:
            img.verify()
            if img.format != expected_fmt:
                return False, f"Image format {img.format} does not match extension {ext}."
    except ImportError:
        pass
    except Exception:
        return False, "Uploaded file failed image verification."

    return True, ""


def _sanitize_bg_filename(raw_name: str, ext: str, orientation: str) -> str:
    base_name = Path(raw_name or "wallpaper").name
    stem = Path(base_name).stem.lower()
    cleaned_stem = re.sub(r"[^a-z0-9_-]+", "-", stem).strip("-_") or "wallpaper"
    cleaned_stem = cleaned_stem[:64]
    if orientation == "landscape" and not cleaned_stem.endswith("-landscape"):
        cleaned_stem = f"{cleaned_stem}-landscape"
    elif orientation == "portrait" and not cleaned_stem.endswith("-portrait"):
        cleaned_stem = f"{cleaned_stem}-portrait"
    return f"{cleaned_stem}{ext.lower()}"


async def api_backgrounds(request: Request) -> JSONResponse:
    """Returns built-in and repo-discovered wallpaper presets (public read)."""
    backgrounds = [*BUILTIN_BACKGROUNDS, *_list_repo_backgrounds()]
    return JSONResponse({"backgrounds": backgrounds})


@_require_write_auth
async def api_upload_background(request: Request) -> JSONResponse:
    """Uploads a validated wallpaper image into src/dashboard/static/backgrounds/."""
    content_type = (request.headers.get("content-type") or "").lower()
    raw_bytes = b""
    raw_filename = "wallpaper.png"
    orientation = "auto"

    try:
        if "multipart/form-data" in content_type:
            form = await request.form()
            upload = form.get("file")
            if upload is None or not hasattr(upload, "read"):
                return JSONResponse(
                    {"success": False, "error": "Multipart form must include a 'file' field."},
                    status_code=400,
                )
            raw_bytes = await upload.read()
            raw_filename = str(getattr(upload, "filename", "") or form.get("name") or "wallpaper.png")
            orientation = str(form.get("orientation") or "auto").strip().lower()
            if not Path(raw_filename).suffix and getattr(upload, "content_type", ""):
                ext_guess = _MIME_TO_BG_EXT.get(str(upload.content_type).lower(), "")
                if ext_guess:
                    raw_filename = f"{Path(raw_filename).stem}{ext_guess}"
        else:
            data = await request.json()
            if not isinstance(data, dict):
                return JSONResponse(
                    {"success": False, "error": "JSON object payload is required."},
                    status_code=400,
                )
            raw_filename = str(data.get("name") or data.get("filename") or "wallpaper.png")
            orientation = str(data.get("orientation") or "auto").strip().lower()
            data_url = str(data.get("data_url") or data.get("data") or "")
            if not data_url:
                return JSONResponse(
                    {"success": False, "error": "data_url is required."},
                    status_code=400,
                )
            b64_payload = data_url
            if data_url.startswith("data:"):
                header, _, b64_payload = data_url.partition(",")
                mime_part = header[5:].split(";", 1)[0].strip().lower()
                if not Path(raw_filename).suffix:
                    ext_guess = _MIME_TO_BG_EXT.get(mime_part, "")
                    if ext_guess:
                        raw_filename = f"{Path(raw_filename).stem}{ext_guess}"
            try:
                raw_bytes = base64.b64decode(b64_payload, validate=True)
            except Exception:
                return JSONResponse(
                    {"success": False, "error": "Invalid base64 image payload."},
                    status_code=400,
                )
    except Exception:
        return JSONResponse(
            {"success": False, "error": "Unable to parse image upload payload."},
            status_code=400,
        )

    if orientation not in {"auto", "landscape", "portrait"}:
        orientation = "auto"

    ext = Path(raw_filename).suffix.lower()
    if ext not in _ALLOWED_BG_EXTS:
        return JSONResponse(
            {"success": False, "error": "Unsupported image type. Use .jpg, .jpeg, .png, or .webp."},
            status_code=400,
        )

    valid, reason = _validate_uploaded_image(raw_bytes, ext)
    if not valid:
        return JSONResponse({"success": False, "error": reason}, status_code=400)

    BACKGROUNDS_DIR.mkdir(parents=True, exist_ok=True)
    safe_name = _sanitize_bg_filename(raw_filename, ext, orientation)
    dest = BACKGROUNDS_DIR / safe_name
    counter = 1
    while dest.exists():
        stem_part = Path(safe_name).stem
        dest = BACKGROUNDS_DIR / f"{stem_part}-{counter}{ext}"
        counter += 1

    tmp_path = None
    try:
        with tempfile.NamedTemporaryFile(dir=str(BACKGROUNDS_DIR), delete=False) as tf:
            tf.write(raw_bytes)
            tmp_path = tf.name
        os.chmod(tmp_path, 0o644)
        os.replace(tmp_path, dest)
        tmp_path = None
    finally:
        if tmp_path and os.path.exists(tmp_path):
            with contextlib.suppress(OSError):
                os.unlink(tmp_path)

    url = f"/static/backgrounds/{dest.name}"
    return JSONResponse(
        {
            "success": True,
            "background": {
                "id": f"repo-{dest.name}",
                "name": _humanize_bg_label(dest.stem),
                "url": url,
                "landscape_url": url,
                "portrait_url": url,
                "orientation": orientation,
                "builtin": False,
            },
        },
        status_code=201,
    )


routes = [
    Route("/", dashboard_view, methods=["GET"]),
    Route("/llms.txt", llms_txt_view, methods=["GET"]),
    Route("/llms-full.txt", llms_full_txt_view, methods=["GET"]),
    Route("/robots.txt", robots_txt_view, methods=["GET"]),
    Route("/sitemap.xml", sitemap_xml_view, methods=["GET"]),
    Route("/login", login_view, methods=["GET"]),
    Route("/api/login", api_login, methods=["POST"]),
    Route("/sw.js", service_worker, methods=["GET"]),
    Route("/applications", applications_view, methods=["GET"]),
    Route("/engine-progress", engine_progress_view, methods=["GET"]),
    Route("/api/engine-progress", api_engine_progress, methods=["GET"]),
    Route("/api/finops", api_finops, methods=["GET"]),
    Route("/api/jobs/update-tracker", api_update_tracker, methods=["POST"]),
    Route("/logs", logs_view, methods=["GET"]),
    Route("/api/applications", api_applications, methods=["GET"]),
    Route("/api/applications/queue", api_queue_application, methods=["POST"]),
    Route("/api/applications/update-status", api_update_application_status, methods=["POST"]),
    Route("/api/jobs", api_jobs, methods=["GET"]),
    Route("/api/backgrounds", api_backgrounds, methods=["GET"]),
    Route("/api/backgrounds/upload", api_upload_background, methods=["POST"]),
    Route("/api/market-chat", market_chat_view, methods=["POST"]),
    Route("/api/market-chat/stream", market_chat_stream_view, methods=["POST"]),
    Route("/api/portfolio-chat", portfolio_chat_view, methods=["POST"]),
    Route("/api/portfolio-chat/stream", portfolio_chat_stream_view, methods=["POST"]),
    Route("/api/portfolio-chat", portfolio_chat_preflight, methods=["OPTIONS"]),
    Route("/api/portfolio-chat/stream", portfolio_chat_preflight, methods=["OPTIONS"]),
    Route("/api/jobs/update-status", api_update_job_status, methods=["POST"]),
    Route("/api/jobs/update-notes", api_update_job_notes, methods=["POST"]),
    Route("/audit", audit_view, methods=["GET"]),
    Route("/whatsapp-alerts", whatsapp_alerts_view, methods=["GET"]),
    Route("/api/whatsapp-alerts", api_whatsapp_alerts, methods=["GET"]),
    Route("/api/whatsapp-alerts/update-status", api_update_outreach_status, methods=["POST"]),
    Route("/skills-analytics", skills_analytics_view, methods=["GET"]),
    Route("/lockscreen", lockscreen_view, methods=["GET"]),
    Route("/api/lockscreen/current", api_lockscreen_current, methods=["GET"]),
    Route("/api/skills-demographics", api_skills_demographics, methods=["GET"]),
    Mount("/screenshots", app=StaticFiles(directory=str(SCREENSHOTS_DIR)), name="screenshots"),
    Mount(
        "/static",
        app=StaticFiles(directory=str(PROJECT_ROOT / "src" / "dashboard" / "static")),
        name="static",
    ),
    # Remote diagnostics for the AI operator (Friday). Disabled (404) unless
    # ADMIN_API_TOKEN is set; strictly read-only.
    *admin_routes,
]

@contextlib.asynccontextmanager
async def _dashboard_lifespan(app):
    _ensure_jobs_pagination_index()
    ensure_contact_requests_table()
    yield


app = Starlette(
    debug=settings.DASHBOARD_DEBUG,
    routes=routes,
    lifespan=_dashboard_lifespan,
)

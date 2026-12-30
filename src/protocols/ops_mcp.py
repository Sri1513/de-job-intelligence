# src/protocols/ops_mcp.py
"""
Slim private ops MCP surface for the job-application orchestration
(Day 3, 2026-12-28): POST /mcp/ops on the same Starlette app.

Why a second door instead of more tools on /mcp: every tool schema sits
in the calling agent's context and burns tokens on every call. The
browser agent (Antigravity) gets exactly six batch tools with tight
schemas and compact ID/code responses; the full legacy surface stays
behind /mcp for the owner and Gemini.

SECURITY BOUNDARY -- read this before touching this file:
- This module imports ONLY get_ops_pool from src/core/database. It must
  never import the shared write pool or the public reader pool. A test
  pins this: tests/test_ops_mcp.py::test_module_never_touches_other_pools.
  The ops pool connects as ops_app_user (migration 014), which holds
  rights on the private `ops` schema only -- the public dashboard role
  and dbt_runner have zero ops access, and ops_app_user has no scout
  access, so a compromised ops token cannot reach public tables either.
- Auth: the route is NOT exempt in auth.py. BearerAuthMiddleware
  accepts the dedicated OPS_MCP_TOKEN only on this exact path (plus
  the owner's full-scope credentials). This handler additionally
  fails closed with 503 when OPS_MCP_TOKEN or OPS_APP_PASSWORD is
  unset, and rejects authenticated-but-not-ops callers with 403.
- The canonical profile brief is personal data. It lives OUTSIDE git
  (private/profile_brief.md on the VM, mode 600) and is served only
  by ops_get_config_version to an ops-authenticated caller, only when
  the caller's version differs. Its content is never logged.
- Every query is a fixed string with bound parameters. Column names
  in dynamic INSERTs come from server-side allowlists below, never
  from caller input; unknown caller fields land in the `extra` JSONB
  bucket (schema bends first, formalizes later via migration).
- Batch caps: 50 items per ingest/complete call, 20 claimed tasks,
  string caps on every field. Errors are compact codes; exception
  text never reaches the client.
"""
import asyncio
import hashlib
import json
import logging
import re
import uuid
from contextlib import contextmanager
from pathlib import Path

from starlette.requests import Request
from starlette.responses import JSONResponse, Response

from src.core.answer_bank import is_salary_question, normalize_question
from src.core.config import BASE_DIR, settings
from src.core.database import get_ops_pool
from src.protocols.scopes import ALL_SCOPES, scopes_for_request

logger = logging.getLogger("de-job-intelligence.ops-mcp")

OPS_MCP_PATH = "/mcp/ops"

SUPPORTED_PROTOCOL_VERSIONS = frozenset({"2024-11-05", "2025-03-26", "2025-06-18"})
DEFAULT_PROTOCOL_VERSION = "2024-11-05"

MAX_BATCH = 50
MAX_CLAIM = 20
LEASE_MINUTES = 15
MAX_SHORT = 300          # titles, names, urls
MAX_LONG = 60_000        # descriptions, post text
MAX_SKILLS = 64

# Enum values mirror migration 014 CHECK constraints exactly.
POSTING_SOURCES = frozenset(
    {"linkedin_job", "career_page", "ats_portal", "ganesh_whatsapp", "jobspy", "manual"}
)
ATS_PLATFORMS = frozenset(
    {"linkedin_easy_apply", "greenhouse", "lever", "ashby", "workday",
     "smartrecruiters", "icims", "taleo", "custom", "email_only"}
)
WORKPLACE_TYPES = frozenset({"remote", "hybrid", "onsite"})
AUTHOR_TYPES = frozenset({"recruiter", "hiring_manager", "employee", "staffing_agency"})
CLAIMABLE_STATUSES = frozenset({"resume_ready", "gated", "scraped", "tailoring"})
OUTCOMES = frozenset({"submitted", "failed", "needs_human"})
NEEDS_HUMAN_REASONS = frozenset(
    {"rtr_signature", "unagreed_salary", "personal_document_upload",
     "citizen_gc_only", "clearance_required", "captcha_blocked",
     "login_expired", "custom_question", "no_email_dm_required"}
)
SUBMISSION_CHANNELS = frozenset(
    {"linkedin_easy_apply", "external_ats", "recruiter_email", "hiring_manager_dm"}
)
AGENTS = frozenset({"friday", "gemini", "antigravity", "supervisor"})
RUN_TYPES = frozenset({"scrape", "gate", "tailor", "submit", "email", "sync", "watchdog"})
RUN_STATUSES = frozenset(
    {"running", "succeeded", "partial", "failed", "quota_exhausted", "killed_timeout"}
)
QUOTA_POOLS = frozenset({"gemini", "antigravity"})
QUOTA_WINDOW_TYPES = frozenset({"five_hour", "weekly"})
QUOTA_STATUSES = frozenset({"active", "exhausted", "resetting", "closed"})

# Caller-writable columns per intake table (server-side allowlist).
# Server-owned columns (id, scraped_at, dedupe_fingerprint,
# content_hash, effective_posted_at, has_email) are never accepted.
POSTING_COLUMNS = (
    "source", "source_job_id", "source_url", "apply_url", "ats_platform",
    "title", "company", "company_normalized", "company_linkedin_url",
    "location_raw", "workplace_type", "employment_type", "seniority",
    "salary_min", "salary_max", "salary_currency", "salary_period",
    "description_raw", "description_clean", "required_skills",
    "preferred_skills", "years_experience_min", "applicant_count",
    "posted_at", "reposted_at", "expires_at", "recruiter_name",
    "recruiter_email", "raw_metadata",
)
FEED_COLUMNS = (
    "post_urn", "post_url", "author_name", "author_headline",
    "author_profile_url", "author_type", "post_text_raw",
    "extracted_title", "extracted_company", "company_normalized",
    "extracted_location", "contact_email", "external_apply_url",
    "engagement_likes", "engagement_comments", "posted_at", "raw_metadata",
)
_LONG_FIELDS = frozenset({"description_raw", "description_clean", "post_text_raw"})
_INT_FIELDS = frozenset(
    {"years_experience_min", "applicant_count", "engagement_likes", "engagement_comments"}
)
_NUM_FIELDS = frozenset({"salary_min", "salary_max"})
_SKILL_FIELDS = frozenset({"required_skills", "preferred_skills"})
_TS_FIELDS = frozenset({"posted_at", "reposted_at", "expires_at"})
_ENUM_FIELDS = {
    "source": POSTING_SOURCES,
    "ats_platform": ATS_PLATFORMS,
    "workplace_type": WORKPLACE_TYPES,
    "author_type": AUTHOR_TYPES,
    "salary_period": frozenset({"hour", "year"}),
}

OPS_TOOLS = [
    {
        "name": "ops_ingest_batch",
        "description": (
            "Ingest up to 50 scraped items in one call. Each item: "
            "{kind:'posting'|'feed_post', ...fields}. Postings require "
            "source,title,company,description_raw; feed posts require "
            "post_url,author_name,post_text_raw. Unknown fields are kept "
            "in extra. Returns per-item {id,application_id,status:"
            "new|duplicate|error}."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "items": {"type": "array", "maxItems": MAX_BATCH,
                          "items": {"type": "object"}},
            },
            "required": ["items"],
        },
    },
    {
        "name": "ops_claim_tasks",
        "description": (
            "Claim up to 20 applications (default status resume_ready) "
            "under a 15-minute lease so nothing double-submits. Returns "
            "compact tasks incl. apply_url/recipient, human_answer/"
            "human_question when Omkar already answered, and resume "
            "artifact {storage_uri,sha256} when present."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "agent": {"type": "string"},
                "limit": {"type": "integer", "minimum": 1, "maximum": MAX_CLAIM},
                "status": {"type": "string",
                           "enum": sorted(CLAIMABLE_STATUSES)},
            },
            "required": ["agent"],
        },
    },
    {
        "name": "ops_complete_batch",
        "description": (
            "Report outcomes for claimed applications: items of "
            "{application_id,outcome:submitted|failed|needs_human,"
            "reason (required for needs_human),confirmation_ref,"
            "channel,recipient_email,error_code,form_answers}. "
            "Submitted formal (non-recruiter_email) items REQUIRE "
            "channel, confirmation_ref and form_answers with ONLY "
            "new/nonstandard fields {field label: exact submitted "
            "value} -- skip standard profile fields (name/email/"
            "phone/address/links/resume/education/EEO) to save "
            "tokens; send {} when there were none. Never passwords. "
            "Clears leases, "
            "writes events. Returns per-item status."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "agent": {"type": "string"},
                "items": {"type": "array", "maxItems": MAX_BATCH,
                          "items": {"type": "object"}},
            },
            "required": ["agent", "items"],
        },
    },
    {
        "name": "ops_report_run",
        "description": (
            "Agent-run heartbeat/accounting. Without run_id inserts a "
            "run; with run_id updates heartbeat/status/counts/tokens. "
            "Optional quota {pool,window_type,window_start,window_end,"
            "status,tokens_used} records a quota window."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "agent": {"type": "string", "enum": sorted(AGENTS)},
                "run_type": {"type": "string", "enum": sorted(RUN_TYPES)},
                "run_id": {"type": "string"},
                "status": {"type": "string", "enum": sorted(RUN_STATUSES)},
                "model_name": {"type": "string"},
                "items_attempted": {"type": "integer"},
                "items_succeeded": {"type": "integer"},
                "items_failed": {"type": "integer"},
                "items_needs_human": {"type": "integer"},
                "input_tokens": {"type": "integer"},
                "output_tokens": {"type": "integer"},
                "cached_tokens": {"type": "integer"},
                "quota": {"type": "object"},
            },
            "required": ["agent", "run_type"],
        },
    },
    {
        "name": "ops_check_company",
        "description": (
            "Company policy check before applying: cooldown, "
            "sponsorship memory, engagement policy, recent application "
            "counts. Returns a compact verdict: ok|cooldown|blocked|"
            "hard_bar|unknown."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {"company": {"type": "string"}},
            "required": ["company"],
        },
    },
    {
        "name": "ops_get_config_version",
        "description": (
            "Canonical profile sync. Pass your current version; "
            "returns {version,current:true} when up to date, else "
            "{version,current:false,profile} with the full brief plus "
            "the canonical answer bank (Omkar-approved answers to new "
            "questions: reuse verbatim, never ask again) appended, to "
            "replace your local copy."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {"version": {"type": "string"}},
        },
    },
]

OPS_TOOL_NAMES = frozenset(tool["name"] for tool in OPS_TOOLS)


class OpsUnavailable(RuntimeError):
    """Ops surface not configured (fail-closed)."""


class OpsArgumentError(ValueError):
    """Caller input failed validation; message is client-safe."""


@contextmanager
def _ops_connection():
    if not settings.OPS_APP_PASSWORD:
        raise OpsUnavailable("OPS_APP_PASSWORD is not set")
    pool = get_ops_pool()
    with pool.connection() as conn:
        yield conn


# ------------------------------------------------------------ validation

def _req_str(value, field, cap=MAX_SHORT):
    if not isinstance(value, str) or not value.strip():
        raise OpsArgumentError(f"{field} must be a non-empty string")
    if len(value) > cap:
        raise OpsArgumentError(f"{field} exceeds {cap} characters")
    return value.strip() if cap == MAX_SHORT else value


def _opt_str(value, field, cap=MAX_SHORT):
    if value is None:
        return None
    return _req_str(value, field, cap)


def _opt_int(value, field, lo=0, hi=10_000_000):
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, int) or not lo <= value <= hi:
        raise OpsArgumentError(f"{field} must be an integer {lo}..{hi}")
    return value


def _opt_num(value, field):
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, (int, float)) or value < 0:
        raise OpsArgumentError(f"{field} must be a non-negative number")
    return value


def _enum(value, field, allowed, required=False):
    if value is None:
        if required:
            raise OpsArgumentError(f"{field} is required")
        return None
    if value not in allowed:
        raise OpsArgumentError(f"{field} must be one of {sorted(allowed)}")
    return value


def _batch_items(arguments, field="items"):
    items = arguments.get(field)
    if not isinstance(items, list) or not items:
        raise OpsArgumentError(f"{field} must be a non-empty array")
    if len(items) > MAX_BATCH:
        raise OpsArgumentError(f"{field} exceeds batch cap {MAX_BATCH}")
    if not all(isinstance(item, dict) for item in items):
        raise OpsArgumentError(f"{field} entries must be objects")
    return items


def _uuid(value, field):
    try:
        return str(uuid.UUID(str(value)))
    except (ValueError, AttributeError, TypeError):
        raise OpsArgumentError(f"{field} must be a UUID") from None


_COMPANY_SUFFIXES = frozenset(
    {"inc", "llc", "ltd", "corp", "corporation", "company", "co", "pvt",
     "private", "limited", "gmbh", "sarl", "bv", "plc"}
)


def normalize_company(name):
    """Lowercase, punctuation-free, legal-suffix-free company key."""
    text = re.sub(r"[^a-z0-9]+", " ", str(name or "").lower()).strip()
    words = [w for w in text.split() if w not in _COMPANY_SUFFIXES]
    return " ".join(words) or text


def _sha256(text):
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _clean_field(field, value):
    if value is None:
        return None
    if field in _ENUM_FIELDS:
        return _enum(value, field, _ENUM_FIELDS[field])
    if field in _LONG_FIELDS:
        return _req_str(value, field, MAX_LONG)
    if field in _INT_FIELDS:
        return _opt_int(value, field)
    if field in _NUM_FIELDS:
        return _opt_num(value, field)
    if field in _SKILL_FIELDS:
        if not isinstance(value, list) or len(value) > MAX_SKILLS:
            raise OpsArgumentError(f"{field} must be an array of <= {MAX_SKILLS}")
        return [_req_str(v, field, 100) for v in value]
    if field == "raw_metadata":
        if not isinstance(value, dict):
            raise OpsArgumentError("raw_metadata must be an object")
        return json.dumps(value)
    if field in _TS_FIELDS:
        return _req_str(value, field, 64)
    return _req_str(value, field)


def _split_item(item, columns):
    """(known column values, extra dict) -- unknown fields go to extra."""
    known, extra = {}, {}
    for key, value in item.items():
        if key == "kind":
            continue
        if key in columns:
            known[key] = _clean_field(key, value)
        elif isinstance(key, str) and len(key) <= 100:
            extra[key] = value
    return known, extra


def _row_dict(row, columns):
    if row is None:
        return None
    if isinstance(row, dict):
        return row
    return dict(zip(columns, row))


def _jsonable(value):
    return json.loads(json.dumps(value, default=str))


# ------------------------------------------------------------ ingest

def _ingest_one(cur, item):
    kind = item.get("kind")
    if kind == "posting":
        return _ingest_posting(cur, item)
    if kind == "feed_post":
        return _ingest_feed_post(cur, item)
    raise OpsArgumentError("kind must be 'posting' or 'feed_post'")


def _ingest_posting(cur, item):
    known, extra = _split_item(item, POSTING_COLUMNS)
    for field in ("source", "title", "company", "description_raw"):
        if not known.get(field):
            raise OpsArgumentError(f"posting.{field} is required")
    known["company_normalized"] = (
        normalize_company(known.get("company_normalized") or known["company"])
    )
    fingerprint = _sha256(
        "|".join([
            known["company_normalized"],
            known["title"].strip().lower(),
            known.get("source_job_id") or known.get("source_url") or "",
        ])
    )
    cur.execute(
        "SELECT id FROM ops.job_postings WHERE dedupe_fingerprint = %s LIMIT 1",
        (fingerprint,),
    )
    existing = _row_dict(cur.fetchone(), ["id"])
    if existing:
        return _application_for(cur, "job_posting_id", existing["id"],
                                known, duplicate=True)
    columns = [c for c in POSTING_COLUMNS if known.get(c) is not None]
    values = [known[c] for c in columns]
    columns += ["dedupe_fingerprint", "content_hash", "extra"]
    values += [fingerprint, _sha256(known["description_raw"]), json.dumps(extra)]
    placeholders = ", ".join(["%s"] * len(columns))
    cur.execute(
        f"INSERT INTO ops.job_postings ({', '.join(columns)}) "
        f"VALUES ({placeholders}) ON CONFLICT DO NOTHING RETURNING id",
        tuple(values),
    )
    inserted = _row_dict(cur.fetchone(), ["id"])
    if inserted is None:
        # Lost a race on UNIQUE(source, source_job_id): it is a duplicate.
        cur.execute(
            "SELECT id FROM ops.job_postings "
            "WHERE source = %s AND source_job_id = %s LIMIT 1",
            (known["source"], known.get("source_job_id")),
        )
        existing = _row_dict(cur.fetchone(), ["id"])
        if existing is None:
            raise OpsArgumentError("posting insert conflicted")
        return _application_for(cur, "job_posting_id", existing["id"],
                                known, duplicate=True)
    return _application_for(cur, "job_posting_id", inserted["id"],
                            known, duplicate=False)


def _ingest_feed_post(cur, item):
    known, extra = _split_item(item, FEED_COLUMNS)
    for field in ("post_url", "author_name", "post_text_raw"):
        if not known.get(field):
            raise OpsArgumentError(f"feed_post.{field} is required")
    company = known.get("extracted_company")
    if company:
        known["company_normalized"] = normalize_company(
            known.get("company_normalized") or company
        )
    fingerprint = _sha256(
        "|".join([
            known.get("post_urn") or known["post_url"],
            known["author_name"].strip().lower(),
        ])
    )
    cur.execute(
        "SELECT id FROM ops.linkedin_feed_posts "
        "WHERE dedupe_fingerprint = %s LIMIT 1",
        (fingerprint,),
    )
    existing = _row_dict(cur.fetchone(), ["id"])
    if existing:
        return _application_for(cur, "feed_post_id", existing["id"],
                                known, duplicate=True)
    columns = [c for c in FEED_COLUMNS if known.get(c) is not None]
    values = [known[c] for c in columns]
    columns += ["dedupe_fingerprint", "content_hash", "extra"]
    values += [fingerprint, _sha256(known["post_text_raw"]), json.dumps(extra)]
    placeholders = ", ".join(["%s"] * len(columns))
    cur.execute(
        f"INSERT INTO ops.linkedin_feed_posts ({', '.join(columns)}) "
        f"VALUES ({placeholders}) ON CONFLICT DO NOTHING RETURNING id",
        tuple(values),
    )
    inserted = _row_dict(cur.fetchone(), ["id"])
    if inserted is None:
        cur.execute(
            "SELECT id FROM ops.linkedin_feed_posts WHERE post_urn = %s LIMIT 1",
            (known.get("post_urn"),),
        )
        existing = _row_dict(cur.fetchone(), ["id"])
        if existing is None:
            raise OpsArgumentError("feed_post insert conflicted")
        return _application_for(cur, "feed_post_id", existing["id"],
                                known, duplicate=True)
    return _application_for(cur, "feed_post_id", inserted["id"],
                            known, duplicate=False)


def _application_for(cur, fk_column, source_id, known, duplicate):
    """Ensure the scraped application row exists; return compact verdict."""
    company_normalized = known.get("company_normalized") or "unknown"
    title = known.get("title") or known.get("extracted_title") or "(untitled)"
    source_snapshot = known.get("source") or "linkedin_feed"
    cur.execute(
        f"INSERT INTO ops.applications "
        f"({fk_column}, company_normalized, title_snapshot, source_snapshot, status) "
        f"VALUES (%s, %s, %s, %s, 'scraped') "
        f"ON CONFLICT DO NOTHING RETURNING id",
        (source_id, company_normalized, title[:MAX_SHORT], source_snapshot),
    )
    row = _row_dict(cur.fetchone(), ["id"])
    if row is None:
        cur.execute(
            f"SELECT id FROM ops.applications WHERE {fk_column} = %s LIMIT 1",
            (source_id,),
        )
        row = _row_dict(cur.fetchone(), ["id"])
        duplicate = True
    return {
        "id": str(source_id),
        "application_id": str(row["id"]) if row else None,
        "status": "duplicate" if duplicate else "new",
    }


def tool_ops_ingest_batch(arguments):
    items = _batch_items(arguments)
    results = []
    with _ops_connection() as conn:
        with conn.cursor() as cur:
            for item in items:
                try:
                    # Savepoint per item: one bad item never rolls back
                    # the rest of the batch.
                    cur.execute("SAVEPOINT ops_item")
                    results.append(_ingest_one(cur, item))
                    cur.execute("RELEASE SAVEPOINT ops_item")
                except OpsArgumentError as exc:
                    cur.execute("ROLLBACK TO SAVEPOINT ops_item")
                    results.append({"status": "error", "error": str(exc)})
        conn.commit()
    return {"results": results}


# ------------------------------------------------------------ claim

_CLAIM_COLUMNS = [
    "id", "status", "company_normalized", "title_snapshot", "source_snapshot",
    "engagement_mode", "submission_channel", "submit_url", "recipient_email",
    "lease_expires_at", "apply_url", "ats_platform", "recruiter_email",
    "post_url", "contact_email", "external_apply_url",
    "resume_storage_uri", "resume_sha256", "resume_file_name",
    "human_answer", "human_question",
]


def tool_ops_claim_tasks(arguments):
    agent = _req_str(arguments.get("agent"), "agent", 64)
    limit = _opt_int(arguments.get("limit"), "limit", 1, MAX_CLAIM) or 10
    status = _enum(arguments.get("status") or "resume_ready",
                   "status", CLAIMABLE_STATUSES, required=True)
    sql = (
        "WITH claimed AS ("
        "  UPDATE ops.applications a SET"
        "    claimed_by = %s, claimed_at = now(),"
        "    lease_expires_at = now() + (%s || ' minutes')::interval,"
        "    status = CASE WHEN a.status = 'resume_ready'"
        "                  THEN 'submitting' ELSE a.status END,"
        "    updated_at = now()"
        "  WHERE a.id IN ("
        "    SELECT id FROM ops.applications"
        "    WHERE status = %s"
        "      AND (lease_expires_at IS NULL OR lease_expires_at < now())"
        "    ORDER BY priority_score DESC NULLS LAST, created_at DESC"
        "    LIMIT %s FOR UPDATE SKIP LOCKED"
        "  ) RETURNING a.*"
        ") "
        "SELECT c.id, c.status, c.company_normalized, c.title_snapshot,"
        " c.source_snapshot, c.engagement_mode, c.submission_channel,"
        " c.submit_url, c.recipient_email, c.lease_expires_at,"
        " j.apply_url, j.ats_platform, j.recruiter_email,"
        " f.post_url, f.contact_email, f.external_apply_url,"
        " r.storage_uri AS resume_storage_uri, r.sha256 AS resume_sha256,"
        " r.file_name AS resume_file_name, "
        " c.extra->>'human_answer' AS human_answer, "
        " c.extra->'needs_human_detail'->>'question' AS human_question "
        "FROM claimed c "
        "LEFT JOIN ops.job_postings j ON j.id = c.job_posting_id "
        "LEFT JOIN ops.linkedin_feed_posts f ON f.id = c.feed_post_id "
        "LEFT JOIN ops.resume_artifacts r ON r.id = c.resume_artifact_id"
    )
    with _ops_connection() as conn:
        with conn.cursor() as cur:
            cur.execute(sql, (agent, str(LEASE_MINUTES), status, limit))
            rows = [_row_dict(r, _CLAIM_COLUMNS) for r in cur.fetchall()]
        conn.commit()
    tasks = []
    for row in rows:
        task = {
            "application_id": str(row["id"]),
            "status": row["status"],
            "company": row["company_normalized"],
            "title": row["title_snapshot"],
            "source": row["source_snapshot"],
            "lease_expires_at": row["lease_expires_at"],
        }
        for key in ("engagement_mode", "submission_channel", "submit_url",
                    "recipient_email", "apply_url", "ats_platform",
                    "recruiter_email", "post_url", "contact_email",
                    "external_apply_url"):
            if row.get(key):
                task[key] = row[key]
        for key in ("human_answer", "human_question"):
            if row.get(key):
                task[key] = row[key]
        if row.get("resume_storage_uri"):
            task["resume"] = {
                "storage_uri": row["resume_storage_uri"],
                "sha256": row["resume_sha256"],
                "file_name": row["resume_file_name"],
            }
        tasks.append(task)
    return {"tasks": _jsonable(tasks), "lease_minutes": LEASE_MINUTES}


# ------------------------------------------------------------ complete

def _complete_one(cur, agent, item):
    app_id = _uuid(item.get("application_id"), "application_id")
    outcome = _enum(item.get("outcome"), "outcome", OUTCOMES, required=True)
    reason = _enum(item.get("reason"), "reason", NEEDS_HUMAN_REASONS)
    if outcome == "needs_human" and not reason:
        raise OpsArgumentError("reason is required for needs_human")
    channel = _enum(item.get("channel"), "channel", SUBMISSION_CHANNELS)
    confirmation_ref = _opt_str(item.get("confirmation_ref"), "confirmation_ref")
    recipient = _opt_str(item.get("recipient_email"), "recipient_email")
    error_code = _opt_str(item.get("error_code"), "error_code", 100)
    error_message = _opt_str(item.get("error_message"), "error_message", 1000)
    human_question = _opt_str(
        item.get("human_question"), "human_question", 1000)
    human_options = item.get("human_options")
    if human_options is not None and (
            not isinstance(human_options, list)
            or not all(isinstance(o, str) and o.strip()
                       for o in human_options)):
        raise OpsArgumentError(
            "human_options must be a list of non-empty strings")
    if outcome == "needs_human":
        # Omkar must see exact why + what approval is needed; a bare
        # reason code (custom_question) is not actionable.
        if not error_message or len(error_message) < 20:
            raise OpsArgumentError(
                "needs_human requires error_message = exact blocker "
                "(site/step/field verbatim, >=20 chars)")
        if not human_question:
            raise OpsArgumentError(
                "needs_human requires human_question = the exact "
                "question Omkar must answer/approve")
        if not human_options:
            raise OpsArgumentError(
                "needs_human requires human_options = list of choices "
                "Omkar can pick (e.g. ['Approve: ...','Reject'])")
    if outcome == "needs_human" and reason in (
            "custom_question", "unagreed_salary") \
            and is_salary_question(human_question):
        # Salary rule (Omkar Dec 30, 2026): main goal is to submit.
        # Never park or ask for any salary amount, and never park a
        # forced agreement accepting a posted salary even below the
        # canonical base -- accept and apply. Flexible quoting is in
        # the private profile brief.
        raise OpsArgumentError(
            "salary already decided by Omkar: main goal is to "
            "submit -- quote per the profile brief flexible salary "
            "rule (no range = canonical base salary; higher posted "
            "range = competitive quote near its low end), accept a "
            "posted salary even below canonical base, and continue "
            "to submit, do not ask again")
    if outcome == "needs_human" and reason == "custom_question":
        # Answer reuse (Omkar Dec 30): a question Omkar already
        # answered is never asked/waited on again. Reject the park
        # and hand back the banked answer to use instead. Pre-019
        # databases have no table: savepoint keeps the park working.
        cur.execute("SAVEPOINT answer_bank")
        try:
            cur.execute(
                "SELECT answer FROM ops.answer_bank "
                "WHERE question_key = %s",
                (normalize_question(human_question),),
            )
            banked = cur.fetchone()
            cur.execute("RELEASE SAVEPOINT answer_bank")
        except Exception:
            cur.execute("ROLLBACK TO SAVEPOINT answer_bank")
            banked = None
        if banked:
            answer = banked[0] if not isinstance(banked, dict) else banked["answer"]
            raise OpsArgumentError(
                "already answered by Omkar; reuse banked answer "
                f"verbatim and continue, do not ask again: {answer}")
    form_answers = item.get("form_answers")
    if form_answers is not None and not isinstance(form_answers, dict):
        raise OpsArgumentError("form_answers must be an object")
    if form_answers:
        # Never persist secrets in the answers snapshot.
        def _check_keys(obj):
            if isinstance(obj, dict):
                for k, v in obj.items():
                    lk = str(k).lower()
                    if any(t in lk for t in ("password", "passwd", "secret",
                            "token", "ssn", "social_security", "date_of_birth",
                            "dob")):
                        raise OpsArgumentError(
                            f"form_answers must not contain secret field {k!r}")
                    _check_keys(v)
            elif isinstance(obj, list):
                for v in obj:
                    _check_keys(v)
        _check_keys(form_answers)
    if form_answers:
        # Omkar Dec 30 (token-saving revision): store ONLY new /
        # nonstandard fields. Standard profile fields are already in
        # the canonical profile; repeating them burns tokens and adds
        # nothing. Strip them server-side too, so a chatty agent
        # cannot bloat the snapshot. Decision/custom answers
        # (sponsorship, salary, skill years, essays, consents, any
        # value differing from the standard profile) are kept.
        import re as _re
        _standard = {
            "name", "first name", "last name", "full name",
            "legal name", "preferred name", "email", "email address",
            "phone", "phone number", "mobile", "address",
            "street address", "city", "state", "zip", "zip code",
            "postal code", "country", "linkedin", "linkedin url",
            "github", "github url", "portfolio", "portfolio url",
            "website", "resume", "resume file", "cv", "cover letter file",
            "current employer", "current company", "current title",
            "current job title", "education", "degree", "school",
            "university", "gender", "ethnicity", "race",
            "veteran status", "protected veteran status",
            "disability", "disability status",
        }
        form_answers = {
            k: v for k, v in form_answers.items()
            if _re.sub(r"[^a-z0-9]+", " ", str(k).lower()).strip()
            not in _standard
        }
    if outcome == "submitted" and channel != "recruiter_email":
        # Feed/recruiter email is exempt: the outreach row holds
        # subject/body/attachment. form_answers key must be present
        # ({} = no new/nonstandard fields) so "none" is explicit and
        # distinguishable from "forgot to record".
        if not channel:
            raise OpsArgumentError("submitted requires channel")
        if not confirmation_ref:
            raise OpsArgumentError(
                "submitted requires confirmation_ref (confirmation "
                "text/reference shown by the portal)")
        if form_answers is None:
            raise OpsArgumentError(
                "submitted requires form_answers = {field label: exact "
                "submitted value} for NEW/nonstandard fields only "
                "(skip standard profile fields; send {} if none)")

    cur.execute(
        "UPDATE ops.applications SET "
        "  status = %s, "
        "  needs_human_reason = %s, "
        "  submission_channel = COALESCE(%s, submission_channel), "
        "  recipient_email = COALESCE(%s, recipient_email), "
        "  confirmation_ref = COALESCE(%s, confirmation_ref), "
        "  form_answers_snapshot = COALESCE(%s::jsonb, form_answers_snapshot), "
        "  submitted_at = CASE WHEN %s = 'submitted' THEN now() "
        "                      ELSE submitted_at END, "
        "  attempt_count = attempt_count + CASE WHEN %s = 'failed' THEN 1 ELSE 0 END, "
        "  last_error_code = %s, last_error_message = %s, "
        # ::text casts below required: jsonb_build_object is variadic-any,
        # so uncast params (null on submitted/failed) raise
        # IndeterminateDatatype at parse time ($12/$13).
        "  extra = CASE WHEN %s = 'needs_human' THEN "
        "    extra || jsonb_build_object('needs_human_detail', "
        "      jsonb_build_object('blocker', %s::text, 'question', %s::text, "
        "        'options', %s::jsonb)) ELSE extra END, "
        "  claimed_by = NULL, claimed_at = NULL, lease_expires_at = NULL, "
        "  updated_at = now() "
        "WHERE id = %s AND (claimed_by = %s OR claimed_by IS NULL) "
        "RETURNING id",
        (
            outcome, reason if outcome == "needs_human" else None,
            channel, recipient, confirmation_ref,
            json.dumps(form_answers) if form_answers is not None else None,
            outcome, outcome, error_code, error_message,
            outcome, error_message, human_question,
            json.dumps(human_options or []), app_id, agent,
        ),
    )
    row = _row_dict(cur.fetchone(), ["id"])
    if row is None:
        return {"application_id": app_id, "status": "not_found_or_not_claimed"}
    cur.execute(
        "INSERT INTO ops.events (application_id, event_type, severity, actor, payload) "
        "VALUES (%s, %s, %s, %s, %s::jsonb)",
        (
            app_id, f"application_{outcome}",
            "warn" if outcome != "submitted" else "info", agent,
            json.dumps({"reason": reason, "channel": channel,
                        "confirmation_ref": confirmation_ref,
                        "error_code": error_code,
                        "blocker": error_message,
                        "human_question": human_question,
                        "human_options": human_options,
                        "form_answers_fields": sorted(form_answers or {})}),
        ),
    )
    return {"application_id": app_id, "status": outcome}


def tool_ops_complete_batch(arguments):
    agent = _req_str(arguments.get("agent"), "agent", 64)
    items = _batch_items(arguments)
    results = []
    with _ops_connection() as conn:
        with conn.cursor() as cur:
            for item in items:
                try:
                    cur.execute("SAVEPOINT ops_item")
                    results.append(_complete_one(cur, agent, item))
                    cur.execute("RELEASE SAVEPOINT ops_item")
                except OpsArgumentError as exc:
                    cur.execute("ROLLBACK TO SAVEPOINT ops_item")
                    results.append({"status": "error", "error": str(exc)})
        conn.commit()
    return {"results": results}


# ------------------------------------------------------------ report run

def tool_ops_report_run(arguments):
    agent = _enum(arguments.get("agent"), "agent", AGENTS, required=True)
    run_type = _enum(arguments.get("run_type"), "run_type", RUN_TYPES, required=True)
    status = _enum(arguments.get("status") or "running", "status", RUN_STATUSES)
    run_id = arguments.get("run_id")
    if run_id is not None:
        run_id = _uuid(run_id, "run_id")
    model_name = _opt_str(arguments.get("model_name"), "model_name", 100)
    counts = {
        field: _opt_int(arguments.get(field), field, 0, 10**12)
        for field in ("items_attempted", "items_succeeded", "items_failed",
                      "items_needs_human", "input_tokens", "output_tokens",
                      "cached_tokens")
    }
    quota = arguments.get("quota")
    quota_values = None
    if quota is not None:
        if not isinstance(quota, dict):
            raise OpsArgumentError("quota must be an object")
        quota_values = (
            _enum(quota.get("pool"), "quota.pool", QUOTA_POOLS, required=True),
            _enum(quota.get("window_type"), "quota.window_type",
                  QUOTA_WINDOW_TYPES, required=True),
            _req_str(quota.get("window_start"), "quota.window_start", 64),
            _req_str(quota.get("window_end"), "quota.window_end", 64),
            _enum(quota.get("status") or "active", "quota.status", QUOTA_STATUSES),
            _opt_int(quota.get("tokens_used"), "quota.tokens_used", 0, 10**12) or 0,
        )
    finished = status != "running"
    with _ops_connection() as conn:
        with conn.cursor() as cur:
            if run_id:
                cur.execute(
                    "UPDATE ops.agent_runs SET status = %s, heartbeat_at = now(), "
                    "  finished_at = CASE WHEN %s THEN now() ELSE finished_at END, "
                    "  model_name = COALESCE(%s, model_name), "
                    "  items_attempted = GREATEST(items_attempted, %s), "
                    "  items_succeeded = GREATEST(items_succeeded, %s), "
                    "  items_failed = GREATEST(items_failed, %s), "
                    "  items_needs_human = GREATEST(items_needs_human, %s), "
                    "  input_tokens = GREATEST(input_tokens, %s), "
                    "  output_tokens = GREATEST(output_tokens, %s), "
                    "  cached_tokens = GREATEST(cached_tokens, %s) "
                    "WHERE id = %s RETURNING id",
                    (status, finished, model_name,
                     counts["items_attempted"] or 0, counts["items_succeeded"] or 0,
                     counts["items_failed"] or 0, counts["items_needs_human"] or 0,
                     counts["input_tokens"] or 0, counts["output_tokens"] or 0,
                     counts["cached_tokens"] or 0, run_id),
                )
                row = _row_dict(cur.fetchone(), ["id"])
                if row is None:
                    raise OpsArgumentError("run_id not found")
            else:
                cur.execute(
                    "INSERT INTO ops.agent_runs "
                    "(agent, run_type, status, model_name, items_attempted, "
                    " items_succeeded, items_failed, items_needs_human, "
                    " input_tokens, output_tokens, cached_tokens, finished_at) "
                    "VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, "
                    "        CASE WHEN %s THEN now() END) RETURNING id",
                    (agent, run_type, status, model_name,
                     counts["items_attempted"] or 0, counts["items_succeeded"] or 0,
                     counts["items_failed"] or 0, counts["items_needs_human"] or 0,
                     counts["input_tokens"] or 0, counts["output_tokens"] or 0,
                     counts["cached_tokens"] or 0, finished),
                )
                row = _row_dict(cur.fetchone(), ["id"])
                run_id = str(row["id"])
            if quota_values:
                cur.execute(
                    "INSERT INTO ops.quota_windows "
                    "(pool, window_type, window_start, window_end, status, tokens_used) "
                    "VALUES (%s, %s, %s, %s, %s, %s)",
                    quota_values,
                )
            # Pipeline handoff (Omkar 2026-12-29): a finished scrape
            # batch notifies Friday immediately via a deduped
            # pipeline_notifications row + event. The VM watcher cron
            # is the fallback if a run is never reported; dedupe_key
            # makes double-firing a no-op.
            if (agent == "antigravity" and run_type == "scrape"
                    and status in ("succeeded", "partial")):
                cur.execute(
                    "INSERT INTO ops.pipeline_notifications "
                    "(kind, dedupe_key, agent_run_id, payload) "
                    "VALUES ('batch_done', 'batch_done:' || %s::text, %s, "
                    "        %s::jsonb) "
                    "ON CONFLICT (dedupe_key) DO NOTHING RETURNING id",
                    (str(run_id), run_id, json.dumps({
                        "items_attempted": counts["items_attempted"] or 0,
                        "items_succeeded": counts["items_succeeded"] or 0,
                        "items_failed": counts["items_failed"] or 0,
                    })),
                )
                if cur.fetchone() is not None:
                    cur.execute(
                        "INSERT INTO ops.events "
                        "(agent_run_id, event_type, actor, message, payload) "
                        "VALUES (%s, 'pipeline_batch_done', 'antigravity', "
                        "        'Antigravity scrape batch done; "
                        "Friday notified', %s::jsonb)",
                        (run_id, json.dumps({"agent_run_id": str(run_id)})),
                    )
        conn.commit()
    return {"run_id": run_id, "status": status}


# ------------------------------------------------------------ check company

_POLICY_COLUMNS = [
    "known_sponsorship", "engagement_policy", "cooldown_days",
    "last_applied_at", "max_applications_30d", "blocked_until", "block_reason",
]


def tool_ops_check_company(arguments):
    company = _req_str(arguments.get("company"), "company")
    normalized = normalize_company(company)
    with _ops_connection() as conn:
        with conn.cursor() as cur:
            cur.execute(
                "SELECT known_sponsorship, engagement_policy, cooldown_days, "
                "last_applied_at, max_applications_30d, blocked_until, "
                "block_reason, "
                "(blocked_until IS NOT NULL AND blocked_until > now()) AS blocked, "
                "(last_applied_at IS NOT NULL AND last_applied_at + "
                " (cooldown_days || ' days')::interval > now()) AS in_cooldown "
                "FROM ops.company_policies WHERE company_normalized = %s",
                (normalized,),
            )
            policy = _row_dict(
                cur.fetchone(), _POLICY_COLUMNS + ["blocked", "in_cooldown"]
            )
            cur.execute(
                "SELECT count(*) AS total_30d, "
                "count(*) FILTER (WHERE status IN "
                "  ('submitted','verified_landed','replied','interviewing')) "
                "  AS submitted_30d, "
                "max(submitted_at) AS last_submitted_at "
                "FROM ops.applications WHERE company_normalized = %s "
                "AND created_at > now() - interval '30 days'",
                (normalized,),
            )
            stats = _row_dict(
                cur.fetchone(), ["total_30d", "submitted_30d", "last_submitted_at"]
            ) or {}
    verdict = "unknown"
    if policy:
        if policy.get("known_sponsorship") == "no":
            verdict = "hard_bar"
        elif policy.get("blocked"):
            verdict = "blocked"
        elif policy.get("in_cooldown") or (
            (stats.get("submitted_30d") or 0)
            >= (policy.get("max_applications_30d") or 3)
        ):
            verdict = "cooldown"
        else:
            verdict = "ok"
    result = {
        "company_normalized": normalized,
        "verdict": verdict,
        "applications_30d": stats.get("total_30d") or 0,
        "submitted_30d": stats.get("submitted_30d") or 0,
        "last_submitted_at": stats.get("last_submitted_at"),
    }
    if policy:
        for key in ("known_sponsorship", "engagement_policy", "cooldown_days",
                    "max_applications_30d", "blocked_until", "block_reason"):
            if policy.get(key) is not None:
                result[key] = policy[key]
    return _jsonable(result)


# ------------------------------------------------------------ config sync

_VERSION_RE = re.compile(r"(?im)^\s*(?:[-*]\s*)?version\s*[:=]\s*([A-Za-z0-9._-]+)")


def _profile_path():
    raw = (settings.OPS_PROFILE_PATH or "private/profile_brief.md").strip()
    path = Path(raw)
    return path if path.is_absolute() else BASE_DIR / path


def _read_profile():
    """(version, content) from the private brief; content never logged."""
    path = _profile_path()
    try:
        content = path.read_text(encoding="utf-8")
    except OSError:
        raise OpsUnavailable("canonical profile is not available") from None
    match = _VERSION_RE.search(content[:2000])
    version = match.group(1) if match else _sha256(content)[:12]
    return version, content


def _answer_bank_section():
    """(markdown section, hash) of banked answers; ('', '') pre-019."""
    try:
        with _ops_connection() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    "SELECT question_text, answer FROM ops.answer_bank "
                    "ORDER BY question_key")
                rows = cur.fetchall()
    except Exception:
        rows = []
    lines = [
        "", "", "## Answer bank (Omkar-approved, reuse verbatim)",
        "New questions Omkar already answered once. If a form asks "
        "the same question (same meaning, any wording), use the "
        "banked answer automatically -- never park needs_human for "
        "it, never ask/wait again. Only a genuinely new question "
        "stops for Omkar; his answer then joins this bank.",
        "- Salary (amount or accepting a posted salary): main goal "
        "is to submit. Quote per the profile brief flexible rule "
        "(no range = canonical base salary; higher posted range = "
        "competitive quote near its low end). A forced agreement "
        "accepting a posted salary even below canonical base: "
        "accept and apply. Never park needs_human for salary, "
        "never ask again.",
    ]
    for row in rows:
        q, a = (row["question_text"], row["answer"]) \
            if isinstance(row, dict) else (row[0], row[1])
        lines.append(f"- Q: {q} -> A: {a}")
    section = "\n".join(lines) + "\n"
    return section, _sha256(section)[:8]


def tool_ops_get_config_version(arguments):
    client_version = arguments.get("version")
    if client_version is not None:
        client_version = _req_str(client_version, "version", 64)
    version, content = _read_profile()
    section, bank_hash = _answer_bank_section()
    if bank_hash:
        version = f"{version}+bank{bank_hash}"
        content = content.rstrip() + section
    if client_version == version:
        return {"version": version, "current": True}
    return {"version": version, "current": False, "profile": content}


TOOL_HANDLERS = {
    "ops_ingest_batch": tool_ops_ingest_batch,
    "ops_claim_tasks": tool_ops_claim_tasks,
    "ops_complete_batch": tool_ops_complete_batch,
    "ops_report_run": tool_ops_report_run,
    "ops_check_company": tool_ops_check_company,
    "ops_get_config_version": tool_ops_get_config_version,
}


# ------------------------------------------------------------ handler

def _error(rpc_id, code, message, status_code=200, data=None):
    error_obj = {"code": code, "message": message}
    if data is not None:
        error_obj["data"] = data
    return JSONResponse(
        {"jsonrpc": "2.0", "id": rpc_id, "error": error_obj},
        status_code=status_code,
    )


def _result(rpc_id, result):
    return JSONResponse({"jsonrpc": "2.0", "id": rpc_id, "result": result})


def _caller_authorized(request):
    """Ops token credential, or the owner's full-scope credential."""
    if request.scope.get("ops_token"):
        return True
    return scopes_for_request(request) == ALL_SCOPES


async def handle_ops_rpc(request: Request) -> JSONResponse | Response:
    # Fail closed before anything else: no ops token configured means
    # this door does not exist, even for the owner's credential.
    if not settings.OPS_MCP_TOKEN:
        return _error(None, -32002, "Ops MCP is not configured", status_code=503)
    if not _caller_authorized(request):
        return _error(None, -32001, "Ops scope required", status_code=403)

    try:
        payload = await request.json()
    except Exception:
        return JSONResponse(
            {"jsonrpc": "2.0",
             "error": {"code": -32700, "message": "Parse error"}, "id": None},
            status_code=400,
        )
    if not isinstance(payload, dict):
        return JSONResponse(
            {"jsonrpc": "2.0",
             "error": {"code": -32600, "message": "Invalid Request"}, "id": None},
            status_code=400,
        )
    rpc_id = payload.get("id")
    method = payload.get("method")
    raw_params = payload.get("params")
    if raw_params is not None and not isinstance(raw_params, dict):
        return _error(rpc_id, -32602, "params must be an object")
    params = raw_params or {}

    try:
        if method == "initialize":
            requested = params.get("protocolVersion")
            negotiated = (
                requested if requested in SUPPORTED_PROTOCOL_VERSIONS
                else DEFAULT_PROTOCOL_VERSION
            )
            return _result(rpc_id, {
                "protocolVersion": negotiated,
                "serverInfo": {"name": "de-job-intelligence-ops", "version": "1.0.0"},
                "capabilities": {"tools": {}},
            })
        if method == "notifications/initialized":
            return Response(status_code=202)
        if method == "ping":
            return _result(rpc_id, {})
        if method in ("tools/list", "list_tools"):
            return _result(rpc_id, {"tools": OPS_TOOLS})
        if method in ("tools/call", "call_tool"):
            name = params.get("name")
            handler = TOOL_HANDLERS.get(name)
            if handler is None:
                return _error(rpc_id, -32602, f"Unknown tool: {name!r}")
            arguments = params.get("arguments", {}) or {}
            if not isinstance(arguments, dict):
                return _error(rpc_id, -32602, "arguments must be an object")
            # Sync psycopg work runs off the event loop.
            result = await asyncio.to_thread(handler, arguments)
            logger.info("Ops MCP tool executed: %s", name)
            return _result(rpc_id, {
                "content": [
                    {"type": "text", "text": json.dumps(result, default=str)}
                ]
            })
        return _error(rpc_id, -32601, f"Method '{method}' not found")
    except OpsArgumentError as exc:
        return _error(rpc_id, -32602, str(exc))
    except OpsUnavailable as exc:
        cid = str(uuid.uuid4())
        logger.warning("Ops MCP unavailable (correlation_id=%s): %s", cid, exc)
        return _error(rpc_id, -32002, "Ops MCP is unavailable",
                      status_code=503, data={"correlation_id": cid})
    except Exception:
        cid = str(uuid.uuid4())
        logger.exception("Ops MCP request failed: %s (correlation_id=%s)",
                         method, cid)
        return _error(rpc_id, -32603, "Internal error",
                      data={"correlation_id": cid})

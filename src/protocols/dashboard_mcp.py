# src/protocols/dashboard_mcp.py
"""
Public, unauthenticated, read-only MCP surface for the dashboard.

This is the second half of the Stage 1/2 database boundary: migration 004
created the ``mcp_dashboard_reader`` role and two sanitized views, and this
module is the ONLY code allowed to serve them publicly. It speaks the same
JSON-RPC 2.0 shape as the private server (src/protocols/app.py) and adds
the two primitives the private server does not have: resources and prompts.

SECURITY BOUNDARY -- read this before touching this file:
- This module imports ONLY get_reader_pool from src/core/database. It must
  never import the shared write pool. A test pins
  this: tests/test_dashboard_mcp_public.py::test_module_never_touches_write_pool.
- The route is exempt from BearerAuthMiddleware by EXACT path
  (see _is_exempt_path in auth.py). The exemption is safe only because
  every query below runs against the reader pool, which holds SELECT on
  exactly three sanitized views and nothing else (migrations 004/005).
- Every query is a fixed string with bound parameters. No caller input is
  ever interpolated into SQL, and no raw-SQL tool exists.
- Server-side caps: result limits are clamped to 50, min_score to 0-100,
  and the role itself enforces a 2-second statement timeout.
- Fail-closed: when MCP_DASHBOARD_READER_PASSWORD is empty, all
  data-serving methods answer 503. Listing methods (which need no DB)
  still work, so clients can discover the surface without data leaking.
- The profile://frameworks resource is the exception to the DB rule: it
  serves the curated, public-safe file config/company_frameworks.json
  (no database, no reader pool, no private data by construction -- the
  file holds only public profile content and is approved separately).
  It needs no reader password, so it stays available when the DB
  methods fail closed.
"""
import json
import logging
import uuid
from contextlib import contextmanager
from pathlib import Path

from starlette.requests import Request
from starlette.responses import JSONResponse, Response

from src.core.config import settings
from src.core.database import get_reader_pool

logger = logging.getLogger("de-job-intelligence.public-mcp")

PUBLIC_MCP_PATH = "/public/mcp"

SUPPORTED_PROTOCOL_VERSIONS = frozenset({"2024-11-05", "2025-03-26", "2025-06-18"})
DEFAULT_PROTOCOL_VERSION = "2024-11-05"

MAX_LIMIT = 50
DEFAULT_LIMIT = 20
MAX_OFFSET = 10_000
TOP_SKILLS_LIMIT = 20

OVERVIEW_URI = "jobs://metrics/overview"
TOP_SKILLS_URI = "jobs://metrics/top-skills"
PROFILE_URI = "profile://frameworks"
PROFILE_FILE = Path(__file__).resolve().parent.parent.parent / "config" / "company_frameworks.json"

PUBLIC_RESOURCES = [
    {
        "uri": OVERVIEW_URI,
        "name": "Market overview",
        "description": (
            "Aggregate job-market metrics per category: jobs tracked, "
            "average fit score, high-match jobs, hiring companies, and "
            "last ingestion time. No personal or application data."
        ),
        "mimeType": "application/json",
    },
    {
        "uri": TOP_SKILLS_URI,
        "name": "Top skills in demand",
        "description": (
            "Most frequent skills across tracked postings, counted from "
            "the sanitized skills view. No personal or application data."
        ),
        "mimeType": "application/json",
    },
    {
        "uri": PROFILE_URI,
        "name": "Omkar's public profile: frameworks, experience, projects",
        "description": (
            "Curated public profile data for Sri Omkar: experience, "
            "projects, frameworks, skills, and education. Public-safe "
            "by construction: no sponsorship, rates, salary, private "
            "notes, or non-public contact details."
        ),
        "mimeType": "application/json",
    },
]

PUBLIC_PROMPTS = [
    {
        "name": "market_skill_demand",
        "description": (
            "Ask about hiring demand for a skill, grounded in live "
            "top-skills data. Optional argument: skill."
        ),
        "arguments": [
            {
                "name": "skill",
                "description": "Skill to focus on, e.g. Databricks",
                "required": False,
            }
        ],
    },
    {
        "name": "explain_fit_score",
        "description": (
            "Explain how fit scores are computed on this platform, "
            "grounded in live aggregate metrics."
        ),
        "arguments": [],
    },
]

PUBLIC_TOOLS = [
    {
        "name": "query_jobs_by_criteria",
        "description": (
            "Read-only search over sanitized public postings. Use this "
            "for any request to list, show, or find jobs (recent jobs, "
            "top jobs, jobs for a skill). Filter by skill and/or "
            "minimum fit score; sort 'recent' for newest first, 'fit' "
            "(default) for highest fit score first. Returns public "
            "fields only: no status, sponsorship, notes, metadata, or "
            "application state."
        ),
        "annotations": {
            "readOnlyHint": True,
            "destructiveHint": False,
            "idempotentHint": True,
            "openWorldHint": False,
        },
        "inputSchema": {
            "type": "object",
            "properties": {
                "skill": {
                    "type": "string",
                    "description": (
                        "Tool skill tag exactly as stored, e.g. "
                        "Databricks, Apache Spark, dbt, Kafka. "
                        "Case-insensitive. Job categories such as "
                        "'Data Engineering' or 'DevOps' are NOT skills "
                        "and match nothing -- omit skill for general "
                        "or recent jobs."
                    ),
                },
                "min_score": {
                    "type": "number",
                    "description": "Minimum fit score, 0-100. Defaults to 0.",
                    "default": 0,
                },
                "limit": {
                    "type": "integer",
                    "description": "Maximum rows, 1-50. Defaults to 20.",
                    "default": DEFAULT_LIMIT,
                },
                "offset": {
                    "type": "integer",
                    "description": "Pagination offset, 0-10000. Defaults to 0.",
                    "default": 0,
                },
                "sort": {
                    "type": "string",
                    "enum": ["fit", "recent"],
                    "description": (
                        "'recent' orders newest postings first; 'fit' "
                        "(default) orders highest fit score first. Use "
                        "'recent' whenever the user asks for recent or "
                        "latest jobs."
                    ),
                    "default": "fit",
                },
            },
        },
    },
]


class _ReaderUnavailable(RuntimeError):
    """Raised when the reader pool cannot serve data (fail-closed)."""


@contextmanager
def _reader_connection():
    """Yield a connection from the reader pool, or fail closed."""
    if not settings.MCP_DASHBOARD_READER_PASSWORD:
        raise _ReaderUnavailable(
            "Public MCP reader is not configured: "
            "MCP_DASHBOARD_READER_PASSWORD is empty."
        )
    pool = get_reader_pool()
    with pool.connection() as conn:
        yield conn


def _rows_to_json(rows):
    return json.loads(json.dumps(rows, default=str))


def _rows_as_dicts(rows, columns):
    """Rows as self-describing objects. The reader cursor returns plain
    tuples, so a bare JSON array forces every consumer (including small
    chat models) to guess field meanings positionally -- the root cause
    of category rows being narrated as individual jobs. Dict-shaped
    rows pass through; tuple rows are zipped with the SELECT columns."""
    out = []
    for row in rows or []:
        if isinstance(row, dict):
            out.append(_rows_to_json([row])[0])
        else:
            out.append(_rows_to_json([dict(zip(columns, row))])[0])
    return out


def _date_only(value):
    """ISO date (YYYY-MM-DD) from a timestamp value, or None. Chat
    answers must never echo raw timestamps with microseconds."""
    if value is None:
        return None
    text = str(value)
    return text[:10] if len(text) >= 10 else text


def _read_profile_data():
    """Read and validate the curated public profile file. Raises
    ValueError when the file is missing or not valid JSON, so the
    handler can answer a JSON-RPC error instead of serving partial
    or stale data."""
    with open(PROFILE_FILE, encoding="utf-8") as fh:
        data = json.load(fh)
    if not isinstance(data, dict):
        raise ValueError("profile file must contain a JSON object")
    return data


# ---------------------------------------------------------------- queries
# fit_score is stored as TEXT, so every numeric comparison goes through a
# CASE guard: CASE guarantees the regex check runs before the cast, while
# a plain `AND` in WHERE would let the planner cast first and fail on
# non-numeric values. Same pattern as migration 004's metrics view.


_OVERVIEW_COLUMNS = [
    "job_category",
    "total_jobs_tracked",
    "average_fit_score",
    "high_match_jobs",
    "unique_hiring_companies",
    "last_ingested_at",
]
_TOP_SKILL_COLUMNS = ["skill", "job_count"]
_JOB_COLUMNS = [
    "job_id",
    "title",
    "company",
    "location",
    "job_category",
    "fit_score",
    "saved_at",
    "job_url",
    "description_preview",
    "match_score",
]


def _fetch_overview(conn):
    """Aggregate metrics per job CATEGORY, wrapped so no consumer can
    mistake category rows for individual job postings."""
    with conn.cursor() as cur:
        cur.execute(
            "SELECT job_category, total_jobs_tracked, average_fit_score, "
            "high_match_jobs, unique_hiring_companies, last_ingested_at "
            "FROM scout.v_dashboard_market_metrics "
            "ORDER BY total_jobs_tracked DESC"
        )
        categories = _rows_as_dicts(cur.fetchall(), _OVERVIEW_COLUMNS)
    for row in categories:
        row["last_ingested_at"] = _date_only(row.get("last_ingested_at"))
    return {
        "note": (
            "Aggregate counts per job category. These rows are "
            "categories, NOT individual job postings. To list actual "
            "jobs, call query_jobs_by_criteria."
        ),
        "categories": categories,
    }


def _fetch_top_skills(conn, limit=TOP_SKILLS_LIMIT):
    with conn.cursor() as cur:
        cur.execute(
            "SELECT skill, count(*) AS job_count "
            "FROM scout.v_dashboard_job_skills "
            "GROUP BY skill ORDER BY job_count DESC, skill ASC LIMIT %s",
            (limit,),
        )
        return _rows_as_dicts(cur.fetchall(), _TOP_SKILL_COLUMNS)


def _fetch_skill_count(conn, skill):
    with conn.cursor() as cur:
        cur.execute(
            "SELECT count(*) AS job_count FROM scout.v_dashboard_job_skills "
            "WHERE skill = %s",
            (skill,),
        )
        row = cur.fetchone()
        if not row:
            return 0
        # Same tuple-vs-dict reality as _rows_to_json: the reader cursor
        # returns plain tuples, so accept both shapes.
        return row["job_count"] if isinstance(row, dict) else row[0]


def _query_jobs(conn, skill, min_score, limit, offset=0, sort="fit"):
    # Score expression reused in SELECT and WHERE so ordering and
    # filtering agree, and so no non-numeric fit_score is ever cast.
    score_expr = (
        "CASE WHEN btrim(a.fit_score::text) ~ '^[0-9]+(\\.[0-9]+)?$' "
        "THEN btrim(a.fit_score::text)::numeric ELSE NULL END"
    )
    params = []
    join = ""
    if skill:
        join = (
            " JOIN scout.v_dashboard_job_skills s "
            "ON s.job_id = a.job_id AND s.skill = %s"
        )
        params.append(skill)
    params.extend([min_score, limit])
    offset_clause = ""
    if offset > 0:
        offset_clause = " OFFSET %s"
        params.append(offset)
    # Fixed strings only -- sort is validated against an allowlist in
    # _clean_sort before it can reach this branch.
    order_by = (
        "a.saved_at DESC NULLS LAST, match_score DESC NULLS LAST"
        if sort == "recent"
        else "match_score DESC NULLS LAST, a.saved_at DESC NULLS LAST"
    )
    sql = (
        "SELECT a.job_id, a.title, a.company, a.location, a.job_category, "
        "a.fit_score, a.saved_at, a.job_url, a.description_preview, "
        f"{score_expr} AS match_score "
        "FROM scout.v_dashboard_job_analytics a "
        f"{join} "
        f"WHERE {score_expr} >= %s "
        f"ORDER BY {order_by} "
        f"LIMIT %s{offset_clause}"
    )
    with conn.cursor() as cur:
        cur.execute(sql, tuple(params))
        jobs = _rows_as_dicts(cur.fetchall(), _JOB_COLUMNS)
    for row in jobs:
        row["saved_at"] = _date_only(row.get("saved_at"))
    return jobs


# ------------------------------------------------------------------ args


def _clamp_min_score(value):
    if value is None:
        return 0
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError("min_score must be a number")
    return max(0, min(100, value))


def _clamp_limit(value):
    if value is None:
        return DEFAULT_LIMIT
    if isinstance(value, bool) or not isinstance(value, int):
        raise ValueError("limit must be an integer")
    return max(1, min(MAX_LIMIT, value))


def _clamp_offset(value):
    if value is None:
        return 0
    if isinstance(value, bool) or not isinstance(value, int):
        raise ValueError("offset must be an integer")
    return max(0, min(MAX_OFFSET, value))


def _clean_skill(value):
    if value is None:
        return None
    if not isinstance(value, str):
        raise ValueError("skill must be a string")
    if len(value) > 100:
        raise ValueError("skill must be at most 100 characters")
    cleaned = value.strip().lower()
    return cleaned or None


def _clean_sort(value):
    if value is None:
        return "fit"
    if not isinstance(value, str) or value.strip().lower() not in ("fit", "recent"):
        raise ValueError("sort must be 'fit' or 'recent'")
    return value.strip().lower()


# ---------------------------------------------------------------- handler


def _error(rpc_id, code, message, status_code=200, data=None):
    error_obj = {"code": code, "message": message}
    if data is not None:
        error_obj["data"] = data
    return JSONResponse(
        {
            "jsonrpc": "2.0",
            "id": rpc_id,
            "error": error_obj,
        },
        status_code=status_code,
    )


def _result(rpc_id, result):
    return JSONResponse({"jsonrpc": "2.0", "id": rpc_id, "result": result})


async def handle_public_rpc(request: Request) -> JSONResponse | Response:
    try:
        payload = await request.json()
    except Exception:
        return JSONResponse(
            {"jsonrpc": "2.0", "error": {"code": -32700, "message": "Parse error"}, "id": None},
            status_code=400,
        )

    if not isinstance(payload, dict):
        return JSONResponse(
            {"jsonrpc": "2.0", "error": {"code": -32600, "message": "Invalid Request"}, "id": None},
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
            requested_version = params.get("protocolVersion")
            negotiated_version = (
                requested_version
                if requested_version in SUPPORTED_PROTOCOL_VERSIONS
                else DEFAULT_PROTOCOL_VERSION
            )
            return _result(
                rpc_id,
                {
                    "protocolVersion": negotiated_version,
                    "serverInfo": {"name": "de-job-intelligence-public", "version": "1.0.0"},
                    "capabilities": {"resources": {}, "prompts": {}, "tools": {}},
                },
            )

        if method == "notifications/initialized":
            return Response(status_code=202)

        if method == "ping":
            return _result(rpc_id, {})

        if method == "resources/list":
            return _result(rpc_id, {"resources": PUBLIC_RESOURCES})

        if method == "resources/read":
            uri = params.get("uri")
            # The profile resource serves a curated file, not the DB:
            # answer it before touching the reader pool, so it stays
            # available when the DB methods fail closed.
            if uri == PROFILE_URI:
                try:
                    data = _read_profile_data()
                except Exception:
                    cid = str(uuid.uuid4())
                    logger.exception("Public MCP profile read failed (correlation_id=%s)", cid)
                    return _error(
                        rpc_id,
                        -32603,
                        "Profile data unavailable",
                        data={"correlation_id": cid},
                    )
                return _result(
                    rpc_id,
                    {
                        "contents": [
                            {
                                "uri": uri,
                                "mimeType": "application/json",
                                "text": json.dumps(data, default=str),
                            }
                        ]
                    },
                )
            with _reader_connection() as conn:
                if uri == OVERVIEW_URI:
                    data = _fetch_overview(conn)
                elif uri == TOP_SKILLS_URI:
                    data = _fetch_top_skills(conn)
                else:
                    return _error(rpc_id, -32602, f"Unknown resource uri: {uri!r}")
            return _result(
                rpc_id,
                {
                    "contents": [
                        {
                            "uri": uri,
                            "mimeType": "application/json",
                            "text": json.dumps(data, default=str),
                        }
                    ]
                },
            )

        if method == "prompts/list":
            return _result(rpc_id, {"prompts": PUBLIC_PROMPTS})

        if method == "prompts/get":
            name = params.get("name")
            arguments = params.get("arguments", {}) or {}
            if not isinstance(arguments, dict):
                return _error(rpc_id, -32602, "arguments must be an object")
            with _reader_connection() as conn:
                if name == "market_skill_demand":
                    try:
                        skill = _clean_skill(arguments.get("skill"))
                    except ValueError as exc:
                        return _error(rpc_id, -32602, str(exc))
                    top = _fetch_top_skills(conn, limit=10)
                    focus = (
                        {"skill": skill, "job_count": _fetch_skill_count(conn, skill)}
                        if skill
                        else None
                    )
                    text = (
                        "You are the Job Market Analyst for Sri Omkar's data "
                        "platform. Answer using ONLY the market data below. "
                        "If the answer cannot be verified from this data, say "
                        "so plainly; do not invent details.\n\n"
                        f"TOP SKILLS: {json.dumps(top, default=str)}\n"
                        + (
                            f"FOCUS SKILL: {json.dumps(focus, default=str)}\n"
                            if focus
                            else ""
                        )
                    )
                elif name == "explain_fit_score":
                    overview = _fetch_overview(conn)
                    text = (
                        "You are the Job Market Analyst for Sri Omkar's data "
                        "platform. Explain how fit scores work, using ONLY "
                        "the facts below. Fit scores are computed locally by "
                        "keyword and taxonomy matching (rapidfuzz and "
                        "rank-bm25) against each posting's skills, scaled "
                        "0-100; they are not LLM judgments. If a detail "
                        "cannot be verified from the data below, say so "
                        "plainly; do not invent details.\n\n"
                        f"AGGREGATE METRICS: {json.dumps(overview, default=str)}"
                    )
                else:
                    return _error(rpc_id, -32602, f"Unknown prompt: {name!r}")
            return _result(
                rpc_id,
                {"messages": [{"role": "user", "content": {"type": "text", "text": text}}]},
            )

        if method == "tools/list":
            return _result(rpc_id, {"tools": PUBLIC_TOOLS})

        if method == "tools/call":
            name = params.get("name")
            if name != "query_jobs_by_criteria":
                return _error(rpc_id, -32602, f"Unknown tool: {name!r}")
            arguments = params.get("arguments", {}) or {}
            if not isinstance(arguments, dict):
                return _error(rpc_id, -32602, "arguments must be an object")
            try:
                skill = _clean_skill(arguments.get("skill"))
                min_score = _clamp_min_score(arguments.get("min_score"))
                limit = _clamp_limit(arguments.get("limit"))
                offset = _clamp_offset(arguments.get("offset"))
                sort = _clean_sort(arguments.get("sort"))
            except ValueError as exc:
                return _error(rpc_id, -32602, str(exc))
            with _reader_connection() as conn:
                rows = _query_jobs(
                    conn, skill, min_score, limit, offset=offset, sort=sort
                )
                hint = None
                if not rows and skill:
                    # Deterministic recovery guidance: a category name
                    # passed as skill matches nothing, and a small chat
                    # model otherwise concludes no jobs exist. Name
                    # real skill tags and the retry that works.
                    top = _fetch_top_skills(conn, limit=5)
                    examples = ", ".join(
                        str(row.get("skill")) for row in top if row.get("skill")
                    )
                    hint = (
                        f"No postings are tagged with skill '{skill}'. "
                        "The skill filter matches tool skill tags"
                        + (f" such as: {examples}. " if examples else ". ")
                        + "Job categories like 'Data Engineering' are "
                        "not skills. Retry without the skill filter "
                        "for general or recent jobs."
                    )
            logger.info("Public MCP tool executed: %s", name)
            payload = {"jobs": rows, "count": len(rows), "sort": sort}
            if hint:
                payload["hint"] = hint
            return _result(
                rpc_id,
                {
                    "content": [
                        {"type": "text", "text": json.dumps(payload, default=str)}
                    ]
                },
            )

        return _error(rpc_id, -32601, f"Method '{method}' not found")
    except _ReaderUnavailable as exc:
        cid = str(uuid.uuid4())
        logger.warning("Public MCP reader unavailable (correlation_id=%s): %s", cid, exc)
        return _error(
            rpc_id,
            -32002,
            "Public MCP reader is unavailable",
            status_code=503,
            data={"correlation_id": cid},
        )
    except Exception:
        cid = str(uuid.uuid4())
        logger.exception("Public MCP request failed: %s (correlation_id=%s)", method, cid)
        return _error(
            rpc_id,
            -32603,
            "Internal error",
            data={"correlation_id": cid},
        )

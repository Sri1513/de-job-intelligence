# src/protocols/ops_http.py
"""Day 4 ops HTTP glue on the existing Starlette MCP app.

Three routes, no new server, no new MCP tool (the six-tool contract
on /mcp/ops is untouched):
- GET  /ops/artifacts/{id}  ops token or owner: serve the exact
  hash-verified PDF for a resume_artifacts row (browser agent
  downloads what Friday rendered; it never re-checks tailoring).
- POST /ops/artifacts       owner only: Friday registers a rendered
  PDF (multipart: file + application_id/template_version/
  profile_brief_version/page_count/file_name). Server computes
  sha256, stores bytes under private/artifacts/, flips the
  application to resume_ready. This is an HTTP POST rather than a
  seventh MCP tool precisely to keep the slim door at six tools.
- POST /ops/outreach/send   owner only: Friday sends recruiter
  email via src/workers/ops_outreach (Gmail tokens are never burned
  by the browser agent). Ops token is rejected here by design.

Auth mirrors ops_mcp: fail closed 503 without OPS_MCP_TOKEN, ops
token accepted by BearerAuthMiddleware only on the artifact GET
(see auth.py), everything else needs the owner's full-scope
credential. Queries run only through the ops_app_user pool.
"""
import asyncio
import hashlib
import json
import logging
import re
import uuid

from psycopg.rows import dict_row
from starlette.requests import Request
from starlette.responses import JSONResponse, Response

from src.core.config import settings
from src.core.database import get_ops_pool
from src.core.ops_artifacts import (
    ArtifactMismatch,
    ArtifactMissing,
    load_verified_artifact,
    store_artifact_bytes,
)
from src.protocols.scopes import ALL_SCOPES, scopes_for_request

logger = logging.getLogger("de-job-intelligence.ops-http")

MAX_PDF_BYTES = 900_000  # under the guard's 1 MB request cap


def _is_owner(request) -> bool:
    return not request.scope.get("ops_token") \
        and scopes_for_request(request) == ALL_SCOPES


def _ops_or_owner(request) -> bool:
    return bool(request.scope.get("ops_token")) or _is_owner(request)


def _err(code, status):
    return JSONResponse({"error": code}, status_code=status)


def _conn():
    if not settings.OPS_APP_PASSWORD:
        raise RuntimeError("OPS_APP_PASSWORD is not set")
    conn = get_ops_pool().getconn()
    conn.row_factory = dict_row
    return conn


def _fetch_artifact(artifact_id):
    conn = _conn()
    try:
        with conn.cursor() as cur:
            cur.execute(
                "SELECT id, application_id, file_name, storage_uri, sha256 "
                "FROM ops.resume_artifacts WHERE id = %s",
                (artifact_id,),
            )
            return cur.fetchone()
    finally:
        get_ops_pool().putconn(conn)


async def get_artifact(request: Request) -> Response:
    if not settings.OPS_MCP_TOKEN:
        return _err("ops_not_configured", 503)
    if not _ops_or_owner(request):
        return _err("ops_scope_required", 403)
    try:
        artifact_id = uuid.UUID(request.path_params["artifact_id"])
    except (ValueError, KeyError):
        return _err("artifact_not_found", 404)
    try:
        row = await asyncio.to_thread(_fetch_artifact, artifact_id)
    except RuntimeError:
        return _err("ops_unavailable", 503)
    if row is None:
        return _err("artifact_not_found", 404)
    try:
        data = await asyncio.to_thread(load_verified_artifact, row)
    except ArtifactMissing:
        return _err("artifact_file_missing", 404)
    except ArtifactMismatch:
        logger.error("artifact %s sha256 mismatch; refusing to serve", artifact_id)
        return _err("artifact_hash_mismatch", 409)
    filename = re.sub(r"[^A-Za-z0-9 ._-]", "_", row["file_name"] or "resume.pdf")
    return Response(
        data,
        media_type="application/pdf",
        headers={
            "Content-Disposition": f'attachment; filename="{filename}"',
            "X-Artifact-Sha256": row["sha256"],
        },
    )


def _register(application_id, data, meta):
    artifact_id = uuid.uuid4()
    uri = store_artifact_bytes(artifact_id, data)
    digest = hashlib.sha256(data).hexdigest()
    conn = _conn()
    try:
        with conn.cursor() as cur:
            cur.execute(
                "INSERT INTO ops.resume_artifacts "
                "(id, application_id, file_name, storage_uri, sha256, "
                " file_size_bytes, page_count, template_version, "
                " profile_brief_version) "
                "VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s)",
                (artifact_id, application_id, meta["file_name"], uri, digest,
                 len(data), meta["page_count"], meta["template_version"],
                 meta["profile_brief_version"]),
            )
            cur.execute(
                "UPDATE ops.applications SET resume_artifact_id = %s, "
                "status = 'resume_ready', updated_at = now() WHERE id = %s "
                "AND status IN ('gated', 'tailoring', 'resume_ready')",
                (artifact_id, application_id),
            )
            flipped = cur.rowcount
            cur.execute(
                "INSERT INTO ops.events (application_id, event_type, actor, "
                "message, payload) VALUES (%s, 'resume_ready', 'friday', %s, %s::jsonb)",
                (application_id, "Resume artifact registered",
                 json.dumps({"artifact_id": str(artifact_id), "sha256": digest})),
            )
        conn.commit()
    finally:
        get_ops_pool().putconn(conn)
    return {"artifact_id": str(artifact_id), "sha256": digest,
            "file_size_bytes": len(data), "status_flipped": bool(flipped)}


async def register_artifact(request: Request) -> JSONResponse:
    if not settings.OPS_MCP_TOKEN:
        return _err("ops_not_configured", 503)
    if not _is_owner(request):
        return _err("owner_scope_required", 403)
    form = await request.form()
    upload = form.get("file")
    if upload is None or not hasattr(upload, "read"):
        return _err("file_required", 400)
    try:
        application_id = uuid.UUID(str(form.get("application_id", "")))
        page_count = int(form.get("page_count", 0))
    except ValueError:
        return _err("invalid_metadata", 400)
    if not 1 <= page_count <= 6:
        return _err("invalid_page_count", 400)
    data = await upload.read()
    if not data.startswith(b"%PDF") or len(data) > MAX_PDF_BYTES:
        return _err("invalid_pdf", 400)
    meta = {
        "file_name": str(form.get("file_name") or "resume.pdf")[:200],
        "page_count": page_count,
        "template_version": str(form.get("template_version") or "unknown")[:100],
        "profile_brief_version": str(form.get("profile_brief_version") or "unknown")[:100],
    }
    try:
        result = await asyncio.to_thread(_register, application_id, data, meta)
    except RuntimeError:
        return _err("ops_unavailable", 503)
    except Exception:  # noqa: BLE001 - compact code, details in logs
        logger.exception("artifact register failed")
        return _err("register_failed", 500)
    return JSONResponse(result, status_code=201)


async def send_outreach(request: Request) -> JSONResponse:
    if not settings.OPS_MCP_TOKEN:
        return _err("ops_not_configured", 503)
    if not _is_owner(request):
        return _err("owner_scope_required", 403)
    try:
        payload = await request.json()
        application_id = uuid.UUID(str(payload["application_id"]))
    except Exception:  # noqa: BLE001
        return _err("invalid_request", 400)
    from src.workers.ops_outreach import send_ops_outreach

    try:
        result = await asyncio.to_thread(
            send_ops_outreach,
            application_id,
            to=str(payload.get("to", "")),
            subject=str(payload.get("subject", "")),
            body=str(payload.get("body", "")),
            kind=str(payload.get("kind") or "initial")[:50],
            cc=payload.get("cc"),
            cc_flagged=bool(payload.get("cc_flagged")),
            artifact_id=payload.get("artifact_id"),
        )
    except (ValueError, ArtifactMissing, ArtifactMismatch) as exc:
        return JSONResponse({"error": "send_rejected", "detail": str(exc)},
                            status_code=400)
    except RuntimeError:
        return _err("ops_unavailable", 503)
    except Exception:  # noqa: BLE001
        logger.exception("ops outreach send failed")
        return _err("send_failed", 500)
    return JSONResponse(result)

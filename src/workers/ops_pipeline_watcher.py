"""Pipeline handoff watcher: Antigravity batch done -> notify Friday.

Omkar 2026-12-29: Antigravity scrapes in batches (~20); when a batch
lands, Friday must step in -- gate + fit score, Gemini-tailored
resumes, resume_ready, then ping Antigravity to apply. Before this
watcher there was no notification at all: scraped rows sat ungated
until Friday happened to look.

How the notification reaches Friday (two independent triggers, both
deduped by ops.pipeline_notifications.dedupe_key, migration 018):
  1. ops_report_run: a finished Antigravity scrape run inserts a
     'batch_done' notification immediately (src/protocols/ops_mcp.py).
  2. This watcher (VM cron, every 5 min): scans for applications
     still 'scraped' with no gate decision and inserts one
     'needs_gate' notification each, plus 'resume_ready' rows for
     artifacts awaiting the Antigravity ping. This catches batches
     where Antigravity ingested but never reported the run.
Friday's scheduled check (Muse cron 'ops-pipeline-check') polls
pending notifications, does the gating/tailoring, pings Antigravity,
and acks. Rows whose application moved past the creating state are
auto-acked here, so a missed ack never re-alerts forever.

Cron (VM, every 5 min alongside ops_outreach):
  */5 * * * * cd /opt/projects/de-job-intelligence && docker compose exec -T mcp-server python -m src.workers.ops_pipeline_watcher --live >> logs/ops_pipeline_watcher.log 2>&1
"""
import argparse
import json
import logging
from contextlib import contextmanager

from psycopg.rows import dict_row

from src.core.config import settings
from src.core.database import get_ops_pool

logger = logging.getLogger("de-job-intelligence.ops_pipeline_watcher")

# Only recent scrape runs raise batch_done; older history is not news.
BATCH_DONE_WINDOW = "7 days"


@contextmanager
def _ops_conn(conn=None):
    if conn is not None:
        yield conn
        return
    if not settings.OPS_APP_PASSWORD:
        raise RuntimeError("OPS_APP_PASSWORD is not set")
    with get_ops_pool().connection() as pooled:
        pooled.row_factory = dict_row
        yield pooled


def _event(cur, application_id, agent_run_id, event_type, message, payload):
    cur.execute(
        "INSERT INTO ops.events "
        "(application_id, agent_run_id, event_type, actor, message, payload) "
        "VALUES (%s, %s, %s, 'watcher', %s, %s::jsonb)",
        (application_id, agent_run_id, event_type, message,
         json.dumps(payload)),
    )


def scan(conn=None, live=False):
    """One watcher pass. Returns counts; writes only when live=True.

    Dry-run reports what WOULD be created (pending candidates not yet
    notified) without inserting.
    """
    with _ops_conn(conn) as db:
        with db.cursor() as cur:
            if not live:
                cur.execute(
                    "SELECT count(*) AS n FROM ops.applications a "
                    "WHERE a.status = 'scraped' AND a.gate_decision IS NULL "
                    "AND NOT EXISTS (SELECT 1 FROM ops.pipeline_notifications p "
                    "  WHERE p.dedupe_key = 'needs_gate:' || a.id::text)"
                )
                would_gate = cur.fetchone()["n"]
                cur.execute(
                    "SELECT kind, count(*) AS n FROM ops.pipeline_notifications "
                    "WHERE status = 'pending' GROUP BY kind"
                )
                pending = {r["kind"]: r["n"] for r in cur.fetchall()}
                return {"live": False, "would_create_needs_gate": would_gate,
                        "pending": pending}

            # 1. needs_gate: every scraped/ungated application, deduped.
            cur.execute(
                "INSERT INTO ops.pipeline_notifications "
                "(kind, dedupe_key, application_id, payload) "
                "SELECT 'needs_gate', 'needs_gate:' || a.id::text, a.id, "
                "  jsonb_build_object('title', a.title_snapshot, "
                "                     'company', a.company_normalized, "
                "                     'source', a.source_snapshot) "
                "FROM ops.applications a "
                "WHERE a.status = 'scraped' AND a.gate_decision IS NULL "
                "ON CONFLICT (dedupe_key) DO NOTHING "
                "RETURNING application_id"
            )
            new_gate = [str(r["application_id"]) for r in cur.fetchall()]
            for app_id in new_gate:
                _event(cur, app_id, None, "pipeline_needs_gate",
                       "Scraped batch landed; Friday to gate + fit score",
                       {"application_id": app_id})

            # 2. batch_done fallback: finished scrape runs not yet
            # notified (ops_report_run normally beats us to it).
            cur.execute(
                "INSERT INTO ops.pipeline_notifications "
                "(kind, dedupe_key, agent_run_id, payload) "
                "SELECT 'batch_done', 'batch_done:' || r.id::text, r.id, "
                "  jsonb_build_object('items_attempted', r.items_attempted, "
                "                     'items_succeeded', r.items_succeeded, "
                "                     'items_failed', r.items_failed) "
                "FROM ops.agent_runs r "
                "WHERE r.agent = 'antigravity' AND r.run_type = 'scrape' "
                "AND r.status IN ('succeeded', 'partial') "
                "AND r.finished_at > now() - %s::interval "
                "ON CONFLICT (dedupe_key) DO NOTHING "
                "RETURNING agent_run_id",
                (BATCH_DONE_WINDOW,),
            )
            new_batches = [str(r["agent_run_id"]) for r in cur.fetchall()]
            for run_id in new_batches:
                _event(cur, None, run_id, "pipeline_batch_done",
                       "Antigravity scrape batch done; Friday notified",
                       {"agent_run_id": run_id})

            # 3. resume_ready awaiting the Antigravity apply ping.
            # Dedupe includes the artifact so a rebuilt resume re-pings.
            cur.execute(
                "INSERT INTO ops.pipeline_notifications "
                "(kind, dedupe_key, application_id, payload) "
                "SELECT 'resume_ready', "
                "  'resume_ready:' || a.id::text || ':' || "
                "    COALESCE(a.resume_artifact_id::text, 'none'), a.id, "
                "  jsonb_build_object('title', a.title_snapshot, "
                "                     'company', a.company_normalized) "
                "FROM ops.applications a WHERE a.status = 'resume_ready' "
                "ON CONFLICT (dedupe_key) DO NOTHING "
                "RETURNING application_id"
            )
            new_ready = [str(r["application_id"]) for r in cur.fetchall()]

            # 4. Auto-ack resolved rows: application moved past the
            # state that created the notification.
            cur.execute(
                "UPDATE ops.pipeline_notifications p "
                "SET status = 'acked', acked_at = now(), acked_by = 'watcher' "
                "FROM ops.applications a "
                "WHERE p.application_id = a.id AND p.status = 'pending' "
                "AND ((p.kind = 'needs_gate' AND a.status <> 'scraped') "
                "  OR (p.kind = 'resume_ready' "
                "      AND a.status <> 'resume_ready')) "
                "RETURNING p.id"
            )
            acked = len(cur.fetchall())

            cur.execute(
                "SELECT kind, count(*) AS n FROM ops.pipeline_notifications "
                "WHERE status = 'pending' GROUP BY kind"
            )
            pending = {r["kind"]: r["n"] for r in cur.fetchall()}
        db.commit()
    result = {
        "live": True,
        "new_needs_gate": len(new_gate),
        "new_batch_done": len(new_batches),
        "new_resume_ready": len(new_ready),
        "auto_acked": acked,
        "pending": pending,
        "needs_gate_application_ids": new_gate,
    }
    if new_gate or new_batches or new_ready:
        logger.info("pipeline handoff pending for Friday: %s",
                    json.dumps(result))
    return result


def ack(kind, conn=None, acked_by="friday"):
    """Ack all pending notifications of a kind (Friday finished them)."""
    with _ops_conn(conn) as db:
        with db.cursor() as cur:
            cur.execute(
                "UPDATE ops.pipeline_notifications "
                "SET status = 'acked', acked_at = now(), acked_by = %s "
                "WHERE kind = %s AND status = 'pending' RETURNING id",
                (acked_by, kind),
            )
            n = len(cur.fetchall())
        db.commit()
    return n


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--live", action="store_true",
                    help="write notifications (default dry-run)")
    ap.add_argument("--ack", metavar="KIND",
                    help="ack all pending notifications of KIND and exit")
    args = ap.parse_args()
    logging.basicConfig(level=logging.INFO,
                        format="%(asctime)s %(levelname)s %(message)s")
    if args.ack:
        print(json.dumps({"acked": ack(args.ack), "kind": args.ack}))
        return
    print(json.dumps(scan(live=args.live)))


if __name__ == "__main__":
    main()

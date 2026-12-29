"""Ops Gmail sender + reply watcher (Day 4 orchestration glue).

REUSE, not rebuild: the Gmail service construction and thread reply
detection come from src/workers/followup_dag.py (the live follow-up
DAG); the draft-only HTML composer in src/synthesis/gmail_client.py
cannot attach files and is not used here. What is new is only the
ops-schema bookkeeping around a send:

send_ops_outreach(): claim-first idempotency -- INSERT the outbound
ops.outreach_messages row (extra.kind) before touching Gmail; the
migration-015 unique index on (application_id, extra.kind) makes a
second send for the same application+kind impossible, concurrent or
not. A claim row left without gmail_message_id means a crash between
claim and send: it is reported as 'claimed_unverified' and never
auto-resent (owner reviews; delete the row to retry deliberately).

watch_replies(): cron-able like followup_dag (dry-run default,
--live to write). Marks reply_received_at, moves the application to
'replied' with needs_human_reason='reply_needs_review' (migration
015), writes an event. Conservative: no interview row is created --
there is no reply classifier in the platform to reuse, so scheduling
stays an owner decision.

Cron (VM, alongside the follow-up DAG):
  docker compose exec -T mcp-server python -m src.workers.ops_outreach --live
"""
import argparse
import base64
import json
import logging
from contextlib import contextmanager
from email.message import EmailMessage

from psycopg.rows import dict_row

from src.core.config import settings
from src.core.database import get_ops_pool
from src.core.ops_artifacts import load_verified_artifact
from src.workers.followup_dag import gmail_service, thread_has_reply

logger = logging.getLogger("de-job-intelligence.ops_outreach")

MAX_BODY = 60_000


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


def _event(cur, application_id, event_type, message, payload=None):
    cur.execute(
        "INSERT INTO ops.events (application_id, event_type, actor, message, payload) "
        "VALUES (%s, %s, 'friday', %s, %s::jsonb)",
        (application_id, event_type, message, json.dumps(payload or {})),
    )


def _existing_outreach(cur, application_id, kind):
    cur.execute(
        "SELECT id, gmail_message_id, gmail_thread_id FROM ops.outreach_messages "
        "WHERE application_id = %s AND direction = 'outbound' AND channel = 'gmail' "
        "AND extra ->> 'kind' = %s",
        (application_id, kind),
    )
    return cur.fetchone()


def send_ops_outreach(application_id, *, to, subject, body, kind="initial",
                      cc=None, cc_flagged=False, artifact_id=None,
                      svc=None, conn=None):
    """Send one ops outreach email; idempotent per application+kind.

    cc_flagged=True with no explicit cc falls back to OPS_OUTREACH_CC
    (the helper copy address lives in .env, never in code).
    Returns {status: sent|already_sent|claimed_unverified, ...}.
    """
    if not to or "@" not in to:
        raise ValueError("recipient email required")
    if not subject or not body or len(body) > MAX_BODY:
        raise ValueError("subject and body (<=60k) required")
    cc = cc or (settings.OPS_OUTREACH_CC if cc_flagged else None) or None

    with _ops_conn(conn) as db:
        with db.cursor() as cur:
            existing = _existing_outreach(cur, application_id, kind)
            if existing:
                status = "already_sent" if existing["gmail_message_id"] \
                    else "claimed_unverified"
                return {"status": status, "outreach_id": str(existing["id"]),
                        "gmail_message_id": existing["gmail_message_id"],
                        "gmail_thread_id": existing["gmail_thread_id"]}

            attachment = None
            if artifact_id:
                cur.execute(
                    "SELECT id, file_name, storage_uri, sha256 "
                    "FROM ops.resume_artifacts WHERE id = %s AND application_id = %s",
                    (artifact_id, application_id),
                )
                row = cur.fetchone()
                if row is None:
                    raise ValueError("artifact not found for application")
                # Hash-verified bytes or hard stop -- never attach blind.
                attachment = (row["file_name"], load_verified_artifact(row))

            cur.execute(
                "INSERT INTO ops.outreach_messages "
                "(application_id, direction, channel, to_address, cc_address, "
                " subject, body_preview, extra) "
                "VALUES (%s, 'outbound', 'gmail', %s, %s, %s, %s, %s::jsonb) "
                "RETURNING id",
                (application_id, to, cc, subject, body[:500],
                 json.dumps({"kind": kind, "state": "sending"})),
            )
            outreach_id = cur.fetchone()["id"]
        db.commit()  # claim durable BEFORE Gmail: crash != double-send

        svc = svc or gmail_service()
        em = EmailMessage()
        em["To"] = to
        if cc:
            em["Cc"] = cc
        em["Subject"] = subject
        em.set_content(body)
        if attachment:
            em.add_attachment(attachment[1], maintype="application",
                              subtype="pdf", filename=attachment[0])
        raw = base64.urlsafe_b64encode(em.as_bytes()).decode()
        sent = svc.users().messages().send(
            userId="me", body={"raw": raw}).execute()

        with db.cursor() as cur:
            cur.execute(
                "UPDATE ops.outreach_messages SET gmail_message_id = %s, "
                "gmail_thread_id = %s, sent_at = now(), "
                "extra = extra || '{\"state\": \"sent\"}'::jsonb WHERE id = %s",
                (sent["id"], sent["threadId"], outreach_id),
            )
            cur.execute(
                "UPDATE ops.applications SET status = 'submitted', "
                "submission_channel = 'recruiter_email', recipient_email = %s, "
                "submitted_at = now(), updated_at = now() WHERE id = %s",
                (to, application_id),
            )
            _event(cur, application_id, "outreach_sent",
                   f"Gmail {kind} sent to {to}",
                   {"outreach_id": str(outreach_id), "kind": kind,
                    "gmail_message_id": sent["id"]})
        db.commit()
        return {"status": "sent", "outreach_id": str(outreach_id),
                "gmail_message_id": sent["id"],
                "gmail_thread_id": sent["threadId"]}


def watch_replies(svc=None, live=False, conn=None, limit=50):
    """Flag replies on tracked ops threads. Returns count found."""
    svc = svc or gmail_service()
    my_email = svc.users().getProfile(userId="me").execute()["emailAddress"]
    with _ops_conn(conn) as db:
        with db.cursor() as cur:
            cur.execute(
                "SELECT id, application_id, gmail_thread_id "
                "FROM ops.outreach_messages "
                "WHERE direction = 'outbound' AND channel = 'gmail' "
                "AND gmail_thread_id IS NOT NULL AND reply_received_at IS NULL "
                "AND sent_at > now() - interval '14 days' "
                "ORDER BY sent_at DESC LIMIT %s",
                (limit,),
            )
            rows = cur.fetchall()
        found = 0
        for row in rows:
            try:
                replied, replied_at = thread_has_reply(
                    svc, row["gmail_thread_id"], my_email)
            except Exception:  # noqa: BLE001 - one bad thread never sinks scan
                logger.exception("reply scan failed for outreach %s", row["id"])
                continue
            if not replied:
                continue
            found += 1
            logger.info("reply on application %s at %s",
                        row["application_id"], replied_at)
            if not live:
                continue
            with db.cursor() as cur:
                cur.execute(
                    "UPDATE ops.outreach_messages SET reply_received_at = %s "
                    "WHERE id = %s AND reply_received_at IS NULL",
                    (replied_at, row["id"]),
                )
                cur.execute(
                    "UPDATE ops.applications SET status = 'replied', "
                    "needs_human_reason = 'reply_needs_review', "
                    "updated_at = now() WHERE id = %s "
                    "AND status NOT IN ('interviewing', 'withdrawn')",
                    (row["application_id"],),
                )
                _event(cur, row["application_id"], "reply_received",
                       "Recruiter reply detected; owner review required",
                       {"outreach_id": str(row["id"])})
            db.commit()
        return found


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--live", action="store_true",
                    help="write DB (default dry-run, matching followup_dag)")
    args = ap.parse_args()
    logging.basicConfig(level=logging.INFO,
                        format="%(asctime)s %(levelname)s %(message)s")
    found = watch_replies(live=args.live)
    logger.info("done: replies=%d live=%s", found, args.live)


if __name__ == "__main__":
    main()

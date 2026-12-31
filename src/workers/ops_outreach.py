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

process_followups() (Omkar 2026-12-29): every initial ops email is
due one follow-up 1 hour after sent_at (follow_up_due_at, set at
send time; migration 017 backfills rows sent before this landed).
Inside 08:00-20:00 ET, due rows are reply-checked on the Gmail
thread first -- a reply cancels the follow-up -- else one short
follow-up is sent in the same thread, follow_up_count increments
and the due time clears (one follow-up per initial email, same as
the Ganesh DAG). Claim-first like the sender: the due row is
atomically claimed (extra.follow_up_state='sending') and the
kind='followup_1' row inserted BEFORE Gmail is touched, so a crash
or a concurrent cron can never double-send; a claim left in
'sending'/'failed' is never auto-retried (owner reviews).

Cron (VM, every 5 min alongside the follow-up DAG; --live runs the
reply watcher AND the follow-up sender):
  */5 * * * * cd /opt/projects/de-job-intelligence && docker compose exec -T mcp-server python -m src.workers.ops_outreach --live >> logs/ops_outreach.log 2>&1
"""
import argparse
import base64
import json
import logging
from contextlib import contextmanager
from datetime import datetime, timezone
from email.message import EmailMessage

from psycopg.rows import dict_row

from src.core.config import settings
from src.core.database import get_ops_pool
from src.core.ops_artifacts import load_verified_artifact
from src.workers.followup_dag import (
    gmail_service,
    in_send_window,
    send_followup,
    set_rich_content,
    thread_has_reply,
)

logger = logging.getLogger("de-job-intelligence.ops_outreach")

MAX_BODY = 60_000
FOLLOWUP_AFTER = "1 hour"  # Omkar 2026-12-29: follow up 1h after send
MAX_FOLLOWUPS = 1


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
        # Gemini-format **headings** must bold: plain+HTML alternative,
        # never literal ** (Omkar 2026-12-31).
        set_rich_content(em, body)
        if attachment:
            em.add_attachment(attachment[1], maintype="application",
                              subtype="pdf", filename=attachment[0])
        raw = base64.urlsafe_b64encode(em.as_bytes()).decode()
        sent = svc.users().messages().send(
            userId="me", body={"raw": raw}).execute()

        with db.cursor() as cur:
            # Initial emails arm the 1-hour follow-up at send time;
            # other kinds (followup_1 is worker-inserted, never sent
            # through here) must not re-arm it.
            cur.execute(
                "UPDATE ops.outreach_messages SET gmail_message_id = %s, "
                "gmail_thread_id = %s, sent_at = now(), "
                "follow_up_due_at = CASE WHEN %s = 'initial' "
                f"THEN now() + interval '{FOLLOWUP_AFTER}' END, "
                "extra = extra || '{\"state\": \"sent\"}'::jsonb WHERE id = %s",
                (sent["id"], sent["threadId"], kind, outreach_id),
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
                    "UPDATE ops.outreach_messages SET reply_received_at = %s, "
                    "follow_up_due_at = NULL "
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


def followup_body(title, company):
    """Short deterministic follow-up (zero token burn, no question
    lists -- Omkar's Dec 21 recruiter-email rule)."""
    role = f"the {title} role" if title else "the Data Engineer role"
    where = f" at {company}" if company else ""
    return (
        "Hi,\n\n"
        f"Just following up on my email from earlier about {role}{where} "
        "-- I'm very interested in this opportunity and my resume is "
        "attached in the thread above. With over 7+ years of experience "
        "building data pipelines across AWS, Azure and Databricks, I'm "
        "confident I'd be a strong fit, and I'm available to connect "
        "whenever works for you.\n\n"
        "Portfolio: sriomkar.com\n"
        "LinkedIn: linkedin.com/in/sri-omkar-58r4r4r8\n\n"
        "Thanks for your time!\n"
        "Sri Omkar"
    )


def _backfill_due(cur):
    """Arm follow_up_due_at on initial rows sent before the send-time
    stamp existed (migration 017 does the same one-shot; this keeps
    the worker correct even if the migration lags the deploy).
    14-day bound, matching the reply watcher: older sends are never
    chased late."""
    cur.execute(
        "UPDATE ops.outreach_messages "
        f"SET follow_up_due_at = sent_at + interval '{FOLLOWUP_AFTER}' "
        "WHERE direction = 'outbound' AND channel = 'gmail' "
        "AND sent_at IS NOT NULL AND follow_up_due_at IS NULL "
        "AND reply_received_at IS NULL AND follow_up_count = 0 "
        "AND COALESCE(extra ->> 'kind', 'initial') = 'initial' "
        "AND sent_at > now() - interval '14 days'"
    )
    return cur.rowcount


def process_followups(svc=None, live=False, conn=None, now=None, limit=25):
    """Send due 1-hour follow-ups. Returns count sent (dry-run: due)."""
    now = now or datetime.now(timezone.utc)
    if not in_send_window(now):
        logger.info("outside 08-20 ET window; skipping follow-ups")
        return 0
    with _ops_conn(conn) as db:
        if live:
            with db.cursor() as cur:
                armed = _backfill_due(cur)
            db.commit()
            if armed:
                logger.info("backfilled follow_up_due_at on %d rows", armed)
        with db.cursor() as cur:
            cur.execute(
                "SELECT o.id, o.application_id, o.to_address, o.cc_address, "
                "o.subject, o.gmail_message_id, o.gmail_thread_id, "
                "a.title_snapshot, a.company_normalized "
                "FROM ops.outreach_messages o "
                "JOIN ops.applications a ON a.id = o.application_id "
                "WHERE o.direction = 'outbound' AND o.channel = 'gmail' "
                "AND o.gmail_thread_id IS NOT NULL "
                "AND o.reply_received_at IS NULL "
                "AND o.follow_up_due_at IS NOT NULL "
                "AND o.follow_up_due_at <= %s "
                "AND o.follow_up_count < %s "
                "AND COALESCE(o.extra ->> 'kind', 'initial') = 'initial' "
                "AND o.extra ->> 'follow_up_state' IS NULL "
                "ORDER BY o.follow_up_due_at LIMIT %s",
                (now, MAX_FOLLOWUPS, limit),
            )
            due = cur.fetchall()
        if not live:
            for row in due:
                logger.info("dry-run: follow-up due for %s (%s)",
                            row["to_address"], row["application_id"])
            return len(due)
        svc = svc or gmail_service()
        my_email = svc.users().getProfile(
            userId="me").execute()["emailAddress"]
        sent = 0
        for row in due:
            try:
                replied, replied_at = thread_has_reply(
                    svc, row["gmail_thread_id"], my_email)
            except Exception:  # noqa: BLE001 - never send blind
                logger.exception("reply check failed for outreach %s; "
                                 "follow-up held", row["id"])
                continue
            if replied:
                with db.cursor() as cur:
                    cur.execute(
                        "UPDATE ops.outreach_messages "
                        "SET reply_received_at = %s, follow_up_due_at = NULL "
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
                           "Recruiter reply detected; follow-up cancelled",
                           {"outreach_id": str(row["id"])})
                db.commit()
                logger.info("reply on %s; follow-up cancelled",
                            row["application_id"])
                continue
            body = followup_body(row["title_snapshot"],
                                 row["company_normalized"])
            # Claim-first, one transaction: atomically claim the due
            # row AND insert the followup_1 row (unique index on
            # application+kind). Either losing means another run owns
            # it -- never send twice.
            with db.cursor() as cur:
                cur.execute(
                    "UPDATE ops.outreach_messages SET extra = extra || "
                    "'{\"follow_up_state\": \"sending\"}'::jsonb "
                    "WHERE id = %s AND follow_up_due_at <= %s "
                    "AND reply_received_at IS NULL "
                    "AND extra ->> 'follow_up_state' IS NULL RETURNING id",
                    (row["id"], now),
                )
                if cur.fetchone() is None:
                    db.commit()
                    continue
                cur.execute(
                    "INSERT INTO ops.outreach_messages "
                    "(application_id, direction, channel, to_address, "
                    " cc_address, subject, body_preview, extra) "
                    "VALUES (%s, 'outbound', 'gmail', %s, %s, %s, %s, "
                    " %s::jsonb) ON CONFLICT DO NOTHING RETURNING id",
                    (row["application_id"], row["to_address"],
                     row["cc_address"],
                     f"Re: {row['subject']}" if row["subject"] else "Re: ",
                     body[:500],
                     json.dumps({"kind": "followup_1",
                                 "state": "sending",
                                 "parent_outreach_id": str(row["id"])})),
                )
                claim = cur.fetchone()
            db.commit()  # claim durable BEFORE Gmail: crash != double-send
            if claim is None:
                logger.warning("followup_1 row already exists for %s; "
                               "not sending", row["application_id"])
                continue
            followup_id = claim["id"]
            try:
                result = send_followup(
                    svc,
                    {"gmail_message_id": row["gmail_message_id"],
                     "gmail_thread_id": row["gmail_thread_id"],
                     "recipient_email": row["to_address"],
                     "cc_address": row["cc_address"]},
                    body, my_email)
            except Exception:  # noqa: BLE001 - mark, never auto-retry
                logger.exception("follow-up send failed for %s",
                                 row["application_id"])
                with db.cursor() as cur:
                    cur.execute(
                        "UPDATE ops.outreach_messages SET extra = extra || "
                        "'{\"follow_up_state\": \"failed\"}'::jsonb "
                        "WHERE id = %s", (row["id"],))
                    cur.execute(
                        "UPDATE ops.outreach_messages SET extra = extra || "
                        "'{\"state\": \"failed\"}'::jsonb WHERE id = %s",
                        (followup_id,))
                db.commit()
                continue
            with db.cursor() as cur:
                cur.execute(
                    "UPDATE ops.outreach_messages "
                    "SET gmail_message_id = %s, gmail_thread_id = %s, "
                    "sent_at = now(), "
                    "extra = extra || '{\"state\": \"sent\"}'::jsonb "
                    "WHERE id = %s",
                    (result["id"], result["threadId"], followup_id),
                )
                cur.execute(
                    "UPDATE ops.outreach_messages "
                    "SET follow_up_count = follow_up_count + 1, "
                    "follow_up_due_at = NULL, extra = extra || "
                    "jsonb_build_object('follow_up_state', 'sent', "
                    "'follow_up_sent_at', now()) WHERE id = %s",
                    (row["id"],),
                )
                _event(cur, row["application_id"], "followup_sent",
                       f"1-hour follow-up sent to {row['to_address']}",
                       {"outreach_id": str(followup_id),
                        "parent_outreach_id": str(row["id"]),
                        "gmail_message_id": result["id"]})
            db.commit()
            sent += 1
            logger.info("follow-up sent to %s (%s)",
                        row["to_address"], row["application_id"])
        return sent


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--live", action="store_true",
                    help="write DB + send (default dry-run, matching followup_dag)")
    args = ap.parse_args()
    logging.basicConfig(level=logging.INFO,
                        format="%(asctime)s %(levelname)s %(message)s")
    svc = gmail_service()
    found = watch_replies(svc=svc, live=args.live)
    followups = process_followups(svc=svc, live=args.live)
    logger.info("done: replies=%d followups=%d live=%s",
                found, followups, args.live)


if __name__ == "__main__":
    main()

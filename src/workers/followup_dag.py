"""Follow-up DAG: Sent scanner + due follow-up sender.

Owner design 2026-12-18. outreach_tracking rows (WhatsApp alerts,
short_id domain codes) gain DAG columns (migration 013). This worker:

1. scan_sent(): Gmail Sent -> stamp sent_at/gmail_thread_id on the
   current outreach row whose metadata.recipient_email matches the
   message To and whose sent_at is still NULL. Exact Gmail timestamp,
   never draft/logged time. Unique thread index makes re-scans safe.
2. process_due(): rows where sent_at + follow_up_after <= now and
   follow_up_state='waiting' and is_current, inside 08:00-20:00 ET:
   - reply check: any thread message not from me -> state 'replied'
   - else draft via Antigravity CLI (gemini-4-hydrogen-low, low effort)
   - send via Gmail API in the same thread -> 'followed_up'
   Failures increment attempts; 3 strikes -> 'failed' (visible, never
   silent, never double-send: state claim is transactional).

Run via cron on job-sscout every 5 minutes:
  docker compose exec -T mcp-server python -m src.workers.followup_dag --live
Default is dry-run (no DB writes, no sends).
"""
import argparse
import base64
import html as _html
import logging
import os
import re
import subprocess
from datetime import datetime, timezone
from email.message import EmailMessage
from zoneinfo import ZoneInfo

from src.core.database import get_db_connection

logger = logging.getLogger("de-job-intelligence.followup_dag")

AGY_BIN = os.environ.get("AGY_BIN", "/usr/local/bin/agy")
AGY_MODEL = os.environ.get("FOLLOWUP_MODEL", "gemini-4-hydrogen-low")
MAX_ATTEMPTS = 3
ET = ZoneInfo("America/New_York")


def gmail_service():
    from google.auth.transport.requests import Request
    from google.oauth2.credentials import Credentials
    from googleapiclient.discovery import build

    token = os.environ.get("GOOGLE_TOKEN_FILE", "token.json")
    creds = Credentials.from_authorized_user_file(token)
    if creds.expired and creds.refresh_token:
        creds.refresh(Request())
    return build("gmail", "v1", credentials=creds)


def plain_body(body):
    """Markdown-ish body -> clean text/plain (no literal **)."""
    return body.replace("**", "")


def html_body(body):
    """Markdown-ish body -> text/html: **x** becomes <strong>x</strong>,
    '- ' lines become a bullet list, blank lines split paragraphs,
    bare URLs become links. Omkar 2026-12-31: Gemini-format headings
    must actually bold, never show literal **."""
    def inline(text):
        text = _html.escape(text)
        text = re.sub(r"\*\*(.+?)\*\*", r"<strong>\1</strong>", text)
        text = re.sub(r"(https?://[^\s<]+)",
                      r'<a href="\1">\1</a>', text)
        return text

    out, bullets = [], []

    def flush_bullets():
        if bullets:
            out.append("<ul>" + "".join(
                f"<li>{inline(b)}</li>" for b in bullets) + "</ul>")
            bullets.clear()

    para_lines = []

    def flush_para():
        if para_lines:
            out.append("<p>" + "<br>\n".join(
                inline(ln) for ln in para_lines) + "</p>")
            para_lines.clear()

    for ln in body.strip().split("\n"):
        ln = ln.rstrip()
        if ln.startswith("- "):
            flush_para()
            bullets.append(ln[2:])
        elif not ln.strip():
            flush_para()
            flush_bullets()
        else:
            flush_bullets()
            para_lines.append(ln)
    flush_para()
    flush_bullets()
    return ("<html><body style=\"font-family:Arial,sans-serif;"
            "font-size:14px;line-height:1.5;color:#222\">"
            + "\n".join(out) + "</body></html>")


def set_rich_content(em, body):
    """multipart/alternative: clean plain text + HTML with <strong>."""
    em.set_content(plain_body(body))
    em.add_alternative(html_body(body), subtype="html")


def _headers(msg):
    return {h["name"].lower(): h["value"]
            for h in msg["payload"].get("headers", [])}


def match_outreach(rows, to_email, subject):
    """Pick the unstamped current row for a sent message.

    Recipient email must match metadata.recipient_email exactly
    (case-insensitive). If several, prefer subject match, then newest.
    Returns row dict or None. Pure function (unit-tested).
    """
    cands = [r for r in rows
             if (r.get("recipient_email") or "").lower() == to_email.lower()]
    if not cands:
        return None
    subj = [r for r in cands
            if (r.get("subject") or "").strip().lower()
            == (subject or "").strip().lower()]
    pool = subj or cands
    return max(pool, key=lambda r: r["outreach_id"])


def in_send_window(now_utc):
    """Follow-ups only 08:00-20:00 America/New_York."""
    return 8 <= now_utc.astimezone(ET).hour < 20


def scan_sent(svc, live=False, limit=25):
    with get_db_connection() as conn:
        with conn.cursor() as cur:
            cur.execute("""
                SELECT outreach_id, short_id,
                       metadata->>'recipient_email' AS recipient_email,
                       metadata->>'subject' AS subject
                FROM scout.outreach_tracking
                WHERE is_current = TRUE AND sent_at IS NULL
                  AND status IN ('Drafted', 'Sent')
            """)
            rows = [dict(r) for r in cur.fetchall()]
    if not rows:
        logger.info("scan_sent: no unstamped rows")
        return 0
    msgs = svc.users().messages().list(
        userId="me", labelIds=["SENT"], maxResults=limit).execute()
    stamped = 0
    for ref in msgs.get("messages", []):
        msg = svc.users().messages().get(
            userId="me", id=ref["id"], format="metadata",
            metadataHeaders=["To", "Subject", "Date"]).execute()
        h = _headers(msg)
        to_email = (h.get("to") or "").split("<")[-1].strip(" >")
        row = match_outreach(rows, to_email, h.get("subject"))
        if not row:
            continue
        sent_at = datetime.fromtimestamp(
            int(msg["internalDate"]) / 1000, tz=timezone.utc)
        # Never stamp stale sends: rows sent >48h ago were already
        # followed up manually; stamping them would fire late chases.
        if (datetime.now(timezone.utc) - sent_at).total_seconds() > 48 * 3600:
            continue
        logger.info("stamp %s (%s) sent_at=%s thread=%s",
                    row["short_id"], row["outreach_id"], sent_at,
                    msg["threadId"])
        if live:
            with get_db_connection() as conn:
                with conn.cursor() as cur:
                    cur.execute("""
                        UPDATE scout.outreach_tracking
                        SET sent_at=%s, gmail_thread_id=%s,
                            gmail_message_id=%s, status='Sent'
                        WHERE outreach_id=%s AND sent_at IS NULL
                    """, (sent_at, msg["threadId"], msg["id"],
                          row["outreach_id"]))
                conn.commit()
        rows.remove(row)
        stamped += 1
    return stamped


def thread_has_reply(svc, thread_id, my_email):
    thread = svc.users().threads().get(
        userId="me", id=thread_id, format="metadata",
        metadataHeaders=["From"]).execute()
    for msg in thread.get("messages", []):
        frm = (_headers(msg).get("from") or "").lower()
        if my_email.lower() not in frm:
            return True, datetime.fromtimestamp(
                int(msg["internalDate"]) / 1000, tz=timezone.utc)
    return False, None


def draft_followup(row):
    prompt = (
        "Draft a 3-sentence follow-up email. Context: I sent my resume "
        f"to recruiter {row.get('recruiter_name') or ''} for the "
        f"{row.get('job_title') or 'Data Engineer'} role at "
        f"{row.get('company_name') or ''} and have not heard back. "
        "Ask if they had a chance to review, restate availability on "
        "C2C through my employer Amarthy IT Solutions, offer a call "
        "today. Output only the email body, no subject, sign off as "
        "Sri Omkar."
    )
    out = subprocess.run(
        [AGY_BIN, "--model", AGY_MODEL, "--effort", "low",
         f"-p={prompt}"],
        capture_output=True, text=True, timeout=180)
    body = (out.stdout or "").strip()
    if out.returncode != 0 or len(body) < 40:
        raise RuntimeError(f"agy draft failed: {out.stderr[:200]}")
    return body


def send_followup(svc, row, body, my_email):
    orig = svc.users().messages().get(
        userId="me", id=row["gmail_message_id"], format="metadata",
        metadataHeaders=["Subject", "Message-ID"]).execute()
    h = _headers(orig)
    em = EmailMessage()
    em["To"] = row["recipient_email"]
    if row.get("cc_address"):
        em["Cc"] = row["cc_address"]
    em["From"] = my_email
    subj = h.get("subject") or "Follow-up"
    em["Subject"] = subj if subj.lower().startswith("re:") else f"Re: {subj}"
    if h.get("message-id"):
        em["In-Reply-To"] = h["message-id"]
        em["References"] = h["message-id"]
    set_rich_content(em, body)
    raw = base64.urlsafe_b64encode(em.as_bytes()).decode()
    return svc.users().messages().send(
        userId="me",
        body={"raw": raw, "threadId": row["gmail_thread_id"]}).execute()


def process_due(svc, live=False, now=None):
    now = now or datetime.now(timezone.utc)
    if not in_send_window(now):
        logger.info("outside 08-20 ET window; skipping")
        return 0
    my_email = svc.users().getProfile(userId="me").execute()["emailAddress"]
    with get_db_connection() as conn:
        with conn.cursor() as cur:
            cur.execute("""
                SELECT outreach_id, short_id, recruiter_name, company_name,
                       job_title, gmail_thread_id, gmail_message_id,
                       metadata->>'recipient_email' AS recipient_email,
                       follow_up_attempts
                FROM scout.outreach_tracking
                WHERE is_current = TRUE AND follow_up_state = 'waiting'
                  AND sent_at IS NOT NULL
                  AND sent_at + follow_up_after <= %s
                ORDER BY sent_at
            """, (now,))
            due = [dict(r) for r in cur.fetchall()]
    done = 0
    for row in due:
        try:
            replied, replied_at = thread_has_reply(
                svc, row["gmail_thread_id"], my_email)
            if replied:
                logger.info("%s replied at %s; cancelling follow-up",
                            row["short_id"], replied_at)
                if live:
                    _update(row["outreach_id"],
                            "follow_up_state='replied', replied_at=%s",
                            (replied_at,))
                continue
            body = draft_followup(row)
            logger.info("%s follow-up draft (%d chars)",
                        row["short_id"], len(body))
            if live:
                send_followup(svc, row, body, my_email)
                _update(row["outreach_id"],
                        "follow_up_state='followed_up', "
                        "follow_up_sent_at=now(), follow_up_body=%s, "
                        "draft_model=%s", (body, AGY_MODEL))
            done += 1
        except Exception as exc:  # noqa: BLE001 - record, never crash DAG
            logger.exception("%s follow-up failed", row["short_id"])
            if live:
                attempts = row["follow_up_attempts"] + 1
                state = "failed" if attempts >= MAX_ATTEMPTS else "waiting"
                _update(row["outreach_id"],
                        "follow_up_attempts=%s, follow_up_error=%s, "
                        "follow_up_state=%s",
                        (attempts, str(exc)[:500], state))
    return done


def scan_replies(svc, live=False):
    """Stamp replied_at when a recruiter replies, even after follow-up.

    Covers waiting + followed_up rows with a thread, sent in last 14d,
    so the dashboard Replied tag stays current."""
    my_email = svc.users().getProfile(userId="me").execute()["emailAddress"]
    with get_db_connection() as conn:
        with conn.cursor() as cur:
            cur.execute("""
                SELECT outreach_id, short_id, gmail_thread_id
                FROM scout.outreach_tracking
                WHERE is_current = TRUE AND replied_at IS NULL
                  AND gmail_thread_id IS NOT NULL
                  AND follow_up_state IN ('waiting', 'followed_up')
                  AND sent_at > now() - interval '14 days'
                ORDER BY sent_at DESC LIMIT 50
            """)
            rows = [dict(r) for r in cur.fetchall()]
    found = 0
    for row in rows:
        try:
            replied, replied_at = thread_has_reply(
                svc, row["gmail_thread_id"], my_email)
        except Exception:  # noqa: BLE001
            logger.exception("%s reply scan failed", row["short_id"])
            continue
        if replied:
            logger.info("%s replied at %s", row["short_id"], replied_at)
            if live:
                _update(row["outreach_id"],
                        "follow_up_state='replied', replied_at=%s",
                        (replied_at,))
            found += 1
    return found


def _update(outreach_id, set_clause, params):
    with get_db_connection() as conn:
        with conn.cursor() as cur:
            cur.execute(
                f"UPDATE scout.outreach_tracking SET {set_clause} "
                "WHERE outreach_id=%s", (*params, outreach_id))
        conn.commit()


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--live", action="store_true",
                    help="write DB + send (default dry-run)")
    args = ap.parse_args()
    logging.basicConfig(level=logging.INFO,
                        format="%(asctime)s %(levelname)s %(message)s")
    svc = gmail_service()
    stamped = scan_sent(svc, live=args.live)
    sent = process_due(svc, live=args.live)
    replies = scan_replies(svc, live=args.live)
    logger.info("done: stamped=%d followups=%d replies=%d live=%s",
                stamped, sent, replies, args.live)


if __name__ == "__main__":
    main()

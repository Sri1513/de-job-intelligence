# tests/test_ops_followup.py
"""1-hour ops follow-up (Omkar 2026-12-29): send-time due stamp,
migration 017 backfill, claim-first worker with reply check, window
gate, dashboard Actions badge. DB and Gmail mocked -- no live sends.
"""
import uuid
from datetime import datetime, timezone
from pathlib import Path

from src.workers import ops_outreach

APP_ID = uuid.uuid4()
OUT_ID = uuid.uuid4()
# 2026-12-29 17:00 UTC = 12:00 EST, inside the 08-20 ET window.
NOW = datetime(2026, 12, 29, 17, 0, tzinfo=timezone.utc)
NIGHT = datetime(2026, 12, 30, 3, 0, tzinfo=timezone.utc)  # 22:00 EST


class FakeCursor:
    def __init__(self, db):
        self.db, self._rows, self.rowcount = db, [], 1

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False

    def execute(self, sql, params=()):
        self.db.sql.append((sql, params))
        self._rows = self.db.respond(sql, params)
        self.rowcount = len(self._rows)

    def fetchone(self):
        return self._rows[0] if self._rows else None

    def fetchall(self):
        return self._rows


class FakeDB:
    def __init__(self, responder):
        self.sql, self.respond, self.commits = [], responder, 0

    def cursor(self):
        return FakeCursor(self)

    def commit(self):
        self.commits += 1


class _Exec:
    def __init__(self, value):
        self.value = value

    def execute(self):
        return self.value


class FakeGmail:
    """Thread with only my message (no reply) unless replied=True."""

    def __init__(self, replied=False):
        self.sent, self.replied = [], replied

    def users(self):
        return self

    def messages(self):
        return self

    def send(self, userId, body):
        self.sent.append(body)
        return _Exec({"id": "fu-msg-1", "threadId": "thr-1"})

    def get(self, userId, id, format, metadataHeaders):
        return _Exec({"payload": {"headers": [
            {"name": "Subject", "value": "Data Engineer application"},
            {"name": "Message-ID", "value": "<orig@example.com>"}]}})

    def getProfile(self, userId):
        return _Exec({"emailAddress": "me@example.com"})

    def threads(self):
        return self

    def _thread(self):
        msgs = [{"internalDate": "1767000000000", "payload": {"headers": [
            {"name": "From", "value": "me@example.com"}]}}]
        if self.replied:
            msgs.append({"internalDate": "1767003600000",
                         "payload": {"headers": [
                             {"name": "From",
                              "value": "recruiter@example.com"}]}})
        return {"messages": msgs}

    # threads().get and messages().get share this fake; dispatch on id
    def get_thread(self, userId, id, format, metadataHeaders):
        return _Exec(self._thread())


def _gmail(replied=False):
    gmail = FakeGmail(replied=replied)
    gmail.threads = lambda: _Threads(gmail)
    return gmail


class _Threads:
    def __init__(self, gmail):
        self.gmail = gmail

    def get(self, userId, id, format, metadataHeaders):
        return _Exec(self.gmail._thread())


DUE_ROW = {
    "id": OUT_ID, "application_id": APP_ID,
    "to_address": "recruiter@example.com", "cc_address": None,
    "subject": "Data Engineer application",
    "gmail_message_id": "msg-0", "gmail_thread_id": "thr-1",
    "title_snapshot": "Data Engineer", "company_normalized": "example",
}


def _due_responder(claim=True, followup_row=True):
    def respond(sql, params):
        if "follow_up_due_at <= %s" in sql and "SELECT" in sql:
            return [DUE_ROW]
        if "follow_up_state\": \"sending\"" in sql:
            return [{"id": OUT_ID}] if claim else []
        if "INSERT INTO ops.outreach_messages" in sql:
            return [{"id": uuid.uuid4()}] if followup_row else []
        return []
    return respond


def test_send_stamps_follow_up_due_one_hour():
    def respond(sql, params):
        if "extra ->> 'kind'" in sql:
            return []
        if "INSERT INTO ops.outreach_messages" in sql:
            return [{"id": OUT_ID}]
        return []

    db, gmail = FakeDB(respond), _gmail()
    result = ops_outreach.send_ops_outreach(
        APP_ID, to="recruiter@example.com", subject="Application",
        body="Hello", svc=gmail, conn=db)
    assert result["status"] == "sent"
    joined = " ".join(s for s, _ in db.sql)
    assert "follow_up_due_at = CASE WHEN %s = 'initial'" in joined
    assert "now() + interval '1 hour'" in joined


def test_process_followups_sends_same_thread_and_clears_due():
    db, gmail = FakeDB(_due_responder()), _gmail()
    sent = ops_outreach.process_followups(
        svc=gmail, live=True, conn=db, now=NOW)
    assert sent == 1
    assert len(gmail.sent) == 1
    assert gmail.sent[0]["threadId"] == "thr-1"
    joined = " ".join(s for s, _ in db.sql)
    assert "follow_up_count = follow_up_count + 1" in joined
    assert "follow_up_due_at = NULL" in joined
    assert "followup_sent" in str(db.sql)
    # Backfill self-heal ran before the due scan.
    assert "sent_at + interval '1 hour'" in joined


def test_process_followups_reply_cancels_never_sends():
    db, gmail = FakeDB(_due_responder()), _gmail(replied=True)
    sent = ops_outreach.process_followups(
        svc=gmail, live=True, conn=db, now=NOW)
    assert sent == 0
    assert gmail.sent == []
    joined = " ".join(s for s, _ in db.sql)
    assert "reply_received_at = %s, follow_up_due_at = NULL" in joined
    assert "reply_needs_review" in joined


def test_process_followups_claim_lost_never_sends():
    db, gmail = FakeDB(_due_responder(claim=False)), _gmail()
    sent = ops_outreach.process_followups(
        svc=gmail, live=True, conn=db, now=NOW)
    assert sent == 0
    assert gmail.sent == []


def test_process_followups_existing_followup_row_never_sends():
    db, gmail = FakeDB(_due_responder(followup_row=False)), _gmail()
    sent = ops_outreach.process_followups(
        svc=gmail, live=True, conn=db, now=NOW)
    assert sent == 0
    assert gmail.sent == []


def test_process_followups_dry_run_writes_nothing():
    db = FakeDB(_due_responder())
    due = ops_outreach.process_followups(live=False, conn=db, now=NOW)
    assert due == 1
    assert all("UPDATE" not in s and "INSERT" not in s for s, _ in db.sql)


def test_process_followups_outside_window_skips():
    db = FakeDB(_due_responder())
    assert ops_outreach.process_followups(
        svc=_gmail(), live=True, conn=db, now=NIGHT) == 0
    assert db.sql == []


def test_migration_017_backfills_due():
    sql = Path("migrations/017_ops_followup_1h.sql").read_text()
    assert "follow_up_due_at = sent_at + interval '1 hour'" in sql
    assert "reply_received_at IS NULL" in sql
    assert "'017'" in sql


def test_dashboard_shows_follow_up_state():
    app = Path("src/ops_dashboard/app.py").read_text()
    assert app.count("om.follow_up_due_at") == 2  # jobs + feed queues
    assert "COALESCE(o.extra->>'kind', 'initial') = 'initial'" in app
    template = Path(
        "src/ops_dashboard/templates/_jobs_table.html").read_text()
    assert "Follow-up due" in template
    assert "Follow-up sent" in template

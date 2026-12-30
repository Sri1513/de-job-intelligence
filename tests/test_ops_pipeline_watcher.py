# tests/test_ops_pipeline_watcher.py
"""Pipeline handoff watcher (Omkar 2026-12-29): Antigravity batch
done -> deduped notification -> Friday gates/tailors -> resume_ready
ping. DB mocked; migration 018 + report_run hook pinned by source.
"""
import uuid
from pathlib import Path

from src.workers import ops_pipeline_watcher as watcher

APP1, APP2, RUN = uuid.uuid4(), uuid.uuid4(), uuid.uuid4()


class FakeCursor:
    def __init__(self, db):
        self.db, self._rows = db, []

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False

    def execute(self, sql, params=()):
        self.db.sql.append((sql, params))
        self._rows = self.db.respond(sql, params)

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


def _live_responder(sql, params):
    if "'needs_gate'" in sql and "INSERT" in sql:
        return [{"application_id": APP1}, {"application_id": APP2}]
    if "'batch_done'" in sql and "INSERT" in sql:
        return [{"agent_run_id": RUN}]
    if "'resume_ready'" in sql and "INSERT" in sql:
        return [{"application_id": APP1}]
    if "UPDATE ops.pipeline_notifications" in sql:
        return [{"id": uuid.uuid4()}]
    if "GROUP BY kind" in sql:
        return [{"kind": "needs_gate", "n": 2},
                {"kind": "batch_done", "n": 1},
                {"kind": "resume_ready", "n": 1}]
    return []


def test_scan_live_creates_deduped_notifications_and_events():
    db = FakeDB(_live_responder)
    result = watcher.scan(conn=db, live=True)
    assert result["new_needs_gate"] == 2
    assert result["new_batch_done"] == 1
    assert result["new_resume_ready"] == 1
    assert result["auto_acked"] == 1
    assert result["pending"] == {"needs_gate": 2, "batch_done": 1,
                                  "resume_ready": 1}
    assert db.commits == 1
    sql = "\n".join(s for s, _ in db.sql)
    # Dedupe is structural, not best-effort.
    assert sql.count("ON CONFLICT (dedupe_key) DO NOTHING") == 3
    assert "status = 'scraped' AND a.gate_decision IS NULL" in sql
    params = [p for _, ps in db.sql for p in ps]
    assert "pipeline_needs_gate" in params
    assert "pipeline_batch_done" in params


def test_scan_dry_run_writes_nothing():
    def responder(sql, params):
        if "count(*) AS n FROM ops.applications" in sql:
            return [{"n": 31}]
        if "GROUP BY kind" in sql:
            return [{"kind": "needs_gate", "n": 5}]
        return []

    db = FakeDB(responder)
    result = watcher.scan(conn=db, live=False)
    assert result == {"live": False, "would_create_needs_gate": 31,
                      "pending": {"needs_gate": 5}}
    assert db.commits == 0
    assert not any("INSERT" in s or "UPDATE" in s for s, _ in db.sql)


def test_ack_marks_kind_acked():
    db = FakeDB(lambda sql, params: [{"id": uuid.uuid4()}] * 3)
    assert watcher.ack("batch_done", conn=db) == 3
    sql, params = db.sql[0]
    assert "status = 'pending'" in sql
    assert params == ("friday", "batch_done")


def test_migration_018_shape():
    sql = Path("migrations/018_ops_pipeline_notifications.sql").read_text()
    assert "CREATE TABLE IF NOT EXISTS ops.pipeline_notifications" in sql
    assert "dedupe_key      TEXT NOT NULL UNIQUE" in sql
    for kind in ("needs_gate", "batch_done", "resume_ready"):
        assert kind in sql
    assert "GRANT SELECT ON ops.pipeline_notifications " \
           "TO ops_dashboard_user" in sql
    assert "VALUES ('018')" in sql


def test_report_run_scrape_finish_notifies_friday():
    source = Path("src/protocols/ops_mcp.py").read_text()
    assert 'run_type == "scrape"' in source
    assert "INSERT INTO ops.pipeline_notifications" in source
    assert "'batch_done:' || %s::text" in source
    assert "pipeline_batch_done" in source

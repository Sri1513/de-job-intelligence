# tests/test_ops_day4.py
"""Day 4 ops glue: artifact serving/register, Gmail sender, reply watcher.

Boundary coverage: ops token can GET an artifact but cannot register
or send; hash mismatch refuses (409); traversal uris never resolve;
sender is claim-first idempotent (second call never touches Gmail);
watcher flags reply_needs_review and creates no interview row.
DB and Gmail are mocked throughout -- no live sends.
"""
import hashlib
import uuid

import pytest
from starlette.testclient import TestClient

from src.core import ops_artifacts
from src.protocols import ops_http
from src.protocols.app import app
from src.workers import ops_outreach

OPS_TOKEN = "test-ops-token-day4"
OWNER = {"Authorization": "Bearer test-token"}
OPS = {"Authorization": f"Bearer {OPS_TOKEN}"}
PDF = b"%PDF-1.4 fake resume bytes"
APP_ID = uuid.uuid4()
ART_ID = uuid.uuid4()


@pytest.fixture()
def client(monkeypatch, tmp_path):
    monkeypatch.setattr(ops_http.settings, "OPS_MCP_TOKEN", OPS_TOKEN)
    monkeypatch.setattr(ops_http.settings, "OPS_APP_PASSWORD", "test-password")
    monkeypatch.setattr(ops_artifacts.settings, "OPS_ARTIFACT_DIR", str(tmp_path))
    return TestClient(app, raise_server_exceptions=False)


def _row(data=PDF, uri=None):
    return {"id": ART_ID, "application_id": APP_ID, "file_name": "Resume.pdf",
            "storage_uri": uri or f"{ART_ID}.pdf",
            "sha256": hashlib.sha256(data).hexdigest()}


# ------------------------------------------------------------ artifacts

def test_get_artifact_ops_token_serves_verified_pdf(client, monkeypatch, tmp_path):
    (tmp_path / f"{ART_ID}.pdf").write_bytes(PDF)
    monkeypatch.setattr(ops_http, "_fetch_artifact", lambda _id: _row())
    resp = client.get(f"/ops/artifacts/{ART_ID}", headers=OPS)
    assert resp.status_code == 200
    assert resp.content == PDF
    assert resp.headers["x-artifact-sha256"] == _row()["sha256"]


def test_get_artifact_hash_mismatch_409(client, monkeypatch, tmp_path):
    (tmp_path / f"{ART_ID}.pdf").write_bytes(b"%PDF tampered")
    monkeypatch.setattr(ops_http, "_fetch_artifact", lambda _id: _row())
    assert client.get(f"/ops/artifacts/{ART_ID}", headers=OPS).status_code == 409


def test_get_artifact_missing_row_and_file_404(client, monkeypatch):
    monkeypatch.setattr(ops_http, "_fetch_artifact", lambda _id: None)
    assert client.get(f"/ops/artifacts/{ART_ID}", headers=OPS).status_code == 404
    monkeypatch.setattr(ops_http, "_fetch_artifact", lambda _id: _row())
    assert client.get(f"/ops/artifacts/{ART_ID}", headers=OPS).status_code == 404
    assert client.get("/ops/artifacts/not-a-uuid", headers=OPS).status_code == 404


def test_get_artifact_unauthenticated_401(client):
    assert client.get(f"/ops/artifacts/{ART_ID}").status_code == 401


def test_traversal_uri_never_resolves(client, monkeypatch):
    monkeypatch.setattr(ops_http, "_fetch_artifact",
                        lambda _id: _row(uri="../profile_brief.md"))
    assert client.get(f"/ops/artifacts/{ART_ID}", headers=OPS).status_code == 404
    with pytest.raises(ops_artifacts.ArtifactMissing):
        ops_artifacts.resolve_storage_path("../../etc/passwd.pdf")


def test_register_owner_only_and_ops_token_rejected(client, monkeypatch):
    monkeypatch.setattr(ops_http, "_register",
                        lambda *a: {"artifact_id": str(ART_ID), "sha256": "x",
                                    "file_size_bytes": len(PDF),
                                    "status_flipped": True})
    files = {"file": ("Resume.pdf", PDF, "application/pdf")}
    data = {"application_id": str(APP_ID), "page_count": "4",
            "template_version": "v1", "profile_brief_version": "1"}
    assert client.post("/ops/artifacts", headers=OPS,
                       files=files, data=data).status_code == 401  # ops token unknown here
    resp = client.post("/ops/artifacts", headers=OWNER, files=files, data=data)
    assert resp.status_code == 201
    assert resp.json()["artifact_id"] == str(ART_ID)


def test_register_rejects_non_pdf(client):
    files = {"file": ("x.pdf", b"not a pdf", "application/pdf")}
    data = {"application_id": str(APP_ID), "page_count": "4"}
    assert client.post("/ops/artifacts", headers=OWNER,
                       files=files, data=data).status_code == 400


def test_send_endpoint_owner_only(client):
    payload = {"application_id": str(APP_ID), "to": "r@example.com",
               "subject": "Hi", "body": "Hello"}
    assert client.post("/ops/outreach/send", headers=OPS,
                       json=payload).status_code == 401  # ops token unknown here


# ------------------------------------------------------------ fake DB/Gmail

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


class FakeGmail:
    def __init__(self):
        self.sent = []

    def users(self):
        return self

    def messages(self):
        return self

    def send(self, userId, body):
        self.sent.append(body)
        return _Exec({"id": "msg-1", "threadId": "thr-1"})

    def getProfile(self, userId):
        return _Exec({"emailAddress": "me@example.com"})

    def threads(self):
        return self

    def get(self, userId, id, format, metadataHeaders):
        return _Exec({"messages": [
            {"internalDate": "1767000000000",
             "payload": {"headers": [{"name": "From", "value": "me@example.com"}]}},
            {"internalDate": "1767003600000",
             "payload": {"headers": [{"name": "From",
                                      "value": "recruiter@example.com"}]}},
        ]})


class _Exec:
    def __init__(self, value):
        self.value = value

    def execute(self):
        return self.value


def test_sender_claims_sends_and_records():
    def respond(sql, params):
        if "extra ->> 'kind'" in sql:
            return []
        if "INSERT INTO ops.outreach_messages" in sql:
            return [{"id": uuid.uuid4()}]
        return []

    db, gmail = FakeDB(respond), FakeGmail()
    result = ops_outreach.send_ops_outreach(
        APP_ID, to="recruiter@example.com", subject="Application",
        body="Hello", svc=gmail, conn=db)
    assert result["status"] == "sent"
    assert result["gmail_message_id"] == "msg-1"
    assert len(gmail.sent) == 1
    joined = " ".join(s for s, _ in db.sql)
    assert "status = 'submitted'" in joined
    assert "outreach_sent" in str(db.sql)


def test_sender_idempotent_never_double_sends():
    existing = {"id": uuid.uuid4(), "gmail_message_id": "msg-0",
                "gmail_thread_id": "thr-0"}
    db, gmail = FakeDB(lambda sql, p: [existing]), FakeGmail()
    result = ops_outreach.send_ops_outreach(
        APP_ID, to="recruiter@example.com", subject="Application",
        body="Hello", svc=gmail, conn=db)
    assert result["status"] == "already_sent"
    assert gmail.sent == []


def test_sender_claimed_unverified_never_resends():
    existing = {"id": uuid.uuid4(), "gmail_message_id": None,
                "gmail_thread_id": None}
    db, gmail = FakeDB(lambda sql, p: [existing]), FakeGmail()
    result = ops_outreach.send_ops_outreach(
        APP_ID, to="recruiter@example.com", subject="Application",
        body="Hello", svc=gmail, conn=db)
    assert result["status"] == "claimed_unverified"
    assert gmail.sent == []


def test_watcher_flags_reply_for_review_no_interview():
    row = {"id": uuid.uuid4(), "application_id": APP_ID,
           "gmail_thread_id": "thr-1"}
    db = FakeDB(lambda sql, p: [row] if "reply_received_at IS NULL" in sql
                and "SELECT" in sql else [])
    found = ops_outreach.watch_replies(svc=FakeGmail(), live=True, conn=db)
    assert found == 1
    joined = " ".join(s for s, _ in db.sql)
    assert "reply_needs_review" in joined
    assert "status = 'replied'" in joined
    assert "INSERT INTO ops.interviews" not in joined


def test_watcher_dry_run_writes_nothing():
    row = {"id": uuid.uuid4(), "application_id": APP_ID,
           "gmail_thread_id": "thr-1"}
    db = FakeDB(lambda sql, p: [row])
    assert ops_outreach.watch_replies(svc=FakeGmail(), live=False, conn=db) == 1
    assert all("UPDATE" not in s for s, _ in db.sql)

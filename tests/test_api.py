import pytest
from fastapi.testclient import TestClient

from mailmind.api.app import create_app

from .helpers import ACTION_EMAIL, UNSURE_EMAIL, make_service


@pytest.fixture
def client(tmp_path):
    svc = make_service(tmp_path)
    return TestClient(create_app(svc, svc.settings))


def test_health_needs_no_token_and_reports_demo(tmp_path):
    svc = make_service(tmp_path, api_token="s3cret")
    c = TestClient(create_app(svc, svc.settings))
    assert c.get("/health").json() == {"status": "ok", "version": "0.6.0", "demo": True, "paused": False}


def test_token_guard(tmp_path):
    svc = make_service(tmp_path, api_token="s3cret")
    c = TestClient(create_app(svc, svc.settings))
    assert c.get("/reviews").status_code == 401
    assert c.get("/reviews", headers={"X-API-Token": "wrong"}).status_code == 401
    assert c.get("/reviews", headers={"X-API-Token": "s3cret"}).status_code == 200
    assert c.post("/control/pause").status_code == 401  # state-changing routes are guarded too


def test_full_review_cycle_over_http(client):
    r = client.post("/emails/process", json={"email": ACTION_EMAIL})
    assert r.status_code == 200 and r.json()["status"] == "awaiting_human" and r.json()["duplicate"] is False
    revs = client.get("/reviews").json()
    assert len(revs) == 1 and revs[0]["payload"]["draft"]["version"] == 1
    rid = revs[0]["id"]
    assert client.get(f"/reviews/{rid}").json()["status"] == "pending"
    ok = client.post(f"/reviews/{rid}/resume", json={"action": "approve", "draft_version": 1})
    assert ok.status_code == 200 and ok.json()["run"]["status"] == "done"
    assert client.get("/reviews").json() == []
    assert len(client.get("/drafts").json()) == 1 and client.get("/decisions").json()[0]["action"] == "approve"
    assert client.get("/analytics").json()["decisions_total"] == 1


def test_error_mapping(client):
    rid = client.post("/emails/process", json={"email": ACTION_EMAIL}).json()["open_review_id"]
    assert client.get("/reviews/999").status_code == 404
    assert client.post("/reviews/999/resume", json={"action": "dismiss"}).status_code == 404
    assert client.post(f"/reviews/{rid}/resume", json={"action": "approve", "draft_version": 7}).status_code == 409  # stale
    assert client.post(f"/reviews/{rid}/resume", json={"action": "approve"}).status_code == 422  # version required
    assert client.post(f"/reviews/{rid}/resume", json={"action": "reject"}).status_code == 422  # feedback required (pydantic)
    assert client.post(f"/reviews/{rid}/resume", json={"action": "explode"}).status_code == 422
    client.post(f"/reviews/{rid}/resume", json={"action": "dismiss"})
    assert client.post(f"/reviews/{rid}/resume", json={"action": "dismiss"}).status_code == 409  # already resolved
    assert client.post("/emails/process", json={"email": ACTION_EMAIL, "trigger_type": "bogus"}).status_code == 422


def test_pause_blocks_processing_with_423(client):
    assert client.post("/control/pause").json() == {"paused": True}
    assert client.post("/emails/process", json={"email": ACTION_EMAIL}).status_code == 423
    assert client.get("/health").json()["paused"] is True
    assert client.post("/control/resume").json() == {"paused": False}
    assert client.post("/emails/process", json={"email": ACTION_EMAIL}).status_code == 200


def test_threads_runs_reprocess_and_samples(client):
    run = client.post("/emails/process", json={"email": UNSURE_EMAIL}).json()
    tv = client.get(f"/threads/{run['thread_id']}").json()
    assert tv["run"]["thread_id"] == run["thread_id"] and tv["state"]["classification"]["needs_human"] is True
    assert [t["tool"] for t in tv["state"]["trace"]][:2] == ["classify_email", "summarize_email"]
    assert "messages" not in tv["state"]  # planner scratchpad is not exposed
    assert client.get("/threads/nope:1").status_code == 404
    assert client.get("/runs", params={"status": "awaiting_human"}).json()[0]["thread_id"] == run["thread_id"]
    again = client.post(f"/emails/{UNSURE_EMAIL['email_id']}/reprocess", json={"trigger_type": "manual_draft"})
    assert again.status_code == 200 and again.json()["thread_id"].endswith(":2")
    assert client.post("/emails/ghost/reprocess").status_code == 404
    s = client.get("/samples").json()
    assert len(s) == 48 and s[0]["flags"] is not None


def test_idempotent_duplicate_over_http(client):
    a = client.post("/emails/process", json={"email": ACTION_EMAIL}).json()
    b = client.post("/emails/process", json={"email": ACTION_EMAIL}).json()
    assert b["duplicate"] is True and a["thread_id"] == b["thread_id"] and len(client.get("/runs").json()) == 1

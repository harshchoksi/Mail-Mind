import time

import pytest
from fastapi.testclient import TestClient

from mailmind.api.app import create_app

from .helpers import make_runtime, make_service

MAIL = {"sender": "Priya <priya@northwind.io>", "subject": "Need the report", "body": "Can you send the Q3 report by tomorrow? Please confirm."}


@pytest.fixture
def env(tmp_path):
    e = make_runtime(tmp_path, digest_hour=23)
    e.client = TestClient(create_app(e.svc, e.svc.settings, e.rt, e.g))  # no `with`: background threads are NOT started
    return e


def drain(e):
    e.advance(seconds=61)
    e.rt.scheduler.tick()
    for _ in range(4):
        e.rt.worker.run_once()


def test_poller_status_and_poll_now(env):
    c = env.client
    assert c.get("/poller").json()["enabled"] is True
    first = c.post("/poller/poll-now").json()
    assert first["bootstrapped"] is True
    env.g.deliver(MAIL["sender"], MAIL["subject"], MAIL["body"])
    assert c.post("/poller/poll-now").json()["new_events"] == 1
    cur = c.get("/poller").json()["cursor"]
    assert cur["history_id"] == str(env.g.hid) and cur["last_new_events"] == 1 and cur["last_error"] is None


def test_poll_now_reports_gmail_failures_as_502_and_records_them(env):
    from mailmind.gmail.api import GmailTransientError
    env.client.post("/poller/poll-now")
    env.g.fail_next(GmailTransientError("429"))
    r = env.client.post("/poller/poll-now")
    assert r.status_code == 502 and "429" in r.json()["detail"]
    assert "429" in env.client.get("/poller").json()["cursor"]["last_error"]


def test_events_notifications_digests_and_retry(env):
    env.client.post("/poller/poll-now")
    env.g.deliver(MAIL["sender"], MAIL["subject"], MAIL["body"])
    drain(env)
    ev = env.client.get("/events", params={"type": "new_email"}).json()
    assert len(ev) == 1 and ev[0]["status"] == "done" and ev[0]["payload"]["email"]["subject"] == "Need the report"
    assert env.client.get("/events", params={"status": "failed"}).json() == []
    assert [n["kind"] for n in env.client.get("/notifications").json()] == ["review"]
    assert env.client.get("/digests").json() == []
    assert env.client.post(f"/events/{ev[0]['id']}/retry").status_code == 409  # only failed/skipped events can be retried
    env.ob.skip(env.ob.enqueue("x", "new_email", "t", {"email": ev[0]["payload"]["email"]})[0], "own_message")
    skipped = env.client.get("/events", params={"status": "skipped"}).json()[0]
    assert env.client.post(f"/events/{skipped['id']}/retry").json() == {"retried": skipped["id"]}


def test_proactive_endpoints_degrade_cleanly_when_off(tmp_path):
    svc = make_service(tmp_path)
    c = TestClient(create_app(svc, svc.settings))  # no runtime
    assert c.get("/poller").json()["enabled"] is False
    assert c.post("/poller/poll-now").status_code == 503
    assert c.post("/demo/inbox", json=MAIL).status_code == 404
    assert c.get("/events").json() == [] and c.get("/notifications").json() == []


def test_demo_inbox_delivers_into_the_fake_mailbox(env):
    env.client.post("/poller/poll-now")
    assert env.client.post("/demo/inbox", json=MAIL).status_code == 200
    assert env.client.post("/poller/poll-now").json()["new_events"] == 1


def test_background_threads_start_and_stop_with_the_app(tmp_path):
    e = make_runtime(tmp_path, digest_hour=23)
    app = create_app(e.svc, e.svc.settings, e.rt, e.g)
    assert e.rt.worker.running is False
    with TestClient(app) as c:  # entering the context runs the lifespan
        assert e.rt.worker.running is True
        assert c.get("/health").status_code == 200
    time.sleep(0.2)
    assert e.rt.worker.running is False


def test_token_guard_covers_new_endpoints(tmp_path):
    e = make_runtime(tmp_path, api_token="s3cret")
    c = TestClient(create_app(e.svc, e.svc.settings, e.rt, e.g))
    for method, path in (("get", "/poller"), ("post", "/poller/poll-now"), ("get", "/events"), ("post", "/events/1/retry"),
                         ("get", "/notifications"), ("get", "/digests"), ("post", "/demo/inbox")):
        assert getattr(c, method)(path).status_code == 401, path

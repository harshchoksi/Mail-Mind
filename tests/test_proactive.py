"""Worker, ingest policy, scheduler, follow-ups, stale reviews, digest, quiet hours, notifications: end to end on a fake clock."""
import json
import threading
from datetime import datetime, timedelta, timezone

import httpx
import pytest

from mailmind.domain.models import EmailRecord, HumanDecision
from mailmind.events.scheduler import Job, Scheduler
from mailmind.notify.notifier import CompositeNotifier, Notification, SlackWebhookNotifier
from mailmind.store.adapters import SqliteFollowupStore

from .helpers import Rec, make_runtime

ACTION = ("Priya Nair <priya@northwind.io>", "Need the report", "Can you send the Q3 report by tomorrow? Please confirm.")


def run_pipeline(env, polls=1):
    """One scheduler tick (poll) + drain the worker until idle (agent runs, then the notifications they enqueue)."""
    env.advance(seconds=61)
    env.rt.scheduler.tick()
    total = {}
    for _ in range(5):
        r = env.rt.worker.run_once()
        for k, v in r.items():
            total[k] = total.get(k, 0) + v
        if not sum(r.values()):
            break
    return total


@pytest.fixture
def env(tmp_path):
    e = make_runtime(tmp_path, digest_hour=23)  # digest has its own tests below
    run_pipeline(e)  # bootstrap tick
    e.rec.sent.clear()
    return e


# ------------------------------------------------------------------ the main path
def test_new_mail_is_triaged_automatically_and_notifies_once(env):
    env.g.deliver(*ACTION, thread_id="th-1")
    env.g.deliver("Deals <deals@shop.com>", "50% off sale", "Big sale! unsubscribe", headers={"List-Unsubscribe": "<u>"})
    run_pipeline(env)
    runs = {r["email_id"]: r for r in env.svc.store.list_runs()}
    assert runs["m1"]["status"] == "awaiting_human" and runs["m1"]["category"] == "action-required"
    assert runs["m2"]["status"] == "done" and runs["m2"]["category"] == "promotional"  # triaged, no draft, no human needed
    assert [(n.kind, n.title) for n in env.rec.sent] == [("review", "Review needed: Need the report")]  # the promo never pings you
    run_pipeline(env)  # polling again changes nothing
    assert len(env.svc.store.list_runs()) == 2 and len(env.rec.sent) == 1
    assert len(env.ob.list_notifications()) == 1 and env.ob.list_notifications()[0]["sent_at"]


def test_approving_the_review_still_works_for_agent_created_runs(env):
    env.g.deliver(*ACTION, thread_id="th-1")
    run_pipeline(env)
    rid = env.svc.store.list_reviews("pending")[0]["id"]
    out = env.svc.resume_review(rid, HumanDecision(action="approve", draft_version=1))
    assert out["run"]["status"] == "done" and env.svc.store.saved_drafts()[0]["to_addr"] == "priya@northwind.io"


def test_replayed_gmail_event_does_not_create_a_second_run(env):
    env.g.deliver(*ACTION)
    run_pipeline(env)
    ev = env.ob.list(type="new_email")[0]
    # layer 1: the same message key cannot be enqueued twice
    assert env.ob.enqueue("gmail:m1", "new_email", "gmail_history", ev["payload"])[1] is False
    # layer 2: even if the event were forced through the worker again, the service dedupes by idempotency key
    again = env.svc.process_email(EmailRecord.model_validate(ev["payload"]["email"]), "new_email", "gmail_history", ev["key"])
    assert again["duplicate"] is True and len(env.svc.store.list_runs()) == 1


# ------------------------------------------------------------------ ingest safety
def test_own_mail_is_never_processed(env):
    env.g.deliver("Me <me@example.test>", "note to self", "remember", labels=["INBOX"])  # self-addressed mail lands in INBOX
    run_pipeline(env)
    ev = env.ob.list(type="new_email")[0]
    assert ev["status"] == "skipped" and ev["skip_reason"] == "own_message" and env.svc.store.list_runs() == []


def test_sender_flood_is_capped_but_the_first_messages_get_through(tmp_path):
    env = make_runtime(tmp_path, sender_rate_limit_per_hour=2)
    run_pipeline(env)
    for i in range(5):
        env.g.deliver("Spammy <bot@x.io>", f"msg {i}", "Can you please confirm?")
    run_pipeline(env)
    st = [e["status"] + ":" + (e["skip_reason"] or "") for e in reversed(env.ob.list(type="new_email"))]
    assert st == ["done:", "done:"] + ["skipped:sender_rate_limited"] * 3
    assert len(env.svc.store.list_runs()) == 2


def test_hourly_run_budget_defers_instead_of_dropping(tmp_path):
    env = make_runtime(tmp_path, max_runs_per_hour=2)
    run_pipeline(env)
    for i in range(4):
        env.g.deliver(f"s{i}@x.io", f"msg {i}", "Can you please confirm?")
    run_pipeline(env)
    assert len(env.svc.store.list_runs()) == 2 and env.ob.counts().get("pending", 0) >= 2  # deferred, still queued
    env.advance(minutes=30)
    run_pipeline(env)
    assert len(env.svc.store.list_runs()) == 2  # the hour hasn't passed yet
    env.advance(minutes=45)
    run_pipeline(env)
    assert len(env.svc.store.list_runs()) == 4  # budget window rolled over; nothing was lost


def test_kill_switch_holds_new_mail_but_not_notifications(env):
    env.g.deliver(*ACTION)
    env.svc.store.set_paused(True)
    run_pipeline(env)
    assert env.svc.store.list_runs() == [] and env.ob.list(type="new_email")[0]["status"] == "pending"
    env.ob.enqueue("notify:x", "notify", "system", {"kind": "digest", "title": "t", "body": "b", "link": None})
    env.rt.worker.run_once()
    assert len(env.rec.sent) == 1  # unrelated deliveries continue
    env.svc.store.set_paused(False)
    run_pipeline(env)
    assert len(env.svc.store.list_runs()) == 1 and env.ob.list(type="new_email")[0]["status"] == "done"


# ------------------------------------------------------------------ reliability
def test_failing_events_retry_with_backoff_then_dead_letter(env, monkeypatch):
    env.g.deliver(*ACTION)
    monkeypatch.setattr(env.svc, "process_email", lambda *a, **k: (_ for _ in ()).throw(RuntimeError("db locked")))
    run_pipeline(env)
    ev = env.ob.list(type="new_email")[0]
    assert ev["status"] == "pending" and ev["attempts"] == 1 and "db locked" in ev["last_error"]
    for _ in range(6):
        env.advance(hours=2)
        env.rt.worker.run_once()
    ev = env.ob.list(type="new_email")[0]
    assert ev["status"] == "failed" and ev["attempts"] == env.svc.settings.max_event_attempts
    monkeypatch.undo()
    assert env.ob.retry(ev["id"])  # human clicks "Retry" in the UI after fixing the problem
    env.rt.worker.run_once()
    assert env.ob.get(ev["id"])["status"] == "done" and len(env.svc.store.list_runs()) == 1


def test_worker_that_died_mid_event_is_recovered_after_the_lease(env):
    env.g.deliver(*ACTION)
    env.advance(seconds=61)
    env.rt.scheduler.tick()
    stuck = env.ob.claim_next(lease_s=60)  # a worker claims it... and the process is killed
    assert stuck["status"] == "processing" and env.rt.worker.run_once() == {"done": 0, "skipped": 0, "deferred": 0, "retry": 0, "failed": 0}
    env.advance(seconds=61)
    env.rt.worker.run_once()
    assert env.ob.get(stuck["id"])["status"] == "done" and len(env.svc.store.list_runs()) == 1


def test_parallel_workers_process_each_event_exactly_once(tmp_path):
    env = make_runtime(tmp_path, digest_hour=23)
    run_pipeline(env)
    for i in range(18):
        env.g.deliver(f"s{i}@x.io", f"msg {i}", "FYI the notes are attached.")
    env.advance(seconds=61)
    env.rt.scheduler.tick()
    threads = [threading.Thread(target=env.rt.worker.run_once) for _ in range(3)]
    [t.start() for t in threads]
    [t.join() for t in threads]
    env.rt.worker.run_once()
    runs = env.svc.store.list_runs()
    assert len(runs) == 18 and len({r["email_id"] for r in runs}) == 18
    assert env.ob.counts().get("processing", 0) == 0 and env.ob.counts().get("failed", 0) == 0


def test_unknown_event_types_are_skipped_not_crashed(env):
    env.ob.enqueue("weird", "from_the_future", "x", {})
    assert env.rt.worker.run_once()["skipped"] == 1


# ------------------------------------------------------------------ scheduler
def test_scheduler_runs_jobs_on_interval_and_survives_failures():
    t = [datetime(2026, 11, 12, 10, 0, tzinfo=timezone.utc)]
    hits = {"a": 0, "b": 0}

    def boom():
        hits["a"] += 1
        raise RuntimeError("nope")

    def ok():
        hits["b"] += 1

    s = Scheduler([Job("a", 60, boom), Job("b", 120, ok)], lambda: t[0])
    assert s.tick() == ["a", "b"] and s.tick() == []
    t[0] += timedelta(seconds=60)
    assert s.tick() == ["a"]
    t[0] += timedelta(seconds=60)
    assert s.tick() == ["a", "b"] and hits == {"a": 3, "b": 2}
    st = {j["name"]: j for j in s.status()}
    assert "nope" in st["a"]["last_error"] and st["b"]["last_error"] is None  # a failing job never blocks the others


# ------------------------------------------------------------------ follow-ups
def plan_followup(env, thread="th-1", email="m1", due="2026-11-13"):
    SqliteFollowupStore(env.svc.store).schedule(thread, email, due, "waiting on Priya")


def test_followup_nudges_when_nobody_replied(env):
    env.g.deliver(*ACTION, thread_id="th-1")
    run_pipeline(env)
    env.rec.sent.clear()
    plan_followup(env)
    env.advance(days=1, minutes=5)
    run_pipeline(env)
    nudges = [n for n in env.rec.sent if n.kind == "followup"]
    assert len(nudges) == 1 and "Need the report" in nudges[0].title
    assert SqliteFollowupStore(env.svc.store).get("th-1")["status"] == "fired"
    run_pipeline(env)
    assert len([n for n in env.rec.sent if n.kind == "followup"]) == 1  # one nudge, ever


def test_followup_is_cancelled_when_the_user_already_replied(env):
    env.g.deliver(*ACTION, thread_id="th-1")
    run_pipeline(env)
    env.rec.sent.clear()
    plan_followup(env)
    env.g.send_as_me("th-1", "Re: Need the report", "On it!")
    env.advance(days=1, minutes=5)
    run_pipeline(env)
    assert [n for n in env.rec.sent if n.kind == "followup"] == []
    assert SqliteFollowupStore(env.svc.store).get("th-1")["status"] == "satisfied"


def test_followup_check_is_retried_not_guessed_when_gmail_is_down(env):
    env.g.deliver(*ACTION, thread_id="th-1")
    run_pipeline(env)
    env.rec.sent.clear()
    plan_followup(env)
    env.advance(days=1, minutes=5)
    env.rt.scheduler.tick()  # poller + scans run first and enqueue the follow-up event
    env.g.fail_next(RuntimeError("gmail 503"))  # ...so the NEXT Gmail call is the follow-up's thread check
    env.rt.worker.run_once()
    ev = env.ob.by_key("followup:th-1")
    assert ev["status"] == "pending" and ev["attempts"] == 1 and "gmail 503" in ev["last_error"]
    assert [n for n in env.rec.sent if n.kind == "followup"] == []  # no false "no reply yet" nudge
    env.advance(minutes=2)
    run_pipeline(env)
    assert len([n for n in env.rec.sent if n.kind == "followup"]) == 1


# ------------------------------------------------------------------ stale reviews & digest
def test_stale_review_gets_one_nudge_per_day_and_stops_when_resolved(env):
    env.g.deliver(*ACTION, thread_id="th-1")
    run_pipeline(env)
    env.rec.sent.clear()
    env.advance(hours=3)
    run_pipeline(env)
    assert env.rec.sent == []  # not stale yet
    env.advance(hours=22)
    env.rt.scheduler.jobs[1].next_run = None  # make the hourly scan due
    run_pipeline(env)
    assert [n.kind for n in env.rec.sent] == ["stale_review"]
    env.advance(hours=1)
    env.rt.scheduler.jobs[1].next_run = None
    run_pipeline(env)
    assert len(env.rec.sent) == 1  # same day: no repeat
    rid = env.svc.store.list_reviews("pending")[0]["id"]
    env.svc.resume_review(rid, HumanDecision(action="dismiss"))
    env.advance(days=1)
    env.rt.scheduler.jobs[1].next_run = None
    run_pipeline(env)
    assert len(env.rec.sent) == 1  # resolved: no more nudges


def test_digest_fires_once_per_local_day_after_the_digest_hour(tmp_path):
    e = make_runtime(tmp_path, now=datetime(2026, 11, 12, 6, 0, tzinfo=timezone.utc))  # before 08:00
    e.rt.scheduler.tick()
    e.rt.worker.run_once()
    assert e.ob.list_digests() == []
    e.g.deliver(*ACTION, thread_id="th-1")
    e.advance(hours=3)
    run_pipeline(e)
    d = e.ob.list_digests()
    assert len(d) == 1 and d[0]["date"] == "2026-11-12" and "1 review(s) waiting" in d[0]["text"] and "1 action-required" in d[0]["text"]
    assert [n.kind for n in e.rec.sent if n.kind == "digest"] == ["digest"]
    e.advance(hours=2)
    run_pipeline(e)
    assert len(e.ob.list_digests()) == 1  # same day: once
    e.advance(days=1)
    run_pipeline(e)
    assert len(e.ob.list_digests()) == 2


def test_digest_uses_the_configured_timezone(tmp_path):
    # 20:00 UTC is already 01:30 next day in IST, so the 08:00-IST digest has NOT fired yet for the new IST date at 20:00 UTC...
    e = make_runtime(tmp_path, now=datetime(2026, 11, 12, 20, 0, tzinfo=timezone.utc), timezone="Asia/Kolkata", quiet_hours="")
    e.rt.scheduler.tick()
    e.rt.worker.run_once()
    assert e.ob.list_digests() == []  # 01:30 IST on the 13th is before the digest hour
    e.advance(hours=3)  # 04:30 IST... still before 08:00
    e.rt.scheduler.tick()
    assert e.ob.list_digests() == []
    e.advance(hours=4)  # 08:30 IST
    run_pipeline(e)
    assert [d["date"] for d in e.ob.list_digests()] == ["2026-11-13"]


# ------------------------------------------------------------------ quiet hours & delivery
def test_notifications_are_held_during_quiet_hours_and_sent_when_they_end(tmp_path):
    e = make_runtime(tmp_path, now=datetime(2026, 11, 12, 23, 0, tzinfo=timezone.utc))
    run_pipeline(e)
    e.g.deliver(*ACTION, thread_id="th-1")
    run_pipeline(e)
    assert len(e.svc.store.list_runs()) == 1  # triage happens immediately, even at night...
    assert e.rec.sent == []  # ...but nobody is pinged
    held = e.ob.list(type="notify", status="pending")
    assert held and held[0]["next_attempt_at"].startswith("2026-11-13T07:00:00")
    e.t[0] = datetime(2026, 11, 13, 7, 1, tzinfo=timezone.utc)
    e.rt.worker.run_once()
    assert [n.kind for n in e.rec.sent if n.kind == "review"] == ["review"]


def test_notifier_outage_retries_without_duplicate_records(tmp_path):
    rec = Rec(fail_times=2)
    e = make_runtime(tmp_path, rec=rec, digest_hour=23)
    run_pipeline(e)
    e.g.deliver(*ACTION, thread_id="th-1")
    run_pipeline(e)
    assert rec.sent == [] and e.ob.list(type="notify", status="pending")
    for _ in range(3):
        e.advance(minutes=3)
        e.rt.worker.run_once()
    assert [n.kind for n in rec.sent if n.kind == "review"] == ["review"]
    notes = e.ob.list_notifications()
    assert len([n for n in notes if n["kind"] == "review"]) == 1 and all(n["sent_at"] for n in notes)


def test_slack_notifier_posts_json_and_failures_raise():
    seen = []
    ok = httpx.Client(transport=httpx.MockTransport(lambda r: (seen.append(json.loads(r.content)), httpx.Response(200))[1]))
    SlackWebhookNotifier("https://hooks.example/x", ok).send(Notification("review", "Review needed", "action-required", "http://ui"))
    assert "Review needed" in seen[0]["text"] and "http://ui" in seen[0]["text"]
    bad = httpx.Client(transport=httpx.MockTransport(lambda r: httpx.Response(500)))
    with pytest.raises(httpx.HTTPStatusError):
        SlackWebhookNotifier("https://hooks.example/x", bad).send(Notification("k", "t", "b"))


def test_composite_notifier_fails_only_if_every_channel_fails():
    good, bad = Rec(), Rec(fail_times=99)
    CompositeNotifier(bad, good).send(Notification("k", "t", "b"))
    assert len(good.sent) == 1
    with pytest.raises(RuntimeError):
        CompositeNotifier(Rec(fail_times=99), Rec(fail_times=99)).send(Notification("k", "t", "b"))


# ------------------------------------------------------------------ each protection layer, in isolation
def test_kill_switch_layer_1_worker_does_not_even_claim_new_mail_while_paused(env):
    env.g.deliver(*ACTION)
    env.advance(seconds=61)
    env.rt.scheduler.tick()
    env.svc.store.set_paused(True)
    env.rt.worker.run_once()
    ev = env.ob.list(type="new_email")[0]
    assert ev["status"] == "pending" and ev["attempts"] == 0 and ev["last_error"] is None  # untouched, not bounced around


def test_kill_switch_layer_2_handler_defers_by_itself_if_it_is_ever_reached(env):
    env.g.deliver(*ACTION)
    env.advance(seconds=61)
    env.rt.scheduler.tick()
    ev = env.ob.list(type="new_email")[0]
    env.svc.store.set_paused(True)
    res = env.rt.handlers.handle(ev)  # e.g. paused in the instant after the worker claimed it
    assert res.kind == "defer" and res.reason == "paused" and env.svc.store.list_runs() == []


def test_quiet_hours_layer_1_notifications_are_scheduled_for_the_end_of_quiet_hours(tmp_path):
    e = make_runtime(tmp_path, now=datetime(2026, 11, 12, 23, 0, tzinfo=timezone.utc), digest_hour=23)
    e.rt.handlers._notify("notify:k", "review", "t", "b")  # enqueue only: the worker has not seen it yet
    assert e.ob.by_key("notify:k")["next_attempt_at"].startswith("2026-11-13T07:00:00")


def test_quiet_hours_layer_2_delivery_rechecks_even_if_it_was_enqueued_earlier(tmp_path):
    e = make_runtime(tmp_path, now=datetime(2026, 11, 12, 23, 0, tzinfo=timezone.utc), digest_hour=23)
    e.ob.enqueue("notify:k", "notify", "system", {"kind": "review", "title": "t", "body": "b", "link": None})  # no not_before at all
    r = e.rt.worker.run_once()
    assert r["deferred"] == 1 and e.rec.sent == [] and e.ob.by_key("notify:k")["next_attempt_at"].startswith("2026-11-13T07:00:00")

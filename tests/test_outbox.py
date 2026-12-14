import threading
from datetime import datetime, timedelta, timezone

import pytest

from mailmind.events.outbox import Outbox
from mailmind.store.db import AppStore

T0 = datetime(2026, 11, 12, 10, 0, tzinfo=timezone.utc)


@pytest.fixture
def env():
    t = [T0]
    return Outbox(AppStore(":memory:"), clock=lambda: t[0]), t


def test_enqueue_is_idempotent_on_key(env):
    ob, _ = env
    assert ob.enqueue("k", "new_email", "s", {"a": 1}) == (1, True)
    assert ob.enqueue("k", "new_email", "s", {"a": 2}) == (1, False)
    assert ob.get(1)["payload"] == {"a": 1}


def test_claim_is_exclusive_and_respects_not_before_and_exclusions(env):
    ob, t = env
    ob.enqueue("later", "notify", "s", {}, not_before=T0 + timedelta(minutes=5))
    ob.enqueue("now", "new_email", "s", {})
    assert ob.claim_next(exclude_types=("new_email",)) is None  # the only due event is excluded; the other isn't due yet
    first = ob.claim_next()
    assert first["key"] == "now" and first["status"] == "processing" and ob.claim_next() is None
    t[0] += timedelta(minutes=6)
    assert ob.claim_next()["key"] == "later"


def test_parallel_claims_never_double_deliver(env):
    ob, _ = env
    for i in range(40):
        ob.enqueue(f"k{i}", "new_email", "s", {})
    got, lock = [], threading.Lock()

    def worker():
        while (ev := ob.claim_next()):
            with lock:
                got.append(ev["id"])

    ts = [threading.Thread(target=worker) for _ in range(6)]
    [x.start() for x in ts]
    [x.join() for x in ts]
    assert sorted(got) == list(range(1, 41))  # every event claimed exactly once


def test_fail_backs_off_exponentially_then_dead_letters_and_retry_revives(env):
    ob, t = env
    eid, _ = ob.enqueue("k", "new_email", "s", {})
    delays = []
    for _ in range(2):
        ob.claim_next()
        assert ob.fail(eid, "boom", max_attempts=3) == "pending"
        delays.append((datetime.fromisoformat(ob.get(eid)["next_attempt_at"]) - t[0]).total_seconds())
        t[0] += timedelta(hours=1)
    assert delays == [30, 60]
    ob.claim_next()
    assert ob.fail(eid, "boom", max_attempts=3) == "failed" and ob.get(eid)["status"] == "failed"
    assert ob.claim_next() is None  # dead-lettered: never auto-retried
    assert ob.retry(eid) and ob.get(eid)["attempts"] == 0 and ob.claim_next()["id"] == eid
    assert ob.retry(eid) is False  # only failed/skipped events can be retried


def test_defer_does_not_consume_attempts_and_lease_expiry_recovers_crashed_workers(env):
    ob, t = env
    eid, _ = ob.enqueue("k", "new_email", "s", {})
    ob.claim_next()
    ob.defer(eid, t[0] + timedelta(minutes=10), "paused")
    assert ob.get(eid)["attempts"] == 0 and ob.claim_next() is None
    t[0] += timedelta(minutes=11)
    ob.claim_next(lease_s=60)  # a worker takes it, then dies
    assert ob.reclaim_expired() == 0
    t[0] += timedelta(seconds=61)
    assert ob.reclaim_expired() == 1 and ob.get(eid)["status"] == "pending" and ob.get(eid)["attempts"] == 1


def test_sender_count_is_bounded_by_event_id_and_ignores_skipped(env):
    ob, t = env
    ids = [ob.enqueue(f"k{i}", "new_email", "s", {}, sender="a@x.io")[0] for i in range(4)]
    assert [ob.count_sender_since("a@x.io", T0 - timedelta(hours=1), i) for i in ids] == [1, 2, 3, 4]
    ob.skip(ids[2], "x")
    assert ob.count_sender_since("a@x.io", T0 - timedelta(hours=1), ids[3]) == 3
    assert ob.count_sender_since("a@x.io", T0 + timedelta(hours=1)) == 0  # outside the window


def test_cursor_and_poll_status_roundtrip(env):
    ob, _ = env
    assert ob.get_cursor("me") is None
    ob.record_poll("me", error="boom")
    ob.set_cursor("me", "123")
    ob.record_poll("me", error=None, new_events=3, resynced=True)
    c = ob.get_cursor("me")
    assert c["history_id"] == "123" and c["last_error"] is None and c["last_new_events"] == 3 and c["last_resync_at"]


def test_claim_cannot_double_deliver_even_after_a_stale_read(env, monkeypatch):
    """Deterministic version of the race: the SELECT sees an event that another worker has just claimed.
    Only the `AND status='pending'` guard on the UPDATE stands between us and processing it twice."""
    ob, _ = env
    eid, _ = ob.enqueue("k", "new_email", "s", {})
    assert ob.claim_next()["id"] == eid  # worker A owns it
    real_q = ob.s._q
    monkeypatch.setattr(ob.s, "_q", lambda sql, a=(): [{"id": eid}] if sql.startswith("SELECT id FROM events WHERE status='pending'") else real_q(sql, a))
    assert ob.claim_next() is None  # worker B read a stale row, but must lose the claim

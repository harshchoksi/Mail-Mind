import pytest

from mailmind.events.outbox import Outbox
from mailmind.gmail.api import GmailTransientError
from mailmind.gmail.fake import FakeGmailApi
from mailmind.gmail.poller import GmailHistoryPoller
from mailmind.settings import Settings
from mailmind.store.db import AppStore


def setup(**kw):
    g = FakeGmailApi(page_size=kw.pop("page_size", 100))
    ob = Outbox(AppStore(":memory:"))
    return g, ob, GmailHistoryPoller(g, ob, Settings(_env_file=None, **kw))


def keys(ob):
    return sorted(e["key"] for e in ob.list())


def test_bootstrap_records_cursor_without_backfilling_old_mail():
    g, ob, p = setup()
    g.deliver("a@x.io", "old", "old")
    r = p.poll()
    assert r.bootstrapped and r.new_events == 0 and ob.get_cursor("me")["history_id"] == str(g.hid) and keys(ob) == []
    g.deliver("b@x.io", "new", "new")
    assert p.poll().new_events == 1 and keys(ob) == ["gmail:m2"]


def test_optional_backfill_enqueues_recent_mail_oldest_first():
    g, ob, p = setup(backfill_max=2)
    for i in range(3):
        g.deliver(f"s{i}@x.io", f"s{i}", "b")
    r = p.poll()
    assert r.new_events == 2 and [e["key"] for e in ob.list()][::-1] == ["gmail:m2", "gmail:m3"]  # the 2 newest, oldest first
    assert ob.list()[0]["source"] == "gmail_backfill"


def test_incremental_polls_only_fetch_new_mail_and_never_rescan():
    g, ob, p = setup()
    p.poll()
    g.deliver("a@x.io", "1", "b")
    p.poll()
    g.calls.clear()
    assert p.poll().new_events == 0
    assert "get_message" not in g.calls and "list_messages" not in g.calls  # the point of the History API


def test_pagination_dedupe_and_filters():
    g, ob, p = setup(page_size=2)
    p.poll()
    for i in range(5):
        g.deliver(f"s{i}@x.io", f"s{i}", "b")
    g.history.append((g.hid, "m3"))  # the same message appears in a second history record
    sent = g.deliver("me@example.test", "my reply", "b", labels=["SENT"])
    draft = g.deliver("me@example.test", "draft", "b", labels=["DRAFT", "INBOX"])
    gone = g.deliver("z@x.io", "deleted", "b")
    g.delete(gone)
    r = p.poll()
    assert r.new_events == 5 and keys(ob) == [f"gmail:m{i}" for i in range(1, 6)]
    assert r.skipped == 2  # the draft and the deleted message; SENT never reaches INBOX history at all
    assert {sent, draft}.isdisjoint({k.split(":")[1] for k in keys(ob)})


def test_events_carry_parsed_email_and_normalized_sender():
    g, ob, p = setup()
    p.poll()
    g.deliver("Priya Nair <Priya@Northwind.IO>", "Subj", "Body text", thread_id="th-9", headers={"List-Unsubscribe": "<u>"})
    p.poll()
    ev = ob.list()[0]
    assert ev["sender"] == "priya@northwind.io" and ev["type"] == "new_email"
    e = ev["payload"]["email"]
    assert e["gmail_thread_id"] == "th-9" and e["body"] == "Body text" and e["flags"]["is_mailing_list"] is True


def test_cursor_advances_only_after_events_are_stored(monkeypatch):
    g, ob, p = setup()
    p.poll()
    before = ob.get_cursor("me")["history_id"]
    for i in range(3):
        g.deliver(f"s{i}@x.io", "s", "b")
    real, n = ob.enqueue, {"n": 0}

    def flaky(*a, **kw):
        n["n"] += 1
        if n["n"] == 2:
            raise RuntimeError("disk full")
        return real(*a, **kw)

    monkeypatch.setattr(ob, "enqueue", flaky)
    with pytest.raises(RuntimeError):
        p.poll()
    assert ob.get_cursor("me")["history_id"] == before and len(ob.list()) == 1  # cursor held back; first event kept
    assert "disk full" in ob.get_cursor("me")["last_error"]
    monkeypatch.setattr(ob, "enqueue", real)
    p.poll()
    assert keys(ob) == ["gmail:m1", "gmail:m2", "gmail:m3"]  # replay completes with no duplicates
    assert ob.get_cursor("me")["history_id"] == str(g.hid) and ob.get_cursor("me")["last_error"] is None


def test_crash_between_enqueue_and_cursor_save_loses_and_duplicates_nothing(monkeypatch):
    g, ob, p = setup()
    p.poll()
    g.deliver("a@x.io", "1", "b")
    g.deliver("b@x.io", "2", "b")
    real = ob.set_cursor
    monkeypatch.setattr(ob, "set_cursor", lambda *a: (_ for _ in ()).throw(RuntimeError("killed")))
    with pytest.raises(RuntimeError):
        p.poll()
    assert len(ob.list()) == 2
    monkeypatch.setattr(ob, "set_cursor", real)
    r = p.poll()  # replays the same history window
    assert r.new_events == 0 and len(ob.list()) == 2 and ob.get_cursor("me")["history_id"] == str(g.hid)


def test_transient_errors_keep_the_cursor_and_are_recorded():
    g, ob, p = setup()
    p.poll()
    cursor = ob.get_cursor("me")["history_id"]
    g.deliver("a@x.io", "1", "b")
    g.fail_next(GmailTransientError("429 slow down"))
    with pytest.raises(GmailTransientError):
        p.poll()
    c = ob.get_cursor("me")
    assert c["history_id"] == cursor and "429" in c["last_error"]
    r = p.poll()  # the next tick recovers by itself: same window is re-read, the error is cleared
    assert r.new_events == 1 and keys(ob) == ["gmail:m1"]
    c = ob.get_cursor("me")
    assert c["last_error"] is None and c["history_id"] == str(g.hid)


def test_failure_while_fetching_a_message_does_not_skip_it():
    g, ob, p = setup()
    p.poll()
    g.deliver("a@x.io", "1", "b")
    g.deliver("b@x.io", "2", "b")
    orig = g.get_message
    state = {"n": 0}

    def flaky(mid):
        state["n"] += 1
        if state["n"] == 2:
            raise GmailTransientError("boom")
        return orig(mid)

    g.get_message = flaky
    with pytest.raises(GmailTransientError):
        p.poll()
    g.get_message = orig
    p.poll()
    assert keys(ob) == ["gmail:m1", "gmail:m2"]


def test_expired_cursor_triggers_bounded_resync_without_duplicates_or_gaps():
    g, ob, p = setup(resync_limit=3)
    p.poll()
    for i in range(5):
        g.deliver(f"s{i}@x.io", f"s{i}", "b")
    p.poll()
    assert len(ob.list()) == 5
    g.expire_history()
    late = {}
    real_list = g.list_messages

    def list_and_receive_mid_resync(q, n):
        out = real_list(q, n)
        late["id"] = g.deliver("late@x.io", "arrived mid-resync", "b")  # arrives AFTER the cursor was captured
        return out

    g.list_messages = list_and_receive_mid_resync
    r = p.poll()
    assert r.resynced and r.scanned == 3 and r.new_events == 0  # bounded; those 3 were already enqueued -> deduped
    assert ob.get_cursor("me")["last_resync_at"] and len(ob.list()) == 5
    g.list_messages = real_list
    assert p.poll().new_events == 1 and f"gmail:{late['id']}" in keys(ob)  # no gap: cursor was captured before listing

import sqlite3

import pytest

from mailmind.adapters.protocols import DraftToSave
from mailmind.store.adapters import SqliteDraftStore, SqliteFollowupStore, SqliteTaskStore
from mailmind.store.db import AppStore


@pytest.fixture
def store():
    return AppStore(":memory:")


def mk_run(store, tid, key="k", n=1, status="running", idem=None, email="e"):
    store.create_run(thread_id=tid, run_key=key, run_n=n, email_id=email, idempotency_key=idem or tid, status=status)


def test_run_numbers_and_idempotency_are_unique(store):
    assert store.next_run_n("k") == 1
    mk_run(store, "k:1")
    assert store.next_run_n("k") == 2
    with pytest.raises(sqlite3.IntegrityError):
        mk_run(store, "k:2", idem="k:1")
    assert store.get_run_by_idempotency("k:1")["thread_id"] == "k:1"


def test_single_open_review_per_thread_is_refreshed_not_duplicated(store):
    a = store.upsert_open_review("t", 1, {"v": 1})
    b = store.upsert_open_review("t", 2, {"v": 2})
    assert a == b and store.get_review(a)["payload"] == {"v": 2} and store.get_review(a)["draft_version"] == 2
    assert len(store.list_reviews("pending")) == 1


def test_claim_is_atomic_and_release_restores(store):
    rid = store.upsert_open_review("t", 0, {})
    assert store.claim_review(rid) is True
    assert store.claim_review(rid) is False  # second concurrent resume loses
    assert store.open_review("t")["status"] == "resuming"
    store.release_review(rid)
    assert store.get_review(rid)["status"] == "pending"
    store.claim_review(rid)
    store.resolve_review(rid)
    assert store.open_review("t") is None
    assert store.upsert_open_review("t", 0, {}) != rid  # a new interrupt after resolve gets a new review row


def test_supersede_only_touches_waiting_runs_of_same_key(store):
    mk_run(store, "k:1", status="awaiting_human")
    mk_run(store, "other:1", key="other", status="awaiting_human")
    mk_run(store, "k:2", n=2, status="running")
    rid = store.upsert_open_review("k:1", 0, {})
    assert store.supersede_open("k", "k:2") == ["k:1"]
    assert store.get_run("k:1")["status"] == "superseded" and store.get_review(rid)["status"] == "superseded"
    assert store.get_run("other:1")["status"] == "awaiting_human"


def test_pause_flag(store):
    assert store.is_paused() is False
    store.set_paused(True)
    assert store.is_paused() is True
    store.set_paused(False)
    assert store.is_paused() is False


def test_analytics_math(store):
    def dec(action, **kw):
        base = dict(thread_id="t", review_id=1, email_id="e", action=action, predicted_category="action-required", original_draft="draft")
        store.add_decision(**{**base, **kw})
    dec("approve")
    dec("edit_approve", edit_ratio=0.75, seconds_to_decide=10)
    dec("reject")
    dec("reassign_category", original_draft=None, predicted_category="spam", new_category="informational", seconds_to_decide=30)
    mk_run(store, "a:1", status="done")
    store.update_run("a:1", category="spam", needs_human=1, revisions=2)
    a = store.analytics()
    assert a["draft_approval_rate"] == pytest.approx(2 / 3) and a["draft_edit_rate"] == 0.5
    assert a["avg_edit_change"] == pytest.approx(0.25) and a["median_seconds_to_decide"] == 20
    assert a["classifier_corrections"]["spam"] == {"reviewed": 1, "reassigned": 1, "correction_rate": 1.0}
    assert a["needs_human_rate"] == 1.0 and a["avg_revisions"] == 2


def test_sqlite_adapters_are_idempotent(store):
    d = DraftToSave("e1", "t1", "a@b.c", "Re: x", "body", "<m>", None, 1)
    drafts = SqliteDraftStore(store)
    assert drafts.save(d) == drafts.save(d) and len(store.saved_drafts()) == 1
    tasks = SqliteTaskStore(store)
    t1, c1 = tasks.add("e1", "do it", None)
    t2, c2 = tasks.add("e1", "do it", None)
    assert t1 == t2 and (c1, c2) == (True, False)
    f = SqliteFollowupStore(store)
    assert f.schedule("t1", "e1", "2026-11-20", "r")[1] is True and f.schedule("t1", "e1", "2026-11-21", "r")[1] is False

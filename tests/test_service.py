import pytest

from mailmind.domain.models import EmailRecord, HumanDecision
from mailmind.service import BadDecision, Conflict, NotFound, Paused

from .helpers import ACTION_EMAIL, UNSURE_EMAIL, ScriptedPlanner, make_service


def E(**o):
    return EmailRecord(**{**ACTION_EMAIL, **o})


def approve(v=1):
    return HumanDecision(action="approve", draft_version=v)


def test_process_then_approve_persists_everything(tmp_path):
    svc = make_service(tmp_path)
    run = svc.process_email(E())
    assert run["status"] == "awaiting_human" and run["category"] == "action-required" and run["open_review_id"]
    rev = svc.store.get_review(run["open_review_id"])
    assert rev["payload"]["draft"]["version"] == 1 and rev["draft_version"] == 1
    out = svc.resume_review(rev["id"], approve())
    assert out["run"]["status"] == "done" and out["next_review_id"] is None and out["run"]["draft_saved_id"]
    d = svc.store.list_decisions()[0]
    assert d["action"] == "approve" and d["predicted_category"] == "action-required" and d["seconds_to_decide"] is not None
    assert svc.store.saved_drafts()[0]["to_addr"] == "priya@northwind.io"
    assert svc.store.list_reviews("pending") == []


def test_reject_creates_next_review_with_new_version(tmp_path):
    svc = make_service(tmp_path)
    rid = svc.process_email(E())["open_review_id"]
    out = svc.resume_review(rid, HumanDecision(action="reject", draft_version=1, feedback="shorter"))
    assert out["next_review_id"] and out["next_review_id"] != rid and out["run"]["revisions"] == 1
    nxt = svc.store.get_review(out["next_review_id"])
    assert nxt["payload"]["draft"]["version"] == 2 and svc.store.get_review(rid)["status"] == "resolved"
    d = svc.store.list_decisions()[0]
    assert d["feedback"] == "shorter" and d["original_draft"]


def test_edit_approve_records_edit_ratio_and_saves_human_text(tmp_path):
    svc = make_service(tmp_path)
    rid = svc.process_email(E())["open_review_id"]
    svc.resume_review(rid, HumanDecision(action="edit_approve", draft_version=1, edited_body="Totally different reply text."))
    d = svc.store.list_decisions()[0]
    assert 0 <= d["edit_ratio"] < 1 and d["edited_body"] == "Totally different reply text."
    assert svc.store.saved_drafts()[0]["body"] == "Totally different reply text."


def test_double_resume_and_stale_and_invalid_decisions_are_refused(tmp_path):
    svc = make_service(tmp_path)
    rid = svc.process_email(E())["open_review_id"]
    with pytest.raises(Conflict, match="stale"):
        svc.resume_review(rid, approve(9))
    with pytest.raises(BadDecision, match="draft_version is required"):
        svc.resume_review(rid, HumanDecision(action="approve"))
    assert svc.store.get_review(rid)["status"] == "pending"  # refused requests do not consume the review
    svc.resume_review(rid, approve())
    with pytest.raises(Conflict, match="already resolved"):
        svc.resume_review(rid, approve())
    with pytest.raises(NotFound):
        svc.resume_review(999, approve())
    assert len(svc.store.saved_drafts()) == 1


def test_classification_only_review_has_restricted_actions(tmp_path):
    svc = make_service(tmp_path)
    run = svc.process_email(EmailRecord(**UNSURE_EMAIL))
    rid = run["open_review_id"]
    assert svc.store.get_review(rid)["payload"]["draft"] is None
    with pytest.raises(BadDecision, match="not allowed"):
        svc.resume_review(rid, HumanDecision(action="edit_approve", edited_body="x", draft_version=1))
    out = svc.resume_review(rid, HumanDecision(action="reassign_category", new_category="promotional"))
    assert out["run"]["status"] == "done" and out["run"]["category"] == "promotional"


def test_duplicate_event_is_deduplicated(tmp_path):
    svc = make_service(tmp_path)
    a = svc.process_email(E(), idempotency_key="evt-1")
    b = svc.process_email(E(), idempotency_key="evt-1")
    assert b["duplicate"] is True and a["thread_id"] == b["thread_id"] and len(svc.store.list_runs()) == 1


def test_newer_run_supersedes_waiting_review(tmp_path):
    svc = make_service(tmp_path)
    first = svc.process_email(E(email_id="m1"))
    second = svc.process_email(E(email_id="m2"))  # same gmail_thread_id -> same mail thread
    assert first["thread_id"].endswith(":1") and second["thread_id"].endswith(":2")
    assert svc.store.get_run(first["thread_id"])["status"] == "superseded"
    with pytest.raises(Conflict, match="superseded"):
        svc.resume_review(first["open_review_id"], approve())
    assert [r["id"] for r in svc.store.list_reviews("pending")] == [second["open_review_id"]]


def test_pause_blocks_new_runs_but_not_human_decisions(tmp_path):
    svc = make_service(tmp_path)
    rid = svc.process_email(E())["open_review_id"]
    svc.store.set_paused(True)
    with pytest.raises(Paused):
        svc.process_email(E(email_id="other", gmail_thread_id="x"))
    assert svc.resume_review(rid, approve())["run"]["status"] == "done"


def test_reprocess_and_manual_draft(tmp_path):
    svc = make_service(tmp_path)
    info = svc.process_email(EmailRecord(email_id="i1", gmail_thread_id="th-i", sender="Lena <lena@ourteam.dev>", subject="Notes",
                                         body="FYI the notes are attached.", received_at="Mon"))
    svc.resume_review(info["open_review_id"], HumanDecision(action="approve"))  # confirm informational
    assert svc.store.saved_drafts() == []
    again = svc.reprocess("i1", "manual_draft")
    assert again["thread_id"].endswith(":2") and again["status"] == "awaiting_human"
    assert svc.store.get_review(again["open_review_id"])["payload"]["draft"]["version"] == 1
    with pytest.raises(NotFound):
        svc.reprocess("missing")


def test_planner_crash_is_persisted_as_failed_run(tmp_path):
    svc = make_service(tmp_path, planner=ScriptedPlanner([RuntimeError("provider down")]))
    run = svc.process_email(E())
    assert run["status"] == "failed" and "provider down" in run["status_reason"] and run["open_review_id"] is None


def test_failed_resume_releases_the_review(tmp_path, monkeypatch):
    svc = make_service(tmp_path)
    rid = svc.process_email(E())["open_review_id"]
    monkeypatch.setattr(svc.runner, "resume", lambda *a, **k: (_ for _ in ()).throw(RuntimeError("boom")))
    with pytest.raises(RuntimeError):
        svc.resume_review(rid, approve())
    assert svc.store.get_review(rid)["status"] == "pending" and svc.store.list_decisions() == []


def test_pending_review_survives_service_restart(tmp_path):
    svc = make_service(tmp_path)
    rid = svc.process_email(E())["open_review_id"]
    del svc
    svc2 = make_service(tmp_path)  # new process: same sqlite files, fresh in-memory objects
    assert [r["id"] for r in svc2.store.list_reviews("pending")] == [rid]
    assert svc2.resume_review(rid, approve())["run"]["status"] == "done"


def test_concurrent_duplicate_race_is_resolved_by_the_unique_constraint(tmp_path, monkeypatch):
    """Two callers both miss the early dedupe check; the DB unique index must still collapse them into one run."""
    svc = make_service(tmp_path)
    first = svc.process_email(E(), idempotency_key="evt-race")
    real, calls = svc.store.get_run_by_idempotency, {"n": 0}

    def flaky(key):
        calls["n"] += 1
        return None if calls["n"] == 1 else real(key)  # the first lookup 'races' and sees nothing

    monkeypatch.setattr(svc.store, "get_run_by_idempotency", flaky)
    again = svc.process_email(E(), idempotency_key="evt-race")
    assert again["duplicate"] is True and again["thread_id"] == first["thread_id"] and len(svc.store.list_runs()) == 1

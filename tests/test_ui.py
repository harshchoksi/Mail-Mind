"""Headless Streamlit tests (streamlit.testing.AppTest) against a fake API client."""
from pathlib import Path

import pytest
from streamlit.testing.v1 import AppTest

from mailmind.ui.api_client import ApiError

APP = str(Path(__file__).resolve().parents[1] / "mailmind" / "ui" / "streamlit_app.py")


def review(rid=1, draft=True, needs_human=False, category="action-required"):
    return {"id": rid, "thread_id": f"t{rid}:1", "status": "pending", "payload": {
        "kind": "review",
        "email": {"email_id": f"e{rid}", "sender": "Priya <p@x.io>", "subject": f"Subject {rid}", "received_at": "Mon", "body": "EMAILBODY", "attachments": []},
        "classification": {"category": category, "urgency": "high", "confidence": 0.9, "rationale": "because", "needs_human": needs_human},
        "summary": "A summary.", "risk_flags": ["deadline: Friday"], "planner_rationale": "needs review",
        "draft": {"version": 1, "body": "Hello draft", "source": "llm"} if draft else None,
        "allowed_actions": ["approve", "reassign_category", "snooze", "dismiss"] + (["edit_approve", "reject"] if draft else [])}}


class FakeApi:
    def __init__(self, reviews=None, health=None, fail=None):
        self.pending = list(reviews if reviews is not None else [review()])
        self.h = health or {"status": "ok", "demo": False, "paused": False}
        self.fail, self.calls = fail, []

    def health(self):
        if self.fail == "down":
            raise ApiError(0, "cannot reach the API (ConnectError)")
        return self.h

    def reviews(self): return self.pending

    def resume(self, rid, decision):
        self.calls.append(("resume", rid, decision))
        if self.fail == "conflict":
            raise ApiError(409, "review 1 is already resolved")
        self.pending = [r for r in self.pending if r["id"] != rid]
        return {"review_id": rid, "run": {"status": "done"}, "next_review_id": None}

    def runs(self, status=None):
        return [{"thread_id": "t1:1", "status": "escalated", "category": "spam", "urgency": "low", "sender": "a", "subject": "S", "status_reason": "max_steps",
                 "updated_at": "now", "email_id": "e1"}]

    def thread(self, tid):
        return {"run": {**self.runs()[0]}, "state": {"trace": [{"step": 1, "tool": "classify_email", "outcome": "ok", "rationale": "r", "message": "m"}]}}

    def reprocess(self, email_id, trigger="new_email"):
        self.calls.append(("reprocess", email_id, trigger))
        return {"thread_id": "e1:2", "status": "awaiting_human"}

    def analytics(self):
        return {"runs_total": 3, "draft_approval_rate": 0.5, "draft_edit_rate": None, "needs_human_rate": 0.33, "runs_by_status": {"done": 3},
                "runs_by_category": {"spam": 1}, "decisions_by_action": {"approve": 1}, "classifier_corrections": {}}

    def decisions(self): return []
    def drafts(self): return []
    def pause(self): self.calls.append(("pause",))
    def unpause(self): self.calls.append(("unpause",))
    def samples(self): return []


def run_app(monkeypatch, fake):
    monkeypatch.setattr("mailmind.ui.api_client.make_client", lambda: fake)
    at = AppTest.from_file(APP, default_timeout=15)
    at.run()
    assert not at.exception, [e.value for e in at.exception]
    return at


def test_empty_state(monkeypatch):
    at = run_app(monkeypatch, FakeApi(reviews=[]))
    assert "No pending reviews" in at.info[0].value


def test_review_is_shown_with_flags_and_draft(monkeypatch):
    at = run_app(monkeypatch, FakeApi())
    assert at.text_area(key="body-1").value == "EMAILBODY" and at.text_area(key="body-1").disabled
    assert at.text_area(key="draft-1-1").value == "Hello draft"
    assert any("deadline: Friday" in w.value for w in at.warning)
    assert at.button(key="approve").label == "Approve draft"


def test_approve_unchanged_sends_plain_approve_with_version(monkeypatch):
    fake = FakeApi()
    at = run_app(monkeypatch, fake)
    at.button(key="approve").click().run()
    assert fake.calls == [("resume", 1, {"action": "approve", "draft_version": 1})]
    assert any("Approved" in s.value for s in at.success)
    assert "No pending reviews" in at.info[0].value  # list refreshed after the decision


def test_editing_the_draft_turns_approve_into_edit_approve(monkeypatch):
    fake = FakeApi()
    at = run_app(monkeypatch, fake)
    at.text_area(key="draft-1-1").set_value("My own wording").run()
    assert at.button(key="approve").label == "Approve my edited version"
    at.button(key="approve").click().run()
    assert fake.calls[0][2] == {"action": "edit_approve", "edited_body": "My own wording", "draft_version": 1}


def test_reject_requires_feedback(monkeypatch):
    fake = FakeApi()
    at = run_app(monkeypatch, fake)
    at.button(key="reject").click().run()
    assert fake.calls == [] and any("feedback" in e.value for e in at.error)
    at.text_area(key="fb-1").set_value("too long").run()
    at.button(key="reject").click().run()
    assert fake.calls == [("resume", 1, {"action": "reject", "feedback": "too long", "draft_version": 1})]


def test_reassign_snooze_dismiss(monkeypatch):
    for key, expect in (("reassign", "reassign_category"), ("snooze", "snooze"), ("dismiss", "dismiss")):
        fake = FakeApi()
        at = run_app(monkeypatch, fake)
        at.button(key=key).click().run()
        assert fake.calls[0][2]["action"] == expect
    fake = FakeApi()
    at = run_app(monkeypatch, fake)
    at.selectbox(key="reassign_cat").set_value("promotional").run()
    at.button(key="reassign").click().run()
    assert fake.calls[0][2]["new_category"] == "promotional"


def test_classification_only_review_has_no_draft_controls(monkeypatch):
    at = run_app(monkeypatch, FakeApi([review(draft=False, needs_human=True, category="spam")]))
    assert at.button(key="approve").label == "Confirm classification"
    assert len([b for b in at.button if b.key == "reject"]) == 0
    at.button(key="approve").click().run()


def test_api_error_is_shown_not_swallowed(monkeypatch):
    fake = FakeApi(fail="conflict")
    at = run_app(monkeypatch, fake)
    at.button(key="approve").click().run()
    assert any("already resolved" in e.value for e in at.error)


def test_api_down_shows_actionable_message(monkeypatch):
    at = run_app(monkeypatch, FakeApi(fail="down"))
    assert "Cannot reach the MailMind API" in at.error[0].value


def test_demo_banner_and_pause_controls(monkeypatch):
    fake = FakeApi(health={"status": "ok", "demo": True, "paused": False})
    at = run_app(monkeypatch, fake)
    assert any("DEMO MODE" in w.value for w in at.sidebar.warning)
    at.sidebar.button(key="pause").click().run()
    assert ("pause",) in fake.calls
    fake2 = FakeApi(health={"status": "ok", "demo": False, "paused": True})
    at = run_app(monkeypatch, fake2)
    assert any("PAUSED" in e.value for e in at.sidebar.error)
    at.sidebar.button(key="unpause").click().run()
    assert ("unpause",) in fake2.calls


def test_other_pages_render_and_escalated_runs_can_be_reprocessed(monkeypatch):
    fake = FakeApi()
    at = run_app(monkeypatch, fake)
    for page in ("Analytics", "History", "Saved drafts", "Runs & trace"):
        at.sidebar.radio(key="page").set_value(page).run()
        assert not at.exception, (page, [e.value for e in at.exception])
    assert any("needs your attention" in e.value for e in at.error)  # escalated run is called out
    at.button(key="manual_draft").click().run()
    assert ("reprocess", "e1", "manual_draft") in fake.calls


def test_activity_page_shows_poller_health_errors_and_retry(monkeypatch):
    fake = FakeApi()
    fake.poller = lambda: {"enabled": True, "worker_running": True, "events": {"pending": 2, "failed": 1},
                           "cursor": {"history_id": "1234", "last_poll_at": "2026-11-12T10:00:00", "last_new_events": 2,
                                      "last_error": "GmailTransientError: 429", "last_resync_at": "2026-11-11T08:00:00"},
                           "jobs": [{"name": "poll_gmail", "interval_s": 60, "runs": 3, "last_run": "t", "last_error": None}]}
    fake.events = lambda status=None: [{"id": 7, "type": "new_email", "status": "failed", "attempts": 5, "skip_reason": None,
                                        "last_error": "boom", "created_at": "t", "key": "gmail:m7"}]
    fake.notifications = lambda: []
    fake.digests = lambda: []
    fake.retry_event = lambda eid: fake.calls.append(("retry", eid)) or {"retried": eid}
    fake.poll_now = lambda: fake.calls.append(("poll_now",)) or {"new_events": 0}
    at = run_app(monkeypatch, fake)
    at.sidebar.radio(key="page").set_value("Activity").run()
    assert not at.exception
    assert any("429" in e.value and "cursor did not advance" in e.value for e in at.error)
    assert any("resync" in w.value for w in at.warning)
    at.button(key="retry_event").click().run()
    at.button(key="poll_now").click().run()
    assert ("retry", 7) in fake.calls and ("poll_now",) in fake.calls


def test_activity_page_explains_when_proactive_mode_is_off(monkeypatch):
    fake = FakeApi()
    fake.poller = lambda: {"enabled": False, "events": {}}
    fake.events = lambda status=None: []
    fake.notifications = lambda: []
    fake.digests = lambda: []
    at = run_app(monkeypatch, fake)
    at.sidebar.radio(key="page").set_value("Activity").run()
    assert any("nothing is watching your mailbox" in i.value for i in at.info)


def test_manual_draft_on_spam_explains_no_reply_needed(monkeypatch):
    """Original Mail Mind rule: 'That email is spam: no reply needed. Pick another.'"""
    fake = FakeApi()
    fake.reprocess = lambda email_id, trigger="new_email": fake.calls.append(("reprocess", email_id, trigger)) or \
        {"thread_id": "e1:2", "status": "done", "category": "spam"}
    at = run_app(monkeypatch, fake)
    at.sidebar.radio(key="page").set_value("Runs & trace").run()
    at.button(key="manual_draft").click().run()
    assert ("reprocess", "e1", "manual_draft") in fake.calls
    assert any("That email is spam: no reply needed" in w.value for w in at.warning)

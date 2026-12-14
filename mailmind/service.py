"""Application service: the one place that turns agent runs into persisted state. Phase 5 events call process_email()."""
from __future__ import annotations

import difflib
import sqlite3
import uuid
from datetime import datetime
from typing import Any

from .domain.models import EmailRecord, HumanDecision
from .graph.runner import AgentRunner, RunResult
from .settings import Settings
from .store.db import AppStore


class ServiceError(Exception):
    status_code = 400


class NotFound(ServiceError):
    status_code = 404


class Conflict(ServiceError):
    status_code = 409


class BadDecision(ServiceError):
    status_code = 422


class Paused(ServiceError):
    status_code = 423


class MailMindService:
    def __init__(self, runner: AgentRunner, store: AppStore, settings: Settings, demo: bool = False) -> None:
        self.runner, self.store, self.settings, self.demo = runner, store, settings, demo
        self.drafts: Any = None  # the DraftStore in use (set by bootstrap); GmailDraftStore adds .sync()

    # ------------------------------------------------------------------ starting runs
    def process_email(self, email: EmailRecord, trigger_type: str = "new_email", source: str = "manual",
                      idempotency_key: str | None = None) -> dict[str, Any]:
        if self.store.is_paused():
            raise Paused("the agent is paused (kill switch is on)")
        key = idempotency_key or f"{email.email_id}:{trigger_type}"
        existing = self.store.get_run_by_idempotency(key)
        if existing:
            return {**self.run_view(existing["thread_id"]), "duplicate": True}

        run_key = email.gmail_thread_id or email.email_id
        thread_id = ""
        for _ in range(3):  # tolerate a concurrent writer taking the same run number
            thread_id = f"{run_key}:{self.store.next_run_n(run_key)}"
            try:
                self.store.create_run(
                    thread_id=thread_id, run_key=run_key, run_n=int(thread_id.rsplit(":", 1)[1]), email_id=email.email_id,
                    gmail_thread_id=email.gmail_thread_id, idempotency_key=key, trigger_type=trigger_type,
                    sender=email.sender, subject=email.subject, received_at=email.received_at, status="running")
                break
            except sqlite3.IntegrityError:
                existing = self.store.get_run_by_idempotency(key)
                if existing:
                    return {**self.run_view(existing["thread_id"]), "duplicate": True}
        else:
            raise Conflict("could not allocate a run id; retry")

        self.store.supersede_open(run_key, thread_id)
        try:
            result = self.runner.start(email, thread_id, trigger_type, source, key)
        except Exception as e:  # noqa: BLE001
            self.store.update_run(thread_id, status="failed", status_reason=f"runner_error: {type(e).__name__}: {str(e)[:200]}")
            raise
        self._sync(result)
        return {**self.run_view(thread_id), "duplicate": False}

    def reprocess(self, email_id: str, trigger_type: str = "new_email") -> dict[str, Any]:
        run = self.store.latest_run_for_email(email_id)
        state = self.runner.state(run["thread_id"]) if run else {}
        if not run or "email" not in state:
            raise NotFound(f"no stored run for email {email_id}")
        email = EmailRecord.model_validate(state["email"])
        return self.process_email(email, trigger_type, "reprocess", f"{email_id}:rerun:{uuid.uuid4().hex[:8]}")

    # ------------------------------------------------------------------ human decisions
    def resume_review(self, review_id: int, decision: HumanDecision) -> dict[str, Any]:
        rev = self.store.get_review(review_id)
        if not rev:
            raise NotFound(f"review {review_id} not found")
        if rev["status"] != "pending":
            raise Conflict(f"review {review_id} is already {rev['status']}")
        payload = rev["payload"]
        if decision.action not in payload["allowed_actions"]:
            raise BadDecision(f"'{decision.action}' is not allowed here; allowed: {payload['allowed_actions']}")
        draft = payload.get("draft")
        if decision.action in ("approve", "edit_approve", "reject") and draft:
            if decision.draft_version is None:
                raise BadDecision("draft_version is required so a stale approval cannot slip through")
            if decision.draft_version != draft["version"]:
                raise Conflict(f"stale decision: you reviewed v{decision.draft_version}, current draft is v{draft['version']}")
        if not self.store.claim_review(review_id):
            raise Conflict(f"review {review_id} is already being handled")
        try:
            result = self.runner.resume(rev["thread_id"], decision)
        except Exception:
            self.store.release_review(review_id)  # nothing was checkpointed; let the human retry
            raise
        self._record_decision(rev, decision)
        self.store.resolve_review(review_id)
        self._sync(result)
        nxt = self.store.open_review(rev["thread_id"])
        return {"review_id": review_id, "run": self.run_view(rev["thread_id"]), "next_review_id": nxt["id"] if nxt else None}

    def _record_decision(self, rev: dict[str, Any], d: HumanDecision) -> None:
        payload = rev["payload"]
        draft = payload.get("draft")
        ratio = None
        if d.action == "edit_approve" and draft:
            ratio = difflib.SequenceMatcher(None, draft["body"], d.edited_body or "").ratio()
        secs = None
        try:
            secs = (datetime.fromisoformat(self.store.now()) - datetime.fromisoformat(rev["created_at"])).total_seconds()
        except ValueError:
            pass
        self.store.add_decision(
            thread_id=rev["thread_id"], review_id=rev["id"], email_id=payload["email"]["email_id"], action=d.action,
            draft_version=d.draft_version, predicted_category=(payload.get("classification") or {}).get("category"),
            new_category=d.new_category, feedback=d.feedback, edited_body=d.edited_body,
            original_draft=draft["body"] if draft else None, edit_ratio=ratio, seconds_to_decide=secs)

    # ------------------------------------------------------------------ persistence of run outcomes
    def _sync(self, result: RunResult) -> None:
        st = result.state
        c = st.get("classification") or {}
        self.store.update_run(
            result.thread_id, status=result.status, status_reason=st.get("status_reason"), category=c.get("category"),
            urgency=c.get("urgency"), needs_human=int(bool(c.get("needs_human"))), revisions=st.get("revisions", 0),
            summary=st.get("summary"), draft_saved_id=st.get("draft_saved_id"), snoozed_until=st.get("snoozed_until"))
        if result.status == "awaiting_human" and result.interrupt:
            self.store.upsert_open_review(result.thread_id, (result.interrupt.get("draft") or {}).get("version", 0), result.interrupt)

    # ------------------------------------------------------------------ views
    def run_view(self, thread_id: str) -> dict[str, Any]:
        run = self.store.get_run(thread_id)
        if not run:
            raise NotFound(f"run {thread_id} not found")
        rev = self.store.open_review(thread_id)
        return {**run, "open_review_id": rev["id"] if rev else None}

    def thread_view(self, thread_id: str) -> dict[str, Any]:
        run = self.run_view(thread_id)
        st = self.runner.state(thread_id)
        keep = ("email", "classification", "summary", "draft", "human_decision", "reviewed", "draft_saved_id", "task_ids",
                "followup_id", "snoozed_until", "revisions", "steps", "tokens_used", "trace", "status", "status_reason")
        return {"run": run, "state": {k: st.get(k) for k in keep}}

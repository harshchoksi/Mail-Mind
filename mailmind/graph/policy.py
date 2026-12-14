"""Deterministic safety rules. These run in CODE before any tool executes; the planner cannot override them."""
from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass
from typing import Any

from ..settings import Settings

SPAMLIKE = {"spam", "promotional"}
MANUAL_DRAFT_CATEGORIES = {"action-required", "informational"}


@dataclass
class PolicyResult:
    kind: str  # ok | deny | escalate
    message: str = ""


OK = PolicyResult("ok")


def _deny(m: str) -> PolicyResult:
    return PolicyResult("deny", "POLICY: " + m)


def _escalate(m: str) -> PolicyResult:
    return PolicyResult("escalate", m)


def draft_block_reason(state: dict[str, Any], settings: Settings) -> str | None:
    c = state.get("classification")
    if not c:
        return "classify the email first"
    flags = state["email"].get("flags", {})
    if c["category"] in SPAMLIKE:
        return f"never reply to {c['category']} mail"
    for flag, label in (("no_reply_sender", "a no-reply sender"), ("is_auto_reply", "an auto-reply"),
                        ("is_mailing_list", "a mailing-list message"), ("is_own_mail", "the user's own message")):
        if flags.get(flag):
            return f"the email is from {label}"
    ttype = state.get("trigger", {}).get("type", "new_email")
    allowed = settings.auto_draft_set if ttype == "new_email" else MANUAL_DRAFT_CATEGORIES
    if c["category"] not in allowed:
        return f"auto-drafting is not enabled for '{c['category']}' (the user can request a draft manually)"
    return None


def draft_wanted(state: dict[str, Any], settings: Settings) -> bool:
    """A draft is required when the classifier says a reply is needed, or when the user explicitly asked for one."""
    c = state.get("classification")
    if not c or draft_block_reason(state, settings) is not None:
        return False
    return bool(c.get("needs_reply")) or state.get("trigger", {}).get("type") == "manual_draft"


def check_preconditions(tool: str, state: dict[str, Any], settings: Settings) -> PolicyResult:
    c = state.get("classification")
    draft = state.get("draft")
    decision = state.get("human_decision")

    if tool == "classify_email":
        return _deny("the email is already classified") if c else OK
    if tool == "get_thread_context":
        return _deny("thread context was already loaded") if state.get("thread_context") is not None else OK

    if not c:
        return _deny("classify_email must run first")

    if tool == "summarize_email":
        if c["category"] in SPAMLIKE:
            return _deny("summaries are skipped for spam and promotional mail")
        return _deny("a summary already exists") if state.get("summary") else OK

    if tool == "draft_reply":
        if draft:
            return _deny("a draft already exists; use revise_draft after a rejection")
        reason = draft_block_reason(state, settings)
        return _deny(reason) if reason else OK

    if tool == "revise_draft":
        if not draft:
            return _deny("there is no draft to revise")
        if not decision or decision.get("action") != "reject":
            return _deny("a draft can only be revised after the human rejected it with feedback")
        if state.get("revisions", 0) >= settings.max_revisions:
            return _escalate("revision_cap")
        return OK

    if tool == "request_human_review":
        if decision:
            return _deny("a human decision is already recorded; act on it instead of asking again")
        if not draft and not c.get("needs_human"):
            return _deny("nothing needs human review (no draft, and the classification is not flagged)")
        return OK

    if tool == "save_draft":
        if not draft:
            return _deny("there is no draft to save")
        if state.get("draft_saved_id"):
            return _deny("the draft is already saved")
        if not decision or decision.get("action") not in ("approve", "edit_approve"):
            return _deny("HARD RULE: a draft can only be saved after explicit human approval")
        if decision.get("draft_version") != draft["version"]:
            return _deny("the recorded approval is for a different draft version")
        return OK

    if tool == "create_task":
        return _deny("no tasks for spam or promotional mail") if c["category"] in SPAMLIKE else OK

    if tool == "schedule_followup":
        if c["category"] != "action-required":
            return _deny("follow-ups are only for action-required mail")
        return _deny("a follow-up is already scheduled") if state.get("followup_id") else OK

    return OK


def terminal_check(state: dict[str, Any], settings: Settings) -> tuple[bool, str]:
    """Is the run in a legal end state? Returns (ok, what is still missing).

    Order matters: finish the summary and draft first so ONE human review can cover both a flagged
    classification and the draft, instead of asking the user twice.
    """
    c = state.get("classification")
    if not c:
        return False, "the email has not been classified (call classify_email)"
    if c["category"] not in SPAMLIKE and not state.get("summary"):
        return False, "the email has not been summarized (call summarize_email)"

    draft = state.get("draft")
    decision = state.get("human_decision") or {}
    action = decision.get("action")
    if action not in ("dismiss", "snooze"):
        if draft is None:
            if draft_wanted(state, settings):
                return False, "a reply draft is required (needs_reply, or the user asked for one) but none exists (call draft_reply)"
        elif not state.get("draft_saved_id"):
            if action is None:
                return False, "the draft has not been reviewed (call request_human_review)"
            if action in ("approve", "edit_approve"):
                return False, "the draft was approved but not saved (call save_draft)"
            if action == "reject":
                return False, "the draft was rejected with feedback (call revise_draft, then request_human_review)"
            return False, "the draft needs a human decision"
    if c.get("needs_human") and not state.get("reviewed"):
        return False, "the classification is flagged needs_human; call request_human_review so the user can confirm it"
    return True, ""


def fingerprint(state: dict[str, Any]) -> str:
    c = state.get("classification") or {}
    d = state.get("draft") or {}
    h = state.get("human_decision") or {}
    parts = [
        c.get("category"), c.get("needs_human"), bool(state.get("summary")), d.get("version"),
        h.get("action"), h.get("draft_version"), state.get("reviewed"), state.get("draft_saved_id"),
        len(state.get("task_ids") or []), state.get("followup_id"), state.get("thread_context") is not None,
        state.get("snoozed_until"), state.get("revisions"),
    ]
    return hashlib.sha1(json.dumps(parts, default=str).encode()).hexdigest()

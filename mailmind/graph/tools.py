"""The planner's action space. Each tool: (ctx, state, args) -> ToolOutcome.

Conventions:
- Tool results returned to the planner are STRUCTURED FACTS ONLY (no email text, no rationale, no human feedback).
- `request_human_review` calls interrupt(); LangGraph re-runs the node from the top on resume, so everything
  before interrupt() must be side-effect free.
- `save_draft` can only run after the policy layer verified explicit human approval, and only creates a draft.
"""
from __future__ import annotations

import json
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from email.utils import parseaddr
from typing import Any, Callable

from pydantic import BaseModel, ConfigDict, Field, ValidationError
from langgraph.types import interrupt

from ..adapters.protocols import DraftStore, DraftToSave, FollowupStore, TaskStore, ThreadProvider
from ..classify.classifier import EmailClassifier, extract_json
from ..domain.models import CATEGORIES, Draft, DraftOut, EmailRecord, HumanDecision, SummaryOut
from ..llm.provider import LLMError, LLMOutputError, StructuredLLM
from ..prompts import load_prompt
from ..settings import Settings
from .policy import SPAMLIKE


class ToolError(Exception):
    """Expected, user-safe tool failure (counts toward the tool_failures guard)."""


@dataclass
class ToolContext:
    classifier: EmailClassifier
    llm: StructuredLLM
    settings: Settings
    drafts: DraftStore
    tasks: TaskStore
    followups: FollowupStore
    threads: ThreadProvider
    clock: Callable[[], datetime] = lambda: datetime.now(timezone.utc)
    learner: Any = None  # optional HintProvider: style guidance for the drafter (never shown to the planner)


@dataclass
class ToolOutcome:
    update: dict[str, Any] = field(default_factory=dict)
    message: str = ""  # what the planner sees: structured facts only
    tokens: int = 0
    error: bool = False  # soft error (not the planner's fault, not counted as a tool failure)


# ---------------------------------------------------------------- argument models
class _Args(BaseModel):
    model_config = ConfigDict(extra="forbid")
    rationale: str = Field(min_length=1, max_length=300, description="One short sentence: why this action now.")


class NoArgs(_Args):
    pass


class FollowupArgs(_Args):
    days: int = Field(ge=1, le=14, description="Check back in this many days (1-14).")


# ---------------------------------------------------------------- helpers
def _email(state: dict[str, Any]) -> EmailRecord:
    return EmailRecord.model_validate(state["email"])


def _wrapped(email: EmailRecord, ctx: ToolContext, extra_inside: str = "") -> str:
    return ctx.classifier.render_email_block(email, extra_inside)


def _structured(ctx: ToolContext, model: str, system: str, user: str, schema: type[BaseModel], name: str):
    """One structured call with one repair retry. Raises ToolError on failure."""
    messages = [{"role": "system", "content": system}, {"role": "user", "content": user}]
    tokens, last = 0, "unknown"
    for _ in range(2):
        try:
            res = ctx.llm.complete(model=model, messages=messages, schema=schema, schema_name=name)
        except LLMOutputError as e:
            last = str(e)
            messages = messages + [{"role": "user", "content": f"Invalid output ({last[:200]}). Return only the JSON object."}]
            continue
        except LLMError as e:
            raise ToolError(f"LLM unavailable: {e}") from e
        tokens += res.tokens_in + res.tokens_out
        try:
            return schema.model_validate(extract_json(res.text)), tokens
        except (ValueError, ValidationError) as e:
            last = str(e)
            messages = messages + [{"role": "assistant", "content": res.text},
                                   {"role": "user", "content": f"Invalid output ({last[:200]}). Return only the JSON object."}]
    raise ToolError(f"{name}: invalid model output after repair ({last[:120]})")


def recipient_first_name(sender: str) -> str:
    name = parseaddr(sender)[0].strip().strip('"')
    return name.split()[0] if name else "there"


def _thread_digest(thread: list[dict[str, Any]] | None) -> str:
    if not thread:
        return ""
    lines = [f"- {m['sender']} ({m['received_at']}): {m['body'][:300]}" for m in thread[-3:]]
    return "Thread context (earlier messages):\n" + "\n".join(lines) + "\n"


# ---------------------------------------------------------------- tools
def get_thread_context(ctx: ToolContext, state: dict[str, Any], args: NoArgs) -> ToolOutcome:
    e = _email(state)
    if not e.gmail_thread_id:
        return ToolOutcome({"thread_context": []}, "No thread id; treated as a standalone email (0 earlier messages).")
    msgs = ctx.threads.get_thread(e.gmail_thread_id, e.email_id)
    stored = [{"sender": m.sender, "received_at": m.received_at, "body": m.body[:600]} for m in msgs[-5:]]
    return ToolOutcome({"thread_context": stored}, f"Loaded {len(stored)} earlier message(s) from the thread.")


def classify_email(ctx: ToolContext, state: dict[str, Any], args: NoArgs) -> ToolOutcome:
    from ..classify.classifier import ClassificationError

    try:
        c = ctx.classifier.classify(_email(state))
    except ClassificationError as e:
        raise ToolError(f"classification failed: {str(e)[:160]}") from e
    msg = (f"category={c.category}; urgency={c.urgency}; needs_reply={str(c.needs_reply).lower()}; "
           f"confidence={c.confidence:.2f}; needs_human={str(c.needs_human).lower()}; "
           f"deadline_found={str(bool(c.deadline)).lower()}")
    return ToolOutcome({"classification": c.model_dump()}, msg, tokens=c.tokens_in + c.tokens_out)


def summarize_email(ctx: ToolContext, state: dict[str, Any], args: NoArgs) -> ToolOutcome:
    out, tokens = _structured(ctx, ctx.settings.summarize_model_name, load_prompt("summarize_v1"),
                              _wrapped(_email(state), ctx), SummaryOut, "email_summary")
    summary = out.summary.strip()
    if not summary:
        raise ToolError("summary was empty")
    return ToolOutcome({"summary": summary}, f"Summary stored ({len(summary)} chars).", tokens)


def _draft_user_message(ctx: ToolContext, state: dict[str, Any], previous: str | None = None, feedback: str | None = None) -> str:
    e = _email(state)
    c = state["classification"]
    head = (
        f"Original email summary: {state.get('summary') or '(none)'}\n"
        f"Recipient first name: {recipient_first_name(e.sender)}\n"
        f"Category: {c['category']}\n"
        f"Sign off with the name: {ctx.settings.user_name}\n\n"
    )
    revise = f"\n\nPrevious draft:\n{previous}\n\nReviewer feedback:\n{feedback}" if previous else ""
    hints = ctx.learner.drafting_hints(e) if ctx.learner else ""
    return head + (hints + "\n\n" if hints else "") + _wrapped(e, ctx, _thread_digest(state.get("thread_context"))) + revise


def draft_reply(ctx: ToolContext, state: dict[str, Any], args: NoArgs) -> ToolOutcome:
    out, tokens = _structured(ctx, ctx.settings.draft_model, load_prompt("draft_v1"),
                              _draft_user_message(ctx, state), DraftOut, "email_draft")
    body = out.body.strip()
    if not body:
        raise ToolError("draft was empty")
    d = Draft(version=1, body=body, model=ctx.settings.draft_model, source="llm")
    return ToolOutcome({"draft": d.model_dump()}, f"Draft v1 created ({len(body)} chars); it has not been reviewed.", tokens)


def revise_draft(ctx: ToolContext, state: dict[str, Any], args: NoArgs) -> ToolOutcome:
    prev, decision = state["draft"], state["human_decision"]
    out, tokens = _structured(ctx, ctx.settings.draft_model, load_prompt("draft_v1"),
                              _draft_user_message(ctx, state, prev["body"], decision.get("feedback") or ""),
                              DraftOut, "email_draft")
    body = out.body.strip()
    if not body:
        raise ToolError("revised draft was empty")
    d = Draft(version=prev["version"] + 1, body=body, model=ctx.settings.draft_model, source="llm")
    return ToolOutcome(
        {"draft": d.model_dump(), "human_decision": None, "revisions": state.get("revisions", 0) + 1},
        f"Draft revised to v{d.version} using the human's feedback; it has not been reviewed.", tokens)


def build_review_payload(state: dict[str, Any], planner_rationale: str, settings: Settings) -> dict[str, Any]:
    e, c, draft = state["email"], state["classification"], state.get("draft")
    risks = []
    if c.get("low_confidence"):
        risks.append("low_confidence")
    if c.get("needs_human"):
        risks.append("flagged_by_classifier")
    if c["category"] == "spam":
        risks.append("possible_phishing_or_scam")
    for k, label in (("is_mailing_list", "mailing_list"), ("is_auto_reply", "auto_reply"), ("no_reply_sender", "no_reply_sender")):
        if e.get("flags", {}).get(k):
            risks.append(label)
    if e.get("attachments"):
        risks.append("has_attachments")
    if c.get("deadline"):
        risks.append(f"deadline: {c['deadline']}")
    actions = ["approve", "reassign_category", "snooze", "dismiss"]
    if draft:
        actions = ["approve", "edit_approve", "reject", "reassign_category", "snooze", "dismiss"]
    return {
        "kind": "review",
        "email": {"email_id": e["email_id"], "sender": e["sender"], "subject": e["subject"],
                  "received_at": e.get("received_at", ""), "body": e["body"][:4000],
                  "attachments": e.get("attachments", [])},
        "classification": c,
        "summary": state.get("summary"),
        "draft": draft,
        "planner_rationale": planner_rationale,
        "risk_flags": risks,
        "allowed_actions": actions,
        "categories": list(CATEGORIES),
        "revisions": state.get("revisions", 0),
        "recent_trace": (state.get("trace") or [])[-8:],
    }


def request_human_review(ctx: ToolContext, state: dict[str, Any], args: _Args) -> ToolOutcome:
    payload = build_review_payload(state, args.rationale, ctx.settings)  # pure
    raw = interrupt(payload)  # <- the run pauses here until the UI resumes it
    try:
        d = HumanDecision.model_validate(raw)
    except ValidationError as e:
        return ToolOutcome({}, f"The human response was invalid ({e.errors()[0]['msg'][:100]}); ask again.", error=True)

    draft = state.get("draft")
    if d.action in ("approve", "edit_approve", "reject") and draft:
        if d.draft_version != draft["version"]:
            return ToolOutcome({}, f"STALE decision: it referenced draft v{d.draft_version}, current is v{draft['version']}. Ask again.", error=True)
    if d.action in ("edit_approve", "reject") and not draft:
        return ToolOutcome({}, f"'{d.action}' needs a draft; none exists. Ask again.", error=True)

    base: dict[str, Any] = {"reviewed": True}
    if d.action == "approve":
        return ToolOutcome({**base, "human_decision": d.model_dump()}, "Human decision: approve.")
    if d.action == "edit_approve":
        nd = Draft(version=draft["version"] + 1, body=d.edited_body.strip(), model=draft["model"], source="human_edit")
        decision = d.model_copy(update={"draft_version": nd.version, "edited_body": None})
        return ToolOutcome({**base, "draft": nd.model_dump(), "human_decision": decision.model_dump()},
                           f"Human decision: edit_approve (draft is now v{nd.version}, human-written).")
    if d.action == "reject":
        return ToolOutcome({**base, "human_decision": d.model_dump()},
                           "Human decision: reject with feedback (feedback is hidden from you; revise_draft applies it).")
    if d.action == "reassign_category":
        c = dict(state["classification"])
        c.update(category=d.new_category, needs_human=False, low_confidence=False, human_override=True)
        update: dict[str, Any] = {**base, "classification": c, "human_decision": None}
        keep_draft = d.new_category not in SPAMLIKE
        if not keep_draft:
            update["draft"] = None
        return ToolOutcome(update, f"Human decision: reassign category to {d.new_category}.")
    if d.action == "snooze":
        return ToolOutcome({**base, "human_decision": d.model_dump(), "snoozed_until": d.snooze_until}, "Human decision: snooze.")
    return ToolOutcome({**base, "human_decision": d.model_dump()}, "Human decision: dismiss.")  # dismiss


def save_draft(ctx: ToolContext, state: dict[str, Any], args: NoArgs) -> ToolOutcome:
    e, draft = _email(state), state["draft"]
    to = parseaddr(e.reply_to or e.sender)[1]  # recipient is derived in code, never chosen by an LLM
    if not to:
        raise ToolError("could not determine a recipient address")
    subject = e.subject if e.subject.lower().startswith("re:") else f"Re: {e.subject}"
    refs = " ".join(x for x in [e.references, e.message_id] if x) or None
    did = ctx.drafts.save(DraftToSave(
        email_id=e.email_id, gmail_thread_id=e.gmail_thread_id, to=to, subject=subject, body=draft["body"],
        in_reply_to=e.message_id, references=refs, draft_version=draft["version"]))
    return ToolOutcome({"draft_saved_id": did}, f"Draft saved as {did} (draft only; nothing was sent).")


def create_task(ctx: ToolContext, state: dict[str, Any], args: NoArgs) -> ToolOutcome:
    e, c = _email(state), state["classification"]
    title = (state.get("summary") or e.subject or "Follow up on email").strip()[:200]
    tid, created = ctx.tasks.add(e.email_id, title, c.get("deadline"))
    ids = list(state.get("task_ids") or [])
    if tid not in ids:
        ids.append(tid)
    return ToolOutcome({"task_ids": ids}, f"Task {tid} {'created' if created else 'already existed'}.")


def schedule_followup(ctx: ToolContext, state: dict[str, Any], args: FollowupArgs) -> ToolOutcome:
    e = _email(state)
    due = (ctx.clock() + timedelta(days=args.days)).date().isoformat()
    key = e.gmail_thread_id or e.email_id
    fid, created = ctx.followups.schedule(key, e.email_id, due, args.rationale)
    return ToolOutcome({"followup_id": fid}, f"Follow-up {fid} {'scheduled' if created else 'already existed'} for {due}.")


# ---------------------------------------------------------------- registry
@dataclass(frozen=True)
class ToolSpec:
    name: str
    description: str
    args_model: type[_Args]
    fn: Callable[[ToolContext, dict[str, Any], Any], ToolOutcome]


TOOL_SPECS = [
    ToolSpec("get_thread_context", "Load earlier messages of this email's thread for the drafting step. Use only when in_thread=yes.", NoArgs, get_thread_context),
    ToolSpec("classify_email", "Classify the email (category, urgency, needs_reply, confidence, needs_human). Always the first step.", NoArgs, classify_email),
    ToolSpec("summarize_email", "Write a 1-2 sentence summary. Not allowed for spam/promotional.", NoArgs, summarize_email),
    ToolSpec("draft_reply", "Draft a reply. Only allowed when the email needs a reply and policy permits it.", NoArgs, draft_reply),
    ToolSpec("revise_draft", "Rewrite the draft applying the human's rejection feedback (hidden from you). Only after a reject.", NoArgs, revise_draft),
    ToolSpec("request_human_review", "Pause and ask the human to review the draft and/or the flagged classification. Required before any draft is saved.", NoArgs, request_human_review),
    ToolSpec("save_draft", "Save the approved draft to the mail provider's Drafts folder. Never sends. Only after human approval.", NoArgs, save_draft),
    ToolSpec("create_task", "Record an action item for this email (title and due date are derived by the system).", NoArgs, create_task),
    ToolSpec("schedule_followup", "Schedule a check-back N days from now if a reply/action is expected. At most once.", FollowupArgs, schedule_followup),
]
TOOLS: dict[str, ToolSpec] = {t.name: t for t in TOOL_SPECS}


def openai_tool_defs() -> list[dict[str, Any]]:
    out = []
    for t in TOOL_SPECS:
        schema = t.args_model.model_json_schema()
        schema.pop("title", None)
        for p in schema.get("properties", {}).values():
            p.pop("title", None)
        out.append({"type": "function", "function": {"name": t.name, "description": t.description, "parameters": schema}})
    return out

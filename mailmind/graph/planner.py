"""Planner = the LLM that picks the next tool. It only ever sees structured facts (quarantined-LLM pattern)."""
from __future__ import annotations

from typing import Any, Protocol

from langchain_core.messages import AIMessage, BaseMessage

from ..llm.provider import LLMError
from ..settings import Settings
from .policy import terminal_check
from .tools import openai_tool_defs


class Planner(Protocol):
    def invoke(self, messages: list[BaseMessage]) -> AIMessage: ...


def build_groq_planner(settings: Settings) -> Planner:
    """ChatGroq with the tool schemas bound. Note: Groq does not allow tool use together with structured outputs,
    which is fine because the planner only uses tools; classification/drafting are separate calls."""
    if not settings.groq_api_key:
        raise LLMError("GROQ_API_KEY is not set (put it in .env)")
    from langchain_groq import ChatGroq

    kwargs: dict[str, Any] = dict(
        model=settings.planner_model, api_key=settings.groq_api_key, temperature=0,
        max_retries=settings.llm_max_retries, timeout=settings.llm_timeout_s,
    )
    if settings.planner_reasoning_effort and settings.planner_model.startswith("openai/gpt-oss"):
        kwargs["reasoning_effort"] = settings.planner_reasoning_effort
    # tool_choice="auto": a plain-text reply (no tool call) is how the planner says "finished".
    return ChatGroq(**kwargs).bind_tools(openai_tool_defs(), tool_choice="auto")


def build_snapshot(state: dict[str, Any], settings: Settings) -> str:
    c = state.get("classification")
    e = state.get("email", {})
    flags = e.get("flags", {})
    draft = state.get("draft")
    d = state.get("human_decision")
    ok, missing = terminal_check(state, settings)

    if c:
        cls = (f"yes: category={c['category']} urgency={c['urgency']} needs_reply={str(c['needs_reply']).lower()} "
               f"confidence={c['confidence']:.2f} needs_human={str(c['needs_human']).lower()} deadline_found={str(bool(c['deadline'])).lower()}")
    else:
        cls = "no"
    if draft is None:
        dr = "none"
    elif state.get("draft_saved_id"):
        dr = f"v{draft['version']} saved"
    elif d and d.get("action") in ("approve", "edit_approve"):
        dr = f"v{draft['version']} approved, not yet saved"
    else:
        dr = f"v{draft['version']} ({draft['source']}), not yet reviewed" if not d else f"v{draft['version']} rejected, needs revision"
    return (
        "STATE SNAPSHOT (system-generated, authoritative)\n"
        f"trigger: {state.get('trigger', {}).get('type', 'unknown')}\n"
        f"in_thread: {'yes' if e.get('gmail_thread_id') else 'no'}; thread_context_loaded: {'yes' if state.get('thread_context') is not None else 'no'}\n"
        f"email_flags: auto_reply={flags.get('is_auto_reply', False)} mailing_list={flags.get('is_mailing_list', False)} "
        f"no_reply_sender={flags.get('no_reply_sender', False)} attachments={len(e.get('attachments', []))}\n"
        f"classified: {cls}\n"
        f"summary: {'yes' if state.get('summary') else 'no'}\n"
        f"draft: {dr}\n"
        f"human_decision: {d['action'] if d else 'none'}; reviewed_by_human: {str(bool(state.get('reviewed'))).lower()}\n"
        f"revisions: {state.get('revisions', 0)}/{settings.max_revisions}; tasks_created: {len(state.get('task_ids') or [])}; "
        f"followup_scheduled: {'yes' if state.get('followup_id') else 'no'}\n"
        f"steps_used: {state.get('steps', 0)}/{settings.max_steps}\n"
        f"Open requirements: {'none - you may finish now' if ok else missing}"
    )

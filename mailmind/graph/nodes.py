"""Nodes of the decision loop:  seed -> agent -> (policy_guard -> tools -> agent)* -> finish_guard -> END."""
from __future__ import annotations

import json
import logging
from typing import Any

from langchain_core.messages import HumanMessage, SystemMessage, ToolMessage
from langgraph.errors import GraphBubbleUp
from langgraph.graph import END
from langgraph.types import Command
from pydantic import ValidationError

from ..classify.classifier import ClassificationError
from ..llm.provider import LLMError, LLMOutputError
from ..prompts import load_prompt
from .planner import Planner, build_snapshot
from .policy import check_preconditions, fingerprint, terminal_check
from .tools import TOOLS, ToolContext, ToolError

log = logging.getLogger("mailmind.graph")


class GraphNodes:
    def __init__(self, ctx: ToolContext, planner: Planner) -> None:
        self.ctx = ctx
        self.planner = planner
        self.s = ctx.settings
        self.system_prompt = load_prompt("planner_v1")

    # ------------------------------------------------------------------ helpers
    def _entry(self, state: dict[str, Any], step: int, tool: str, rationale: str, outcome: str, message: str) -> dict[str, Any]:
        return {"step": step, "tool": tool, "rationale": (rationale or "")[:300], "outcome": outcome,
                "message": (message or "")[:300], "ts": self.ctx.clock().isoformat()}

    @staticmethod
    def _extras(calls: list[dict[str, Any]], text: str) -> list[ToolMessage]:
        return [ToolMessage(content=text, tool_call_id=c["id"]) for c in calls]

    # ------------------------------------------------------------------ nodes
    def seed(self, state: dict[str, Any]) -> dict[str, Any]:
        t, e = state["trigger"], state["email"]
        return {
            "messages": [HumanMessage(content=f"Trigger: {t.get('type')} (source: {t.get('source', 'unknown')}). "
                                              f"Process email {e['email_id']}. The state snapshot in the system prompt is authoritative.")],
            "thread_context": None, "classification": None, "summary": None, "draft": None, "human_decision": None,
            "reviewed": False, "snoozed_until": None, "draft_saved_id": None, "task_ids": [], "followup_id": None,
            "revisions": 0, "steps": 0, "tokens_used": 0, "violations": 0, "tool_failures": 0, "finish_nudges": 0,
            "last_nudge_why": None, "repeat_count": 0, "last_call_sig": None, "last_fingerprint": None,
            "stalled_steps": 0, "last_outcome": None, "status": "running", "status_reason": None,
        }

    def agent(self, state: dict[str, Any]) -> Command:
        system = SystemMessage(content=self.system_prompt + "\n\n" + build_snapshot(state, self.s))
        try:
            ai = self.planner.invoke([system, *state["messages"]])
        except GraphBubbleUp:
            raise
        except Exception as e:  # noqa: BLE001 - planner/provider failure must end the run visibly, not crash the worker
            reason = f"planner_error: {type(e).__name__}: {str(e)[:200]}"
            log.error(reason)
            return Command(goto=END, update={"status": "failed", "status_reason": reason,
                                             "trace": [self._entry(state, state.get("steps", 0), "planner", "", "error", reason)]})
        tokens = (getattr(ai, "usage_metadata", None) or {}).get("total_tokens", 0)
        return Command(goto="policy_guard" if ai.tool_calls else "finish_guard",
                       update={"messages": [ai], "tokens_used": state.get("tokens_used", 0) + tokens})

    def policy_guard(self, state: dict[str, Any]) -> Command:
        ai = state["messages"][-1]
        call, extras = ai.tool_calls[0], ai.tool_calls[1:]
        name, raw = call["name"], call.get("args") or {}
        steps = state.get("steps", 0) + 1
        rationale = str(raw.get("rationale", "")) if isinstance(raw, dict) else ""

        def escalate(reason: str) -> Command:
            msgs = [ToolMessage(content="Not executed: the run is being escalated to the human.", tool_call_id=c["id"]) for c in [call, *extras]]
            return Command(goto="escalate", update={"steps": steps, "status_reason": reason, "messages": msgs,
                                                    "trace": [self._entry(state, steps, name, rationale, "escalated", reason)]})

        if steps > self.s.max_steps:
            return escalate("max_steps")
        if state.get("tokens_used", 0) >= self.s.token_budget:
            return escalate("token_budget")
        if state.get("violations", 0) >= 3:
            return escalate("too_many_policy_violations")
        if state.get("tool_failures", 0) >= 3:
            return escalate("too_many_tool_failures")

        fp = fingerprint(state)
        spec = TOOLS.get(name)
        args = None
        deny_msg = None
        if spec is None:
            deny_msg = f"Unknown tool '{name}'. Available tools: {', '.join(TOOLS)}."
        else:
            try:
                args = spec.args_model.model_validate(raw)
            except ValidationError as e:
                deny_msg = f"Invalid arguments for {name}: {e.errors()[0]['msg']} ({e.errors()[0]['loc']})."

        sig = name + "|" + json.dumps({k: v for k, v in raw.items() if k != "rationale"} if isinstance(raw, dict) else {}, sort_keys=True)
        repeat = state.get("repeat_count", 0)
        retry_after_failure = state.get("last_outcome") in ("error", "soft_error")  # legit retry, not a loop
        if sig == state.get("last_call_sig") and fp == state.get("last_fingerprint") and not retry_after_failure:
            repeat += 1
            if repeat >= 2:
                return escalate("repeated_action")
            deny_msg = deny_msg or "You just made this identical call and nothing changed. Choose a different action."
        else:
            repeat = 0
        stalled = state.get("stalled_steps", 0) + 1 if fp == state.get("last_fingerprint") else 0
        if stalled >= 3:
            return escalate("no_progress")

        track = {"steps": steps, "last_call_sig": sig, "last_fingerprint": fp, "repeat_count": repeat, "stalled_steps": stalled}
        if deny_msg is None:
            pr = check_preconditions(name, state, self.s)
            if pr.kind == "escalate":
                return escalate(pr.message)
            if pr.kind == "deny":
                deny_msg = pr.message
        if deny_msg is not None:
            msgs = [ToolMessage(content=deny_msg, tool_call_id=call["id"]),
                    *self._extras(extras, "Ignored: only one tool call per step is executed.")]
            return Command(goto="agent", update={**track, "last_outcome": "denied", "violations": state.get("violations", 0) + 1, "messages": msgs,
                                                 "trace": [self._entry(state, steps, name, rationale, "denied", deny_msg)]})
        return Command(goto="tools", update=track)

    def tools(self, state: dict[str, Any]) -> dict[str, Any]:
        ai = state["messages"][-1]
        call, extras = ai.tool_calls[0], ai.tool_calls[1:]
        spec = TOOLS[call["name"]]
        args = spec.args_model.model_validate(call["args"])
        update: dict[str, Any] = {}
        failures = state.get("tool_failures", 0)
        tokens, outcome = 0, "ok"
        try:
            out = spec.fn(self.ctx, state, args)
            update, msg, tokens = dict(out.update), out.message, out.tokens
            outcome = "soft_error" if out.error else "ok"
        except GraphBubbleUp:  # interrupt() must propagate to the checkpointer
            raise
        except (ToolError, ClassificationError, LLMError, LLMOutputError, ValidationError) as e:
            msg, outcome, failures = f"Tool failed: {str(e)[:200]}", "error", failures + 1
        except Exception as e:  # noqa: BLE001
            log.exception("unexpected tool error in %s", spec.name)
            msg, outcome, failures = f"Tool failed unexpectedly ({type(e).__name__}).", "error", failures + 1
        update.update({
            "messages": [ToolMessage(content=msg, tool_call_id=call["id"]),
                         *self._extras(extras, "Ignored: only one tool call per step is executed.")],
            "tokens_used": state.get("tokens_used", 0) + tokens,
            "tool_failures": failures,
            "last_outcome": outcome,
            "trace": [self._entry(state, state.get("steps", 0), spec.name, args.rationale, outcome, msg)],
        })
        return update

    def finish_guard(self, state: dict[str, Any]) -> Command:
        steps = state.get("steps", 0) + 1
        ok, why = terminal_check(state, self.s)
        if ok:
            return Command(goto=END, update={"status": "done", "status_reason": None, "steps": steps,
                                             "trace": [self._entry(state, steps, "finish", "", "ok", "legal end state reached")]})
        nudges = state.get("finish_nudges", 0)
        if steps > self.s.max_steps or nudges >= 3 or why == state.get("last_nudge_why"):
            return Command(goto="escalate", update={"steps": steps, "status_reason": f"cannot_finish: {why}",
                                                    "trace": [self._entry(state, steps, "finish", "", "escalated", why)]})
        return Command(goto="agent", update={
            "steps": steps, "finish_nudges": nudges + 1, "last_nudge_why": why,
            "messages": [HumanMessage(content=f"You cannot finish yet: {why}.")],
            "trace": [self._entry(state, steps, "finish", "", "nudged", why)]})

    def escalate(self, state: dict[str, Any]) -> dict[str, Any]:
        reason = state.get("status_reason") or "unknown"
        return {"status": "escalated", "status_reason": reason,
                "trace": [self._entry(state, state.get("steps", 0), "escalate", "", "escalated", reason)]}

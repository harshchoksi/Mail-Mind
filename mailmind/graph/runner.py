"""Thin façade over the compiled graph: start a run, resume after a human decision, inspect state."""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

from langgraph.errors import GraphRecursionError
from langgraph.types import Command

from ..domain.models import EmailRecord, HumanDecision
from ..settings import Settings
from .state import initial_input


@dataclass
class RunResult:
    thread_id: str
    status: str  # awaiting_human | done | escalated | failed
    interrupt: dict[str, Any] | None = None
    state: dict[str, Any] = field(default_factory=dict)


class AgentRunner:
    def __init__(self, graph: Any, settings: Settings) -> None:
        self.graph, self.settings = graph, settings

    def _config(self, thread_id: str) -> dict[str, Any]:
        return {"configurable": {"thread_id": thread_id}, "recursion_limit": self.settings.max_steps * 4 + 20}

    def _result(self, thread_id: str, out: dict[str, Any]) -> RunResult:
        snap = self.graph.get_state(self._config(thread_id))
        values = dict(snap.values)
        intr = out.get("__interrupt__") if isinstance(out, dict) else None
        if intr:
            return RunResult(thread_id, "awaiting_human", intr[0].value, values)
        return RunResult(thread_id, values.get("status", "failed"), None, values)

    def _run(self, thread_id: str, payload: Any) -> RunResult:
        try:
            out = self.graph.invoke(payload, self._config(thread_id))
        except GraphRecursionError:
            values = dict(self.graph.get_state(self._config(thread_id)).values)
            values.update(status="failed", status_reason="graph_recursion_limit")
            return RunResult(thread_id, "failed", None, values)
        return self._result(thread_id, out)

    def start(self, email: EmailRecord, thread_id: str | None = None, trigger_type: str = "new_email",
              source: str = "manual", idempotency_key: str | None = None) -> RunResult:
        tid = thread_id or f"{email.gmail_thread_id or email.email_id}:1"
        return self._run(tid, initial_input(email, trigger_type, source, idempotency_key))

    def resume(self, thread_id: str, decision: HumanDecision | dict[str, Any]) -> RunResult:
        raw = decision.model_dump() if isinstance(decision, HumanDecision) else decision
        return self._run(thread_id, Command(resume=raw))

    def pending(self, thread_id: str) -> dict[str, Any] | None:
        snap = self.graph.get_state(self._config(thread_id))
        for t in snap.tasks:
            if t.interrupts:
                return t.interrupts[0].value
        return None

    def state(self, thread_id: str) -> dict[str, Any]:
        return dict(self.graph.get_state(self._config(thread_id)).values)

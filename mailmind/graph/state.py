from __future__ import annotations

import operator
from typing import Annotated, Any, TypedDict

from langchain_core.messages import AnyMessage
from langgraph.graph.message import add_messages

from ..domain.models import EmailRecord


class AgentState(TypedDict, total=False):
    """Everything is plain dicts/primitives so checkpoints serialize cleanly."""

    messages: Annotated[list[AnyMessage], add_messages]  # planner scratchpad (structured facts only)
    trigger: dict[str, Any]  # {"type": "new_email"|"manual_draft", "source": str, "idempotency_key": str}
    email: dict[str, Any]
    thread_context: list[dict[str, Any]] | None
    classification: dict[str, Any] | None
    summary: str | None
    draft: dict[str, Any] | None
    human_decision: dict[str, Any] | None
    reviewed: bool  # a human has weighed in at least once
    snoozed_until: str | None
    draft_saved_id: str | None
    task_ids: list[str]
    followup_id: str | None
    revisions: int
    # guard counters
    steps: int
    tokens_used: int
    violations: int
    tool_failures: int
    finish_nudges: int
    last_nudge_why: str | None
    repeat_count: int
    last_call_sig: str | None
    last_fingerprint: str | None
    stalled_steps: int
    last_outcome: str | None  # ok | denied | soft_error | error (failed outcomes may be retried)
    trace: Annotated[list[dict[str, Any]], operator.add]
    status: str  # running | done | escalated | failed
    status_reason: str | None


def initial_input(email: EmailRecord, trigger_type: str = "new_email", source: str = "manual",
                  idempotency_key: str | None = None) -> dict[str, Any]:
    return {
        "email": email.model_dump(),
        "trigger": {"type": trigger_type, "source": source, "idempotency_key": idempotency_key or email.email_id},
    }

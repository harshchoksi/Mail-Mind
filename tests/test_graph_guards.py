"""Loop guardrails: step cap, token budget, repeat/no-progress detection, finish guard, failures, persistence."""
import pytest
from langchain_core.messages import AIMessage

from mailmind.graph.nodes import GraphNodes
from mailmind.graph.policy import fingerprint
from mailmind.graph.builder import make_sqlite_checkpointer

from .helpers import RoutingLLM, ScriptedPlanner, make_email, make_env
from .test_graph_flow import APPROVE, C, D, R, S, SAVE, assert_no_dangling_tool_calls, tools_ok

GTC = ("get_thread_context", {})


def test_max_steps_escalates():
    env = make_env([[C], [S], [GTC], [D]], max_steps=3)
    r = env.runner.start(make_email())
    assert r.status == "escalated" and r.state["status_reason"] == "max_steps"
    assert_no_dangling_tool_calls(r.state)


def test_token_budget_escalates():
    env = make_env([[C], [S], [D]], token_budget=150)  # planner burns 100/step
    r = env.runner.start(make_email())
    assert r.status == "escalated" and r.state["status_reason"] == "token_budget"


def test_identical_call_loop_is_denied_then_escalated():
    env = make_env([[C], [GTC], [GTC], [GTC], [GTC]])
    r = env.runner.start(make_email())
    assert r.status == "escalated" and r.state["status_reason"] == "repeated_action"
    assert sum(1 for t in r.state["trace"] if t["outcome"] == "denied") == 2


def test_violation_cap_escalates():
    env = make_env([[C], [("summarize_email", {})], [D], [("save_draft", {})], [("create_task", {})], [("request_human_review", {})], [("revise_draft", {})]],
                   RoutingLLM(category="spam", needs_reply=False, urgency="low"))
    r = env.runner.start(make_email())
    assert r.status == "escalated" and r.state["status_reason"] == "too_many_policy_violations"


def test_no_progress_detector_unit():
    env = make_env([[C]])
    nodes = GraphNodes(env.ctx, env.planner)
    state = {"email": make_email().model_dump(), "trigger": {"type": "new_email"}, "classification": None,
             "messages": [AIMessage(content="", tool_calls=[{"name": "classify_email", "args": {"rationale": "x"}, "id": "1", "type": "tool_call"}])],
             "steps": 1, "tokens_used": 0, "violations": 0, "tool_failures": 0, "stalled_steps": 2}
    state["last_fingerprint"] = fingerprint(state)
    cmd = nodes.policy_guard(state)
    assert cmd.goto == "escalate" and cmd.update["status_reason"] == "no_progress"


def test_finish_guard_nudges_then_recovers():
    env = make_env([[C], "done", [S], "done", [D], [R]])
    r = env.runner.start(make_email())
    assert r.status == "awaiting_human" and r.state["finish_nudges"] == 2
    nudges = [m.content for call in env.planner.seen[-1:] for m in call if getattr(m, "content", "").startswith("You cannot finish yet")]
    assert any("summarize" in n for n in nudges) and any("draft" in n for n in nudges)


def test_finish_guard_escalates_when_planner_keeps_stopping_for_same_reason():
    env = make_env([[C], "done", "done"])
    r = env.runner.start(make_email())
    assert r.status == "escalated" and r.state["status_reason"].startswith("cannot_finish")


def test_tool_failure_can_be_retried_once_then_succeed():
    llm = RoutingLLM(category="spam", needs_reply=False, urgency="low")
    llm.fail_classify = 2  # first classify() call fails both attempts
    env = make_env([[C], [C], "done"], llm)
    r = env.runner.start(make_email())
    assert r.status == "done" and tools_ok(r.state)[:2] == [("classify_email", "error"), ("classify_email", "ok")]


def test_repeated_tool_failures_escalate():
    llm = RoutingLLM()
    llm.fail_classify = 100
    env = make_env([[C], [C], [C], [C]], llm)
    r = env.runner.start(make_email())
    assert r.status == "escalated" and r.state["status_reason"] == "too_many_tool_failures"


def test_run_survives_process_restart_via_sqlite_checkpointer(tmp_path):
    db = str(tmp_path / "cp.sqlite")
    env1 = make_env([[C], [S], [D], [R]], checkpointer=make_sqlite_checkpointer(db))
    r = env1.runner.start(make_email(), thread_id="persist:1")
    assert r.status == "awaiting_human"
    del env1  # "process dies"
    env2 = make_env([[SAVE], "done"], checkpointer=make_sqlite_checkpointer(db))
    assert env2.runner.pending("persist:1")["kind"] == "review"
    r2 = env2.runner.resume("persist:1", APPROVE)
    assert r2.status == "done" and list(env2.ctx.drafts.saved.values())[0][1].draft_version == 1


def test_independent_threads_do_not_share_state():
    env = make_env([[C], [S], [D], [R], [C], [S], [D], [R]])
    a = env.runner.start(make_email(email_id="a"), thread_id="a:1")
    b = env.runner.start(make_email(email_id="b", subject="other"), thread_id="b:1")
    assert a.state["email"]["email_id"] == "a" and b.state["email"]["email_id"] == "b"
    assert env.runner.pending("a:1")["email"]["email_id"] == "a"


def test_save_policy_rejects_stale_or_missing_approval_even_if_upstream_checks_fail():
    """Defense in depth: policy must refuse save_draft by itself (request_human_review normally filters these first)."""
    from mailmind.graph.policy import check_preconditions

    env = make_env([[C]])
    base = {"email": make_email().model_dump(), "trigger": {"type": "new_email"}, "classification": {"category": "action-required", "needs_reply": True},
            "draft": {"version": 2, "body": "b", "model": "m", "source": "llm"}}
    s = env.settings
    assert "different draft version" in check_preconditions("save_draft", {**base, "human_decision": {"action": "approve", "draft_version": 1}}, s).message
    assert "HARD RULE" in check_preconditions("save_draft", {**base, "human_decision": {"action": "reject", "draft_version": 2}}, s).message
    assert "HARD RULE" in check_preconditions("save_draft", {**base, "human_decision": None}, s).message
    assert check_preconditions("save_draft", {**base, "human_decision": {"action": "approve", "draft_version": 2}}, s).kind == "ok"
    assert "already saved" in check_preconditions("save_draft", {**base, "draft_saved_id": "d1", "human_decision": {"action": "approve", "draft_version": 2}}, s).message

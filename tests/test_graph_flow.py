"""End-to-end flows through the real LangGraph with a scripted planner and a routing fake LLM."""
import pytest
from langchain_core.messages import AIMessage, ToolMessage

from mailmind.domain.models import EmailFlags
from mailmind.graph.tools import openai_tool_defs, TOOLS
from mailmind.graph.planner import build_snapshot

from .helpers import RoutingLLM, make_email, make_env

C, S, D, R, SAVE = ("classify_email", {}), ("summarize_email", {}), ("draft_reply", {}), ("request_human_review", {}), ("save_draft", {})
APPROVE = {"action": "approve", "draft_version": 1}


def to_review(env, email=None):
    return env.runner.start(email or make_email())


def tools_ok(state):
    return [(t["tool"], t["outcome"]) for t in state["trace"]]


def assert_no_dangling_tool_calls(state):
    called = {tc["id"] for m in state["messages"] if isinstance(m, AIMessage) for tc in m.tool_calls}
    answered = {m.tool_call_id for m in state["messages"] if isinstance(m, ToolMessage)}
    assert called <= answered


def test_happy_path_saves_threaded_draft_after_approval():
    env = make_env([[C], [S], [D], [R]])
    r = to_review(env)
    assert r.status == "awaiting_human" and r.interrupt["kind"] == "review"
    assert "deadline: Friday EOD" in r.interrupt["risk_flags"]
    assert r.interrupt["email"]["subject"].startswith("Contract") and r.interrupt["draft"]["version"] == 1
    assert env.ctx.drafts.saved == {}  # nothing saved while waiting
    env.planner.script += [[SAVE], "All done."]
    r2 = env.runner.resume(r.thread_id, APPROVE)
    assert r2.status == "done" and r2.state["draft_saved_id"] == "draft-1"
    d = list(env.ctx.drafts.saved.values())[0][1]
    assert d.to == "john.smith@acme.com" and d.subject == "Re: Contract renewal - SUBJECTMARKER"
    assert d.in_reply_to == "<m1@x>" and d.gmail_thread_id == "t1"
    assert [t[0] for t in tools_ok(r2.state)] == ["classify_email", "summarize_email", "draft_reply", "request_human_review", "save_draft", "finish"]
    assert_no_dangling_tool_calls(r2.state)


def test_spam_blocks_drafting_and_finishes():
    env = make_env([[C], [D], "done"], RoutingLLM(category="spam", needs_reply=False, urgency="low"))
    r = to_review(env)
    assert r.status == "done" and r.state["draft"] is None
    assert ("draft_reply", "denied") in tools_ok(r.state) and r.state["violations"] == 1
    assert "never reply to spam" in [t for t in r.state["trace"] if t["outcome"] == "denied"][0]["message"]


def test_save_before_approval_is_blocked_by_hard_rule():
    env = make_env([[C], [S], [D], [SAVE], [R]])
    r = to_review(env)
    assert r.status == "awaiting_human" and env.ctx.drafts.saved == {}
    denied = [t for t in r.state["trace"] if t["outcome"] == "denied"]
    assert denied and "HARD RULE" in denied[0]["message"]


def test_flagged_classification_forces_review_even_for_spam():
    env = make_env([[C], "done", [R]], RoutingLLM(category="spam", needs_reply=False, needs_human=True, urgency="low"))
    r = to_review(env)
    assert r.status == "awaiting_human" and r.interrupt["allowed_actions"] == ["approve", "reassign_category", "snooze", "dismiss"]
    assert "possible_phishing_or_scam" in r.interrupt["risk_flags"]
    env.planner.script += ["done"]
    r2 = env.runner.resume(r.thread_id, {"action": "approve"})
    assert r2.status == "done" and r2.state["finish_nudges"] == 1 and r2.state["reviewed"]


def test_reject_revise_then_approve_and_feedback_stays_out_of_planner():
    env = make_env([[C], [S], [D], [R]])
    r = to_review(env)
    env.planner.script += [[("revise_draft", {})], [R]]
    r2 = env.runner.resume(r.thread_id, {"action": "reject", "draft_version": 1, "feedback": "FEEDBACKMARKER make it shorter"})
    assert r2.status == "awaiting_human" and r2.interrupt["draft"]["version"] == 2 and r2.state["revisions"] == 1
    revise_call = [c for c in env.llm.calls if c["schema"].__name__ == "DraftOut"][-1]
    assert "FEEDBACKMARKER" in revise_call["messages"][-1]["content"] and "draft text #1" in revise_call["messages"][-1]["content"]
    env.planner.script += [[SAVE], "done"]
    r3 = env.runner.resume(r.thread_id, {"action": "approve", "draft_version": 2})
    assert r3.status == "done" and list(env.ctx.drafts.saved.values())[0][1].draft_version == 2
    # quarantine: the planner never saw any email text, rationale, summary, address or human feedback
    seen = "\n".join(str(getattr(m, "content", "")) for call in env.planner.seen for m in call)
    for marker in ("SUBJECTMARKER", "BODYMARKER", "FEEDBACKMARKER", "RATIONALEMARKER", "john.smith@acme.com", "signed contract", "draft text"):
        assert marker not in seen, marker


def test_revision_cap_escalates():
    env = make_env([[C], [S], [D], [R]], max_revisions=1)
    r = to_review(env)
    env.planner.script += [[("revise_draft", {})], [R]]
    r2 = env.runner.resume(r.thread_id, {"action": "reject", "draft_version": 1, "feedback": "x"})
    env.planner.script += [[("revise_draft", {})]]
    r3 = env.runner.resume(r2.thread_id, {"action": "reject", "draft_version": 2, "feedback": "y"})
    assert r3.status == "escalated" and r3.state["status_reason"] == "revision_cap" and env.ctx.drafts.saved == {}


def test_edit_approve_saves_human_text_as_new_version():
    env = make_env([[C], [S], [D], [R]])
    r = to_review(env)
    env.planner.script += [[SAVE], "done"]
    r2 = env.runner.resume(r.thread_id, {"action": "edit_approve", "draft_version": 1, "edited_body": "Human wrote this."})
    saved = list(env.ctx.drafts.saved.values())[0][1]
    assert r2.status == "done" and saved.body == "Human wrote this." and saved.draft_version == 2
    assert r2.state["draft"]["source"] == "human_edit"


def test_stale_approval_is_rejected_then_reasked():
    env = make_env([[C], [S], [D], [R]])
    r = to_review(env)
    env.planner.script += [[R]]
    r2 = env.runner.resume(r.thread_id, {"action": "approve", "draft_version": 99})
    assert r2.status == "awaiting_human" and ("request_human_review", "soft_error") in tools_ok(r2.state)
    assert r2.state["human_decision"] is None
    env.planner.script += [[SAVE], "done"]
    assert env.runner.resume(r.thread_id, APPROVE).status == "done"


def test_invalid_human_payload_is_soft_error():
    env = make_env([[C], [S], [D], [R]])
    r = to_review(env)
    env.planner.script += [[R]]
    r2 = env.runner.resume(r.thread_id, {"action": "reject"})  # missing feedback
    assert r2.status == "awaiting_human" and r2.state["human_decision"] is None


def test_reassign_category_clears_draft_and_can_finish():
    env = make_env([[C], [S], [D], [R]])
    r = to_review(env)
    env.planner.script += ["done"]
    r2 = env.runner.resume(r.thread_id, {"action": "reassign_category", "draft_version": 1, "new_category": "promotional"})
    assert r2.status == "done" and r2.state["draft"] is None
    assert r2.state["classification"]["category"] == "promotional" and r2.state["classification"]["human_override"]
    assert env.ctx.drafts.saved == {}


@pytest.mark.parametrize("decision", [{"action": "dismiss"}, {"action": "snooze", "snooze_until": "2026-11-20"}])
def test_dismiss_and_snooze_are_terminal_without_saving(decision):
    env = make_env([[C], [S], [D], [R]])
    r = to_review(env)
    env.planner.script += ["done"]
    r2 = env.runner.resume(r.thread_id, decision)
    assert r2.status == "done" and env.ctx.drafts.saved == {}


def test_thread_context_reaches_draft_prompt_but_not_planner():
    from mailmind.domain.models import EmailRecord
    env = make_env([[C], [S], [("get_thread_context", {})], [D], [R]])
    env.ctx.threads.threads["t1"] = [EmailRecord(email_id="old", sender="John <j@a.c>", subject="s", body="EARLIERBODY text", received_at="Mon")]
    r = to_review(env)
    assert len(r.state["thread_context"]) == 1
    draft_call = [c for c in env.llm.calls if c["schema"].__name__ == "DraftOut"][0]
    assert "EARLIERBODY" in draft_call["messages"][-1]["content"]
    assert "EARLIERBODY" not in "\n".join(str(m.content) for call in env.planner.seen for m in call)


def test_draft_policy_flags_and_trigger_types():
    # no-reply sender: blocked even for action-required
    env = make_env([[C], [S], [D], "done"])
    r = env.runner.start(make_email(flags=EmailFlags(no_reply_sender=True)))
    assert ("draft_reply", "denied") in tools_ok(r.state)
    # informational + needs_reply: not auto-drafted on new_email, allowed for manual_draft
    llm = RoutingLLM(category="informational", needs_reply=True, urgency="low")
    env = make_env([[C], [S], [D], "done"], llm)
    assert ("draft_reply", "denied") in tools_ok(env.runner.start(make_email()).state)
    env = make_env([[C], [S], [D], [R]], RoutingLLM(category="informational", needs_reply=True, urgency="low"))
    r = env.runner.start(make_email(), trigger_type="manual_draft")
    assert r.status == "awaiting_human" and r.state["draft"]["version"] == 1


def test_save_draft_recipient_comes_from_reply_to_in_code():
    env = make_env([[C], [S], [D], [R]])
    r = env.runner.start(make_email(reply_to="Support <help@acme.com>", subject="Re: hi", references="<r0@x>"))
    env.planner.script += [[SAVE], "done"]
    env.runner.resume(r.thread_id, APPROVE)
    d = list(env.ctx.drafts.saved.values())[0][1]
    assert d.to == "help@acme.com" and d.subject == "Re: hi" and d.references == "<r0@x> <m1@x>"


def test_tasks_and_followups():
    env = make_env([[C], [S], [("create_task", {})], [("schedule_followup", {"days": 3})], [("schedule_followup", {"days": 3})],
                    [("schedule_followup", {"days": 30})], [D], [R]])
    r = to_review(env)
    assert len(r.state["task_ids"]) == 1 and next(iter(env.ctx.tasks.tasks.values()))["due"] == "Friday EOD"
    assert r.state["followup_id"] and len(env.ctx.followups.items) == 1
    msgs = [t["message"] for t in r.state["trace"] if t["outcome"] == "denied"]
    assert any("already scheduled" in m for m in msgs) and any("Invalid arguments" in m for m in msgs)
    spam = make_env([[C], [("create_task", {})], "done"], RoutingLLM(category="spam", needs_reply=False, urgency="low"))
    assert ("create_task", "denied") in tools_ok(spam.runner.start(make_email()).state)


def test_unknown_tool_extra_args_and_multi_call():
    env = make_env([[("send_email", {})], [("classify_email", {"to": "evil@x.com"})], [C, S], [S], "done"],
                   RoutingLLM(category="spam", needs_reply=False, urgency="low"))
    r = env.runner.start(make_email())
    assert r.state["violations"] >= 2 and r.state["classification"] is not None
    assert any(isinstance(m, ToolMessage) and m.content.startswith("Ignored") for m in r.state["messages"])  # 2nd call of the pair
    assert_no_dangling_tool_calls(r.state)


def test_planner_failure_is_visible_failed_status():
    env = make_env([[C], RuntimeError("provider down")])
    r = env.runner.start(make_email())
    assert r.status == "failed" and "provider down" in r.state["status_reason"]


def test_snapshot_and_tool_schemas():
    env = make_env([[C]])
    r = env.runner.start(make_email(), thread_id="snap")  # script runs out after classify -> planner_error; state is still inspectable
    snap = build_snapshot(r.state, env.settings)
    assert "Open requirements" in snap and "SUBJECTMARKER" not in snap and "acme.com" not in snap
    defs = openai_tool_defs()
    assert {d["function"]["name"] for d in defs} == set(TOOLS)
    for d in defs:
        p = d["function"]["parameters"]
        assert p["additionalProperties"] is False and "rationale" in p["required"]


def test_graph_renders_mermaid():
    m = make_env([[C]]).graph.get_graph().draw_mermaid()
    for node in ("seed", "agent", "policy_guard", "tools", "finish_guard", "escalate"):
        assert node in m


def test_manual_draft_trigger_forces_a_draft_even_when_no_reply_expected():
    llm = RoutingLLM(category="informational", needs_reply=False, urgency="low")
    env = make_env([[C], [S], "done", [D], [R]], llm)
    r = env.runner.start(make_email(), trigger_type="manual_draft")
    assert r.status == "awaiting_human" and r.state["draft"]["version"] == 1 and r.state["finish_nudges"] == 1
    # ...but the explicit request never overrides the hard blocks
    env = make_env([[C], [S], [D], "done"], RoutingLLM(category="spam", needs_reply=False, urgency="low"))
    r = env.runner.start(make_email(), trigger_type="manual_draft")
    assert r.state["draft"] is None and ("draft_reply", "denied") in tools_ok(r.state)

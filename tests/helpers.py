from __future__ import annotations

import json
from types import SimpleNamespace
from typing import Any

from langchain_core.messages import AIMessage

from mailmind.adapters.memory import InMemoryDraftStore, InMemoryFollowupStore, InMemoryTaskStore, StaticThreadProvider
from mailmind.classify.classifier import EmailClassifier
from mailmind.domain.models import DraftOut, EmailFlags, EmailRecord, LLMClassification, SummaryOut
from mailmind.graph.builder import build_graph
from mailmind.graph.runner import AgentRunner
from mailmind.graph.tools import ToolContext
from mailmind.llm.provider import LLMResult
from mailmind.settings import Settings


class ScriptedPlanner:
    """Yields scripted AIMessages. Item: [(tool, args), ...] -> tool calls; str -> plain final text; Exception -> raised."""

    def __init__(self, script: list[Any], tokens: int = 100) -> None:
        self.script = list(script)
        self.tokens = tokens
        self.seen: list[list[Any]] = []
        self.n = 0

    def invoke(self, messages):
        self.seen.append(list(messages))
        item = self.script.pop(0)
        if isinstance(item, Exception):
            raise item
        self.n += 1
        usage = {"input_tokens": self.tokens // 2, "output_tokens": self.tokens - self.tokens // 2, "total_tokens": self.tokens}
        if isinstance(item, str):
            return AIMessage(content=item, usage_metadata=usage)
        calls = [{"name": n, "args": ({"rationale": "because"} | a), "id": f"call_{self.n}_{i}", "type": "tool_call"}
                 for i, (n, a) in enumerate(item)]
        return AIMessage(content="", tool_calls=calls, usage_metadata=usage)


class RoutingLLM:
    """Fake StructuredLLM that answers by requested schema; records calls; can inject failures."""

    def __init__(self, category="action-required", needs_reply=True, confidence=0.95, needs_human=False,
                 deadline="Friday EOD", urgency="high") -> None:
        self.cls = dict(rationale="RATIONALEMARKER", category=category, urgency=urgency, needs_reply=needs_reply,
                        deadline=deadline, confidence=confidence, needs_human=needs_human)
        self.calls: list[dict[str, Any]] = []
        self.draft_n = 0
        self.fail_classify = 0

    def complete(self, *, model, messages, schema=None, schema_name="response", temperature=0.0):
        self.calls.append({"model": model, "schema": schema, "messages": messages})
        if schema is LLMClassification:
            if self.fail_classify > 0:
                self.fail_classify -= 1
                return LLMResult(text="garbage", model=model)
            out = self.cls
        elif schema is SummaryOut:
            out = {"summary": "Asks for the signed contract by Friday."}
        elif schema is DraftOut:
            self.draft_n += 1
            out = {"body": f"Hi John, thanks. Will do. (draft text #{self.draft_n}) Best, Me"}
        else:
            raise AssertionError(f"unexpected schema {schema}")
        return LLMResult(text=json.dumps(out), model=model, tokens_in=10, tokens_out=10, latency_s=0.01)


def make_email(**over) -> EmailRecord:
    base = dict(email_id="e1", gmail_thread_id="t1", message_id="<m1@x>", sender="John Smith <john.smith@acme.com>",
                subject="Contract renewal - SUBJECTMARKER", body="Please sign by Friday. BODYMARKER", received_at="Thu")
    base.update(over)
    return EmailRecord(**base)


class Env(SimpleNamespace):
    pass


def make_env(planner_script, llm: RoutingLLM | None = None, checkpointer=None, settings: Settings | None = None, **settings_over):
    from langgraph.checkpoint.memory import InMemorySaver

    s = settings or Settings(**{"groq_api_key": "test", "user_name": "Me", **settings_over}, _env_file=None)
    llm = llm or RoutingLLM()
    ctx = ToolContext(classifier=EmailClassifier(llm, s), llm=llm, settings=s, drafts=InMemoryDraftStore(),
                      tasks=InMemoryTaskStore(), followups=InMemoryFollowupStore(), threads=StaticThreadProvider())
    planner = ScriptedPlanner(planner_script)
    graph = build_graph(ctx, planner, checkpointer or InMemorySaver())
    return Env(ctx=ctx, llm=llm, planner=planner, graph=graph, runner=AgentRunner(graph, s), settings=s)


def make_service(tmp_path, planner=None, llm=None, demo=True, **settings_over):
    from mailmind.bootstrap import build_service

    s = Settings(_env_file=None, **{"groq_api_key": "x", "user_name": "Me", "db_path": str(tmp_path / "app.sqlite"),
                                    "checkpoint_db_path": str(tmp_path / "cp.sqlite"), "cache_db_path": str(tmp_path / "cache.sqlite"), **settings_over})
    return build_service(s, demo=demo, llm=llm, planner=planner)


ACTION_EMAIL = dict(email_id="a1", gmail_thread_id="th-a1", sender="Priya Nair <priya@northwind.io>",
                    subject="Need the report", body="Can you send the Q3 report by tomorrow? Please confirm.", received_at="Mon")
UNSURE_EMAIL = dict(email_id="u1", gmail_thread_id="th-u1", sender="Ana <ana@ourteam.dev>",
                    subject="Notes", body="Here are the notes from today.", received_at="Mon")  # demo: informational, conf 0.6 -> needs_human


class Rec:
    """Notifier that records what would have been sent (optionally failing first)."""

    def __init__(self, fail_times: int = 0) -> None:
        self.sent, self.fail_times = [], fail_times

    def send(self, n) -> None:
        if self.fail_times > 0:
            self.fail_times -= 1
            raise RuntimeError("notifier down")
        self.sent.append(n)


def make_runtime(tmp_path, *, now=None, rec=None, planner=None, llm=None, **settings_over):
    """Service (demo agent) + FakeGmail + Runtime on a controllable clock. Returns an Env."""
    from datetime import datetime, timedelta, timezone

    from mailmind.gmail.fake import FakeGmailApi
    from mailmind.gmail.threads import GmailThreadProvider
    from mailmind.runtime import build_runtime

    t = [now or datetime(2026, 11, 12, 10, 0, tzinfo=timezone.utc)]  # 10:00 UTC: outside default quiet hours
    svc = make_service(tmp_path, planner=planner, llm=llm, **settings_over)
    svc.store._clock = lambda: t[0]  # stamp rows with the fake clock, not the real one
    g = FakeGmailApi()
    rec = rec or Rec()
    rt = build_runtime(svc, svc.settings, g, rec, GmailThreadProvider(g, {g.address}), clock=lambda: t[0])
    return Env(svc=svc, rt=rt, g=g, rec=rec, t=t, ob=rt.outbox, advance=lambda **kw: t.__setitem__(0, t[0] + timedelta(**kw)))

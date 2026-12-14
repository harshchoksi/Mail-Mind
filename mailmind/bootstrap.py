from __future__ import annotations

from .classify.cache import SqliteCache
from .classify.classifier import EmailClassifier
from .graph.builder import build_graph, make_sqlite_checkpointer
from .graph.planner import build_groq_planner
from .graph.runner import AgentRunner
from .graph.tools import ToolContext
from .learning.learner import Learner
from .llm.provider import GroqLLM
from .service import MailMindService
from .settings import Settings, get_settings
from .store.adapters import NullThreadProvider, SqliteDraftStore, SqliteFollowupStore, SqliteTaskStore
from .store.db import AppStore


def demo_settings(s: Settings) -> Settings:
    """Demo data lives in its own files so it can never mix with real data."""
    return s.model_copy(update={"db_path": "data/demo-app.sqlite", "checkpoint_db_path": "data/demo-checkpoints.sqlite",
                                "cache_db_path": "data/demo-cache.sqlite"})


def build_service(settings: Settings | None = None, demo: bool = False, llm=None, planner=None, threads=None, drafts_factory=None) -> MailMindService:
    """llm/planner can be injected (tests). demo=True fills in keyword stand-ins instead of Groq."""
    s = settings or get_settings()
    if demo:
        from .demo import DemoLLM, DemoPlanner

        llm, planner = llm or DemoLLM(), planner or DemoPlanner()
    else:
        llm = llm or GroqLLM(s.groq_api_key, timeout_s=s.llm_timeout_s, max_retries=s.llm_max_retries, reasoning_effort=s.groq_reasoning_effort)
        planner = planner or build_groq_planner(s)
    store = AppStore(s.db_path)
    drafts = drafts_factory(store) if drafts_factory else SqliteDraftStore(store)  # Gmail drafts when connected, else local-only
    learner = Learner(store, s)
    ctx = ToolContext(
        classifier=EmailClassifier(llm, s, cache=SqliteCache(s.cache_db_path), hints=learner), llm=llm, settings=s, learner=learner,
        drafts=drafts, tasks=SqliteTaskStore(store), followups=SqliteFollowupStore(store), threads=threads or NullThreadProvider())
    graph = build_graph(ctx, planner, make_sqlite_checkpointer(s.checkpoint_db_path))
    svc = MailMindService(AgentRunner(graph, s), store, s, demo=demo)
    svc.drafts = drafts
    return svc


def build_app(settings: Settings | None = None, demo: bool = False, need_gmail: bool = False, apply_demo_paths: bool = True):
    """Returns (service, runtime, demo_gmail). Runtime is None unless proactive mode (or demo) is on."""
    from .gmail.threads import GmailThreadProvider
    from .runtime import build_runtime

    s = settings or get_settings()
    s = demo_settings(s) if (demo and apply_demo_paths) else s
    gmail = None
    if demo:
        from .gmail.fake import FakeGmailApi

        gmail = FakeGmailApi()
    elif s.proactive_enabled or need_gmail:
        from .gmail.auth import build_gmail_api

        gmail = build_gmail_api(s)
    threads = GmailThreadProvider(gmail, {gmail.get_profile()["emailAddress"]}) if gmail else None
    drafts_factory = None
    if gmail is not None and s.gmail_drafts_enabled:
        from .gmail.drafts import GmailDraftStore

        drafts_factory = lambda store: GmailDraftStore(gmail, store)  # noqa: E731
    service = build_service(s, demo=demo, threads=threads, drafts_factory=drafts_factory)
    if gmail is None and not s.proactive_enabled:
        return service, None, None
    if not demo and not s.proactive_enabled:  # CLI-only Gmail access: keep the connection, but run no background machinery
        from .runtime import build_runtime as _br

        return service, _br(service, s, gmail, threads=threads, drafts=service.drafts), None
    runtime = build_runtime(service, s, gmail, threads=threads, poll_interval_s=3.0 if demo else None, drafts=service.drafts)
    return service, runtime, (gmail if demo else None)

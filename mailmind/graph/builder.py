from __future__ import annotations

import sqlite3
from pathlib import Path
from typing import Any

from langgraph.checkpoint.sqlite import SqliteSaver
from langgraph.graph import END, START, StateGraph

from .nodes import GraphNodes
from .planner import Planner
from .state import AgentState
from .tools import ToolContext


def make_sqlite_checkpointer(path: str) -> SqliteSaver:
    if path != ":memory:":
        Path(path).parent.mkdir(parents=True, exist_ok=True)
    return SqliteSaver(sqlite3.connect(path, check_same_thread=False))


def build_graph(ctx: ToolContext, planner: Planner, checkpointer: Any):
    n = GraphNodes(ctx, planner)
    g = StateGraph(AgentState)
    g.add_node("seed", n.seed)
    g.add_node("agent", n.agent, destinations=("policy_guard", "finish_guard", END))
    g.add_node("policy_guard", n.policy_guard, destinations=("tools", "agent", "escalate"))
    g.add_node("tools", n.tools)
    g.add_node("finish_guard", n.finish_guard, destinations=("agent", "escalate", END))
    g.add_node("escalate", n.escalate)
    g.add_edge(START, "seed")
    g.add_edge("seed", "agent")
    g.add_edge("tools", "agent")
    g.add_edge("escalate", END)
    return g.compile(checkpointer=checkpointer)

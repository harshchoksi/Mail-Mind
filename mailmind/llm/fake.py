"""Deterministic fakes for tests / offline harness checks. Never use for real accuracy numbers."""
from __future__ import annotations

import json
from typing import Any, Callable

from .provider import LLMResult


class ScriptedLLM:
    """Returns queued responses (dict/str) or raises queued exceptions, recording every call."""

    def __init__(self, script: list[Any]) -> None:
        self.script = list(script)
        self.calls: list[dict[str, Any]] = []

    def complete(self, *, model, messages, schema=None, schema_name="response", temperature=0.0) -> LLMResult:
        self.calls.append({"model": model, "messages": messages, "schema": schema})
        item = self.script.pop(0)
        if isinstance(item, Exception):
            raise item
        text = item if isinstance(item, str) else json.dumps(item)
        return LLMResult(text=text, model=model, latency_s=0.01, tokens_in=10, tokens_out=10)


class FunctionLLM:
    """Delegates to fn(messages) -> dict|str. Handy for oracle/noisy-oracle harness tests."""

    def __init__(self, fn: Callable[[list[dict[str, str]]], Any]) -> None:
        self.fn = fn

    def complete(self, *, model, messages, schema=None, schema_name="response", temperature=0.0) -> LLMResult:
        out = self.fn(messages)
        text = out if isinstance(out, str) else json.dumps(out)
        return LLMResult(text=text, model=model, latency_s=0.01, tokens_in=10, tokens_out=10)

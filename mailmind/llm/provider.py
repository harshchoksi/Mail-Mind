"""Provider-agnostic structured-output LLM interface + Groq implementation."""
from __future__ import annotations

import json
import time
from dataclasses import dataclass
from typing import Any, Protocol

from pydantic import BaseModel

from .strict import strictify

# Models documented (console.groq.com/docs/structured-outputs) as supporting strict:true.
STRICT_SCHEMA_MODELS = frozenset(
    {"openai/gpt-oss-20b", "openai/gpt-oss-120b", "qwen/qwen3.8-27b", "meta-models/muse-spark-open"}
)


class LLMError(Exception):
    """Infrastructure failure (auth, network, quota). Not fixable by re-prompting."""


class LLMOutputError(Exception):
    """The model answered but the output is unusable. A repair re-prompt may fix it."""


@dataclass
class LLMResult:
    text: str
    model: str
    latency_s: float = 0.0
    tokens_in: int = 0
    tokens_out: int = 0


class StructuredLLM(Protocol):
    def complete(
        self,
        *,
        model: str,
        messages: list[dict[str, str]],
        schema: type[BaseModel] | None = None,
        schema_name: str = "response",
        temperature: float = 0.0,
    ) -> LLMResult: ...


class GroqLLM:
    def __init__(
        self,
        api_key: str | None = None,
        *,
        timeout_s: float = 30.0,
        max_retries: int = 2,
        reasoning_effort: str | None = "low",
        strict_models: frozenset[str] = STRICT_SCHEMA_MODELS,
        client: Any = None,
    ) -> None:
        if client is None:
            if not api_key:
                raise LLMError("GROQ_API_KEY is not set (put it in .env)")
            from groq import Groq

            client = Groq(api_key=api_key, timeout=timeout_s, max_retries=max_retries)
        self._client = client
        self._reasoning_effort = reasoning_effort
        self._strict_models = strict_models

    def build_request(
        self,
        model: str,
        messages: list[dict[str, str]],
        schema: type[BaseModel] | None,
        schema_name: str,
        temperature: float,
        *,
        loose: bool = False,
    ) -> dict[str, Any]:
        msgs = [dict(m) for m in messages]
        req: dict[str, Any] = {"model": model, "messages": msgs, "temperature": temperature}
        if schema is None:
            req["response_format"] = {"type": "json_object"}
        elif model in self._strict_models and not loose:
            req["response_format"] = {
                "type": "json_schema",
                "json_schema": {"name": schema_name, "strict": True, "schema": strictify(schema.model_json_schema())},
            }
        else:  # best-effort path for models without schema support: JSON mode + schema in the prompt
            note = "Respond ONLY with a JSON object matching this JSON schema:\n" + json.dumps(
                strictify(schema.model_json_schema())
            )
            if msgs and msgs[0]["role"] == "system":
                msgs[0]["content"] += "\n\n" + note
            else:
                msgs.insert(0, {"role": "system", "content": note})
            req["response_format"] = {"type": "json_object"}
        if self._reasoning_effort and model.startswith("openai/gpt-oss"):
            req["reasoning_effort"] = self._reasoning_effort
        return req

    def complete(
        self,
        *,
        model: str,
        messages: list[dict[str, str]],
        schema: type[BaseModel] | None = None,
        schema_name: str = "response",
        temperature: float = 0.0,
    ) -> LLMResult:
        req = self.build_request(model, messages, schema, schema_name, temperature)
        t0 = time.perf_counter()
        try:
            try:
                resp = self._client.chat.completions.create(**req)
            except Exception as e:  # noqa: BLE001
                # Groq sometimes cannot produce strict-schema JSON ("Failed to generate JSON ... failed_generation").
                # Retry once in plain JSON mode with the schema stated in the prompt; validation happens in our code anyway.
                msg = str(e).lower()
                if schema is not None and getattr(e, "status_code", None) == 400 and ("failed to generate json" in msg or "failed_generation" in msg):
                    resp = self._client.chat.completions.create(
                        **self.build_request(model, messages, schema, schema_name, temperature, loose=True))
                else:
                    raise
        except Exception as e:  # noqa: BLE001
            if getattr(e, "status_code", None) == 400 and ("schema" in str(e).lower() or "failed to generate json" in str(e).lower()):
                raise LLMOutputError(f"provider rejected output against schema: {e}") from e
            raise LLMError(f"{type(e).__name__}: {e}") from e
        latency = time.perf_counter() - t0
        choice = resp.choices[0]
        content = getattr(choice.message, "content", None)
        if not content:
            raise LLMOutputError(f"empty content (finish_reason={getattr(choice, 'finish_reason', None)})")
        usage = getattr(resp, "usage", None)
        return LLMResult(
            text=content,
            model=model,
            latency_s=latency,
            tokens_in=getattr(usage, "prompt_tokens", 0) or 0,
            tokens_out=getattr(usage, "completion_tokens", 0) or 0,
        )




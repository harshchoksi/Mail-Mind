"""Prompt-based LLM email classifier (R1). Replaces the silent-fallback filter_agent."""
from __future__ import annotations

import hashlib
import json
import re
from typing import Any

from pydantic import ValidationError

from ..domain.models import Classification, EmailRecord, LLMClassification
from ..llm.provider import LLMError, LLMOutputError, StructuredLLM
from ..prompts import load_prompt
from ..settings import Settings, get_settings
from .cache import ClassificationCache, NullCache

_TAG = re.compile(r"</?\s*untrusted_email\s*>", re.I)
_FENCE = re.compile(r"^```(?:json)?\s*|\s*```$", re.I)


class ClassificationError(Exception):
    """Classification failed after repair. Callers must surface this; never default a label."""

    def __init__(self, message: str, raw_output: str | None = None) -> None:
        super().__init__(message)
        self.raw_output = raw_output


def _sanitize(text: str) -> str:
    return _TAG.sub("[tag removed]", text or "")


def extract_json(text: str) -> dict[str, Any]:
    s = _FENCE.sub("", text.strip())
    try:
        data = json.loads(s)
    except json.JSONDecodeError:
        start, end = s.find("{"), s.rfind("}")
        if start == -1 or end <= start:
            raise
        data = json.loads(s[start : end + 1])
    if not isinstance(data, dict):
        raise ValueError("top-level JSON value is not an object")
    return data


class EmailClassifier:
    def __init__(
        self,
        llm: StructuredLLM,
        settings: Settings | None = None,
        *,
        cache: ClassificationCache | None = None,
        model: str | None = None,
        prompt_version: str = "classify_v1",
        hints: Any = None,
    ) -> None:
        self.llm = llm
        self.settings = settings or get_settings()
        self.cache = cache or NullCache()
        self.model = model or self.settings.classify_model
        self.prompt_version = prompt_version
        self.hints = hints  # optional HintProvider (learning); None in the eval harness so baselines stay clean
        self._system = load_prompt(prompt_version)

    # ---- prompt construction -------------------------------------------------
    def _body(self, email: EmailRecord) -> str:
        body = _sanitize(email.body)
        limit = self.settings.max_body_chars
        if len(body) > limit:
            return body[:limit] + f"\n[... truncated {len(body) - limit} characters]"
        return body

    def render_email_block(self, email: EmailRecord, extra_inside: str = "") -> str:
        """The sanitized, truncated <untrusted_email> block shared by all LLM tools."""
        f = email.flags
        atts = ", ".join(f"{_sanitize(a.filename)} ({a.mime or 'unknown'})" for a in email.attachments) or "none"
        return (
            "<untrusted_email>\n"
            f"From: {_sanitize(email.sender)}\n"
            f"Subject: {_sanitize(email.subject)}\n"
            f"Received: {_sanitize(email.received_at)}\n"
            f"Attachments: {atts}\n"
            f"Signals: auto_reply={str(f.is_auto_reply).lower()}; mailing_list={str(f.is_mailing_list).lower()}; "
            f"no_reply_sender={str(f.no_reply_sender).lower()}\n"
            f"Body:\n{self._body(email)}\n"
            f"{_sanitize(extra_inside)}"
            "</untrusted_email>"
        )

    def _hints(self, email: EmailRecord) -> str:
        return self.hints.classification_hints(email) if self.hints else ""

    def build_user_message(self, email: EmailRecord) -> str:
        hints = self._hints(email)
        return self.render_email_block(email) + (f"\n\n{hints}" if hints else "") + "\n\nClassify the email above. Output the JSON object only."

    def cache_key(self, email: EmailRecord) -> str:
        parts = [
            self.prompt_version,
            self.model,
            str(self.settings.max_body_chars),
            email.sender,
            email.subject,
            self._body(email),
            email.flags.model_dump_json(),
            json.dumps([a.model_dump() for a in email.attachments], sort_keys=True),
            self._hints(email),  # learning changes the prompt, so it must change the cache key too
        ]
        return hashlib.sha256("\x1f".join(parts).encode("utf-8")).hexdigest()

    # ---- main entrypoint ------------------------------------------------------
    def classify(self, email: EmailRecord) -> Classification:
        key = self.cache_key(email)
        cached = self.cache.get(key)
        if cached:
            try:
                return self._finalize(LLMClassification.model_validate_json(cached), from_cache=True)
            except ValidationError:
                pass  # corrupt/old cache entry: fall through and recompute

        messages: list[dict[str, str]] = [
            {"role": "system", "content": self._system},
            {"role": "user", "content": self.build_user_message(email)},
        ]
        attempts, latency, t_in, t_out = 0, 0.0, 0, 0
        last_err, last_raw = "unknown error", None
        for _ in range(2):  # initial attempt + one repair attempt
            attempts += 1
            try:
                res = self.llm.complete(
                    model=self.model, messages=messages, schema=LLMClassification, schema_name="email_classification"
                )
            except LLMOutputError as e:
                last_err, last_raw = str(e), None
                messages = messages + [{"role": "user", "content": self._repair_note(last_err)}]
                continue
            except LLMError as e:
                raise ClassificationError(f"LLM unavailable: {e}") from e
            latency += res.latency_s
            t_in += res.tokens_in
            t_out += res.tokens_out
            try:
                parsed = LLMClassification.model_validate(extract_json(res.text))
            except (ValueError, ValidationError) as e:  # JSONDecodeError and pydantic errors are ValueErrors
                last_err, last_raw = str(e), res.text
                messages = messages + [
                    {"role": "assistant", "content": res.text},
                    {"role": "user", "content": self._repair_note(last_err)},
                ]
                continue
            self.cache.set(key, parsed.model_dump_json())
            return self._finalize(parsed, attempts=attempts, latency_s=latency, tokens_in=t_in, tokens_out=t_out)
        raise ClassificationError(f"invalid classifier output after repair: {last_err[:300]}", last_raw)

    @staticmethod
    def _repair_note(err: str) -> str:
        return (
            f"Your previous reply was not valid: {err[:400]}\n"
            "Reply again with ONLY a JSON object with the keys rationale, category, urgency, needs_reply, "
            "deadline, confidence, needs_human, using the allowed values."
        )

    def _finalize(
        self,
        out: LLMClassification,
        *,
        from_cache: bool = False,
        attempts: int = 0,
        latency_s: float = 0.0,
        tokens_in: int = 0,
        tokens_out: int = 0,
    ) -> Classification:
        low = out.confidence < self.settings.confidence_threshold
        return Classification(
            category=out.category,
            urgency=out.urgency,
            needs_reply=out.needs_reply,
            deadline=out.deadline,
            confidence=out.confidence,
            rationale=out.rationale,
            low_confidence=low,
            needs_human=out.needs_human or low,
            prompt_version=self.prompt_version,
            model=self.model,
            from_cache=from_cache,
            attempts=attempts,
            latency_s=latency_s,
            tokens_in=tokens_in,
            tokens_out=tokens_out,
        )

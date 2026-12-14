"""Faithful re-creation of the ORIGINAL Mail Mind classifier (agents/filter_agent.py) for before/after comparison.

Behavior preserved on purpose: any exception silently becomes 'informational'.
"""
from __future__ import annotations

import json
import re

from ..domain.models import CATEGORIES, EmailRecord
from ..llm.provider import StructuredLLM

LEGACY_PROMPT = """Classify the following email into exactly one category:
- action-required
- informational
- promotional
- spam

Respond in JSON: {{"category": "...", "reason": "..."}}

Sender: {sender}
Subject: {subject}
Body: {body}"""


def legacy_classify(llm: StructuredLLM, model: str, email: EmailRecord) -> dict:
    fallback = False
    category, reason, res = "informational", "", None
    try:
        res = llm.complete(
            model=model,
            messages=[{"role": "user", "content": LEGACY_PROMPT.format(sender=email.sender, subject=email.subject, body=email.body)}],
            schema=None,
        )
        text = re.sub(r"^```(?:json)?\s*|\s*```$", "", res.text.strip())
        data = json.loads(text)
        category, reason = data["category"], data.get("reason", "")
        if category not in CATEGORIES:
            raise ValueError("unknown category")
    except Exception:  # noqa: BLE001  (original behavior: swallow everything)
        category, reason, fallback = "informational", "", True
    return {
        "pred": {"category": category, "rationale": reason},
        "fallback": fallback,
        "latency_s": getattr(res, "latency_s", 0.0),
        "tokens_in": getattr(res, "tokens_in", 0),
        "tokens_out": getattr(res, "tokens_out", 0),
    }

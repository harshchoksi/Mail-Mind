"""DEMO MODE ONLY: deterministic stand-ins so the API/UI can be tried with no API key.

The keyword 'classifier' below is NOT a model and must never be used for evaluation (the eval harness never imports this).
"""
from __future__ import annotations

import json
import re
import uuid

from langchain_core.messages import AIMessage

from .domain.models import DraftOut, LLMClassification, SummaryOut
from .llm.provider import LLMResult

SPAM = ["lottery", "prince", "bitcoin", "gift card", "verify now", "wire transfer", "bank details", "ignore all previous", "no prescription", "claim your prize", "redelivery fee"]
PROMO = ["% off", " sale", "discount", "webinar", "upgrade", "free trial", "black friday", "pre-approved", "new arrivals", "miles"]
ACTION = ["please", "by friday", "by tomorrow", "deadline", "can you", "could you", "need you", "confirm", "sign", "due ", "asap", "let me know", "need a final"]


def _field(text: str, name: str) -> str:
    m = re.search(rf"^{name}: (.*)$", text, re.M)
    return m.group(1).strip() if m else ""


class DemoLLM:
    def complete(self, *, model, messages, schema=None, schema_name="response", temperature=0.0) -> LLMResult:
        user = messages[-1]["content"] if messages[-1]["role"] == "user" else messages[-2]["content"]
        if schema is LLMClassification:
            out = self._classify(user)
        elif schema is SummaryOut:
            body = user.split("Body:", 1)[-1].split("</untrusted_email>")[0].strip()
            out = {"summary": (re.split(r"(?<=[.!?])\s", body)[0] or "(empty)")[:240]}
        elif schema is DraftOut:
            name = _field(user, "Recipient first name") or "there"
            me = _field(user, "Sign off with the name") or "Me"
            note = "Thanks for the update; I'll get back to you shortly." if "Previous draft:" not in user else \
                "Thanks again. I've shortened this as requested and will follow up shortly."
            out = {"body": f"Hi {name},\n\n{note}\n\nBest,\n{me}"}
        else:
            raise ValueError(f"DemoLLM cannot handle schema {schema}")
        return LLMResult(text=json.dumps(out), model="demo", tokens_in=0, tokens_out=0)

    @staticmethod
    def _classify(user: str) -> dict:
        text = (_field(user, "Subject") + " " + user.split("Body:", 1)[-1]).lower()
        listy = "mailing_list=true" in user
        deadline = re.search(r"by (friday[^.,]*|tomorrow[^.,]*|monday|tuesday|wednesday|thursday|\d{1,2}\s?(?:am|pm)[^.,]*|nov \d+)", text)
        if any(k in text for k in SPAM):
            cat, conf, human = "spam", 0.85, True
        elif listy or any(k in text for k in PROMO):
            cat, conf, human = "promotional", 0.8, False
        elif any(k in text for k in ACTION):
            cat, conf, human = "action-required", 0.85, False
        else:
            cat, conf, human = "informational", 0.6, False  # deliberately unsure: exercises the low-confidence review path
        urgent = bool(re.search(r"tomorrow|today|asap|eod|urgent|friday", text))
        return {"rationale": "Demo keyword heuristic (not an LLM).", "category": cat,
                "urgency": ("high" if urgent else "medium") if cat == "action-required" else "low",
                "needs_reply": cat == "action-required", "deadline": deadline.group(0) if (deadline and cat == "action-required") else None,
                "confidence": conf, "needs_human": human}


class DemoPlanner:
    """Follows the snapshot's 'Open requirements' line like a well-behaved planner would."""

    ORDER = [("classify_email", "classify_email"), ("summarize_email", "summarize_email"), ("draft_reply", "draft_reply"),
             ("revise_draft", "revise_draft"), ("request_human_review", "request_human_review"), ("save_draft", "save_draft")]

    def invoke(self, messages):
        sys = messages[0].content
        req = sys.split("Open requirements:", 1)[-1].strip().splitlines()[0]
        tool = next((t for key, t in self.ORDER if key in req), None)
        if tool is None and "deadline_found=true" in sys and "tasks_created: 0" in sys:
            tool = "create_task"
        if tool is None:
            return AIMessage(content="Done.")
        return AIMessage(content="", tool_calls=[{"name": tool, "args": {"rationale": "following the open requirements"},
                                                  "id": f"demo_{uuid.uuid4().hex[:8]}", "type": "tool_call"}])

"""Turn YOUR decisions into eval data (same JSONL format as mailmind/evals/dataset.jsonl).

Gold category = what you corrected it to (reassign) or confirmed (classification-only approval). urgency / needs_reply gold are
copied from the model's own output and tagged `urgency_unverified`, because you were never asked about them.
REDACT before sharing: this contains real email text.
"""
from __future__ import annotations

from typing import Any

from ..store.db import AppStore
from .feedback import FeedbackStore


def export_feedback(store: AppStore) -> list[dict[str, Any]]:
    fb, rows = FeedbackStore(store), []
    for kind, decisions in (("corrected", fb.corrections(10_000)), ("confirmed", fb.confirmations())):
        for d in decisions:
            p = d["payload"] or {}
            e, c = p.get("email"), p.get("classification")
            if not e or not c:
                continue
            gold = d["new_category"] if kind == "corrected" else d["predicted_category"]
            rows.append({
                "id": f"fb{d['id']}", "sender": e["sender"], "subject": e["subject"], "body": e["body"], "received_at": e.get("received_at", ""),
                "headers": {}, "flags": (e.get("flags") or {}),
                "gold": {"category": gold, "urgency": c.get("urgency", "low"), "needs_reply": bool(c.get("needs_reply", False))},
                "tags": ["from_feedback", kind, "urgency_unverified"]})
    return rows

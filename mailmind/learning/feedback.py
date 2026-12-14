"""Reads what the human has taught the agent (decisions joined with the review they were made on)."""
from __future__ import annotations

import json
from email.utils import parseaddr
from typing import Any

from ..store.db import AppStore


def _sender_addr(sender: str) -> str:
    return (parseaddr(sender or "")[1] or sender or "").lower()


class FeedbackStore:
    def __init__(self, store: AppStore) -> None:
        self.s = store

    def _joined(self, where: str, args: tuple = (), limit: int = 50) -> list[dict[str, Any]]:
        rows = self.s._q(
            "SELECT d.*, r.payload AS payload FROM decisions d LEFT JOIN reviews r ON r.id = d.review_id "
            f"WHERE d.excluded=0 AND {where} ORDER BY d.id DESC LIMIT ?", (*args, limit))
        for r in rows:
            r["payload"] = json.loads(r["payload"]) if r["payload"] else {}
        return rows

    def corrections(self, limit: int, sender: str | None = None) -> list[dict[str, Any]]:
        """Category corrections (reassign_category). Corrections for the same sender come first, then the most recent ones."""
        rows = self._joined("d.action='reassign_category'", limit=200)
        if sender:
            want = _sender_addr(sender)
            rows.sort(key=lambda r: _sender_addr((r["payload"].get("email") or {}).get("sender", "")) != want)  # stable: recency kept within groups
        return rows[:limit]

    def edits(self, limit: int) -> list[dict[str, Any]]:
        return self._joined("d.action='edit_approve' AND d.edited_body IS NOT NULL AND d.original_draft IS NOT NULL", limit=limit)

    def notes(self, limit: int) -> list[dict[str, Any]]:
        """Distinct recent rewrite requests ('make it shorter')."""
        seen, out = set(), []
        for r in self._joined("d.action='reject' AND d.feedback IS NOT NULL AND TRIM(d.feedback)!=''", limit=100):
            key = r["feedback"].strip().lower()
            if key not in seen:
                seen.add(key)
                out.append(r)
            if len(out) >= limit:
                break
        return out

    def confirmations(self, limit: int = 1000) -> list[dict[str, Any]]:
        """Classification-only reviews the human approved: the model's label was confirmed correct."""
        return self._joined("d.action='approve' AND d.original_draft IS NULL", limit=limit)

    def recipient_last_reply(self, addr: str) -> str | None:
        r = self.s._q(
            "SELECT body FROM saved_drafts s WHERE lower(s.to_addr)=? AND NOT EXISTS "
            "(SELECT 1 FROM decisions d WHERE d.email_id=s.email_id AND d.excluded=1) ORDER BY s.created_at DESC LIMIT 1", (addr.lower(),))
        return r[0]["body"] if r else None

    # ---- control
    def forget(self, decision_id: int) -> bool:
        return self.s._x("UPDATE decisions SET excluded=1 WHERE id=?", (decision_id,)) == 1

    def forget_all(self) -> int:
        return self.s._x("UPDATE decisions SET excluded=1 WHERE excluded=0")

    def overview(self, limit: int = 50) -> dict[str, Any]:
        def view(rows: list[dict[str, Any]], kind: str) -> list[dict[str, Any]]:
            out = []
            for r in rows:
                e = (r["payload"] or {}).get("email") or {}
                out.append({"decision_id": r["id"], "kind": kind, "created_at": r["created_at"], "sender": e.get("sender"), "subject": e.get("subject"),
                            "predicted": r["predicted_category"], "corrected_to": r["new_category"], "feedback": r["feedback"],
                            "edit_ratio": r["edit_ratio"]})
            return out
        return {"corrections": view(self.corrections(limit), "correction"), "edits": view(self.edits(limit), "edit"),
                "notes": view(self.notes(limit), "note")}

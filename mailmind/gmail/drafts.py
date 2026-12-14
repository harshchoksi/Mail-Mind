"""Saves approved replies as real Gmail DRAFTS (never sends).

LOCAL FIRST: the human's approved text is written to our database before Gmail is touched, so a Gmail outage or a missing
permission can never lose it. Gmail's drafts.create is not idempotent, so each draft gets a deterministic Message-ID and we look
for an existing draft with that id before creating one (crash recovery without duplicates).
"""
from __future__ import annotations

import base64
import re
from dataclasses import dataclass
from email.message import EmailMessage
from typing import Any, Callable

from ..adapters.protocols import DraftToSave
from ..store.db import AppStore
from .api import GmailApi, GmailPermissionError, GmailTransientError

_CTRL = re.compile(r"[\r\n\x00-\x08\x0b\x0c\x0e-\x1f]+")


def _clean(v: str) -> str:
    """Header values come from email content: strip CR/LF/control chars so nothing can inject extra headers (e.g. Bcc)."""
    return _CTRL.sub(" ", v or "").strip()


def draft_message_id(email_id: str, version: int) -> str:
    safe = re.sub(r"[^A-Za-z0-9._-]", "-", email_id)
    return f"<mailmind-{safe}-v{version}@mailmind.local>"


def build_mime(row: dict[str, Any]) -> EmailMessage:
    msg = EmailMessage()
    msg["To"] = _clean(row["to_addr"])
    msg["Subject"] = _clean(row["subject"] or "")
    if row.get("in_reply_to"):
        msg["In-Reply-To"] = _clean(row["in_reply_to"])
    if row.get("refs"):
        msg["References"] = _clean(row["refs"])
    msg["Message-ID"] = draft_message_id(row["email_id"], row["draft_version"])
    msg["X-MailMind-Key"] = f"{_clean(row['email_id'])}:v{row['draft_version']}"
    msg.set_content(row["body"] or "")
    return msg


@dataclass
class DraftHooks:
    enqueue_sync: Callable[[str], None] | None = None  # schedule a retry (transient failure)
    notify_failure: Callable[[str, str, str], None] | None = None  # (draft_id, subject, error)


class GmailDraftStore:
    def __init__(self, api: GmailApi, store: AppStore, hooks: DraftHooks | None = None) -> None:
        self.api, self.s, self.hooks = api, store, hooks or DraftHooks()

    # DraftStore port ---------------------------------------------------------------
    def save(self, d: DraftToSave) -> str:
        draft_id = f"local-{d.email_id}-v{d.draft_version}"
        self.s._x("INSERT OR IGNORE INTO saved_drafts(draft_id,email_id,draft_version,gmail_thread_id,to_addr,subject,body,in_reply_to,refs,created_at,sync_status) "
                  "VALUES (?,?,?,?,?,?,?,?,?,?, 'pending_sync')",
                  (draft_id, d.email_id, d.draft_version, d.gmail_thread_id, d.to, d.subject, d.body, d.in_reply_to, d.references, self.s.now()))
        self.sync(draft_id)  # never raises: the outcome is recorded on the row (and surfaced in the UI)
        return draft_id

    # sync --------------------------------------------------------------------------
    def get(self, draft_id: str) -> dict[str, Any] | None:
        r = self.s._q("SELECT * FROM saved_drafts WHERE draft_id=?", (draft_id,))
        return r[0] if r else None

    def _mark(self, draft_id: str, status: str, error: str | None = None, gmail_id: str | None = None) -> None:
        self.s._x("UPDATE saved_drafts SET sync_status=?, sync_error=?, gmail_draft_id=COALESCE(?, gmail_draft_id), synced_at=? WHERE draft_id=?",
                  (status, error, gmail_id, self.s.now() if status == "synced" else None, draft_id))

    def sync(self, draft_id: str, schedule_retry: bool = True) -> str:
        """Push one local draft into Gmail. Returns synced | pending_sync | sync_failed. Idempotent."""
        row = self.get(draft_id)
        if not row:
            return "sync_failed"
        if row["sync_status"] == "synced" and row["gmail_draft_id"]:
            return "synced"
        try:
            msgid = draft_message_id(row["email_id"], row["draft_version"])
            gid = self.api.find_draft(msgid)  # crash recovery: it may already exist from an earlier, half-finished attempt
            if not gid:
                raw = base64.urlsafe_b64encode(build_mime(row).as_bytes()).decode()
                gid = self.api.create_draft(raw, row["gmail_thread_id"])["id"]
        except GmailTransientError as e:
            self._mark(draft_id, "pending_sync", f"Gmail unavailable: {e}")
            if schedule_retry and self.hooks.enqueue_sync:
                self.hooks.enqueue_sync(draft_id)
            return "pending_sync"
        except GmailPermissionError as e:
            self._mark(draft_id, "sync_failed", str(e))
            self._notify_failure(row, str(e))
            return "sync_failed"
        except Exception as e:  # noqa: BLE001 - e.g. a malformed message; keep the text, tell the human
            self._mark(draft_id, "sync_failed", f"{type(e).__name__}: {str(e)[:200]}")
            self._notify_failure(row, f"{type(e).__name__}: {e}")
            return "sync_failed"
        self._mark(draft_id, "synced", None, gid)
        return "synced"

    def _notify_failure(self, row: dict[str, Any], error: str) -> None:
        if self.hooks.notify_failure:
            self.hooks.notify_failure(row["draft_id"], row["subject"] or "", error)

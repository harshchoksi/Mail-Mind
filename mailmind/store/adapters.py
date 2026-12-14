"""SQLite implementations of the agent's ports (drafts stay LOCAL until the Gmail adapter lands in Phase 6)."""
from __future__ import annotations

import hashlib

from ..adapters.protocols import DraftToSave
from ..domain.models import EmailRecord
from .db import AppStore


class SqliteDraftStore:
    def __init__(self, store: AppStore) -> None:
        self.s = store

    def save(self, d: DraftToSave) -> str:
        did = f"local-{d.email_id}-v{d.draft_version}"
        self.s._x("INSERT OR IGNORE INTO saved_drafts(draft_id,email_id,draft_version,gmail_thread_id,to_addr,subject,body,in_reply_to,refs,created_at) "
                  "VALUES (?,?,?,?,?,?,?,?,?,?)",
                  (did, d.email_id, d.draft_version, d.gmail_thread_id, d.to, d.subject, d.body, d.in_reply_to, d.references, self.s.now()))
        return did


class SqliteTaskStore:
    def __init__(self, store: AppStore) -> None:
        self.s = store

    def add(self, email_id: str, title: str, due: str | None) -> tuple[str, bool]:
        tid = "task-" + hashlib.sha1(f"{email_id}|{title}".encode()).hexdigest()[:10]
        created = self.s._x("INSERT OR IGNORE INTO tasks(id,email_id,title,due,created_at) VALUES (?,?,?,?,?)",
                            (tid, email_id, title, due, self.s.now())) == 1
        return tid, created


class SqliteFollowupStore:
    def __init__(self, store: AppStore) -> None:
        self.s = store

    def schedule(self, gmail_thread_id: str, email_id: str, due_date: str, reason: str) -> tuple[str, bool]:
        created = self.s._x("INSERT OR IGNORE INTO followups(thread_key,email_id,due_date,reason,created_at) VALUES (?,?,?,?,?)",
                            (gmail_thread_id, email_id, due_date, reason, self.s.now())) == 1
        return f"followup-{gmail_thread_id}", created

    def due(self, today_iso: str) -> list[dict]:
        return self.s._q("SELECT * FROM followups WHERE status='scheduled' AND due_date<=? ORDER BY due_date", (today_iso,))

    def get(self, thread_key: str) -> dict | None:
        r = self.s._q("SELECT * FROM followups WHERE thread_key=?", (thread_key,))
        return r[0] if r else None

    def mark(self, thread_key: str, status: str) -> None:
        self.s._x("UPDATE followups SET status=?, fired_at=? WHERE thread_key=?", (status, self.s.now(), thread_key))


class NullThreadProvider:
    """No mail provider connected yet: every email is treated as standalone."""

    def get_thread(self, gmail_thread_id: str, exclude_email_id: str) -> list[EmailRecord]:
        return []

from __future__ import annotations

import hashlib

from ..domain.models import EmailRecord
from .protocols import DraftToSave


class InMemoryDraftStore:
    def __init__(self) -> None:
        self.saved: dict[tuple[str, int], tuple[str, DraftToSave]] = {}

    def save(self, draft: DraftToSave) -> str:
        key = (draft.email_id, draft.draft_version)
        if key not in self.saved:
            self.saved[key] = (f"draft-{len(self.saved) + 1}", draft)
        return self.saved[key][0]


class InMemoryTaskStore:
    def __init__(self) -> None:
        self.tasks: dict[str, dict] = {}

    def add(self, email_id: str, title: str, due: str | None) -> tuple[str, bool]:
        tid = "task-" + hashlib.sha1(f"{email_id}|{title}".encode()).hexdigest()[:10]
        created = tid not in self.tasks
        self.tasks.setdefault(tid, {"email_id": email_id, "title": title, "due": due})
        return tid, created


class InMemoryFollowupStore:
    def __init__(self) -> None:
        self.items: dict[str, dict] = {}

    def schedule(self, gmail_thread_id: str, email_id: str, due_date: str, reason: str) -> tuple[str, bool]:
        created = gmail_thread_id not in self.items
        self.items.setdefault(gmail_thread_id, {"email_id": email_id, "due": due_date, "reason": reason})
        return f"followup-{gmail_thread_id}", created


class StaticThreadProvider:
    def __init__(self, threads: dict[str, list[EmailRecord]] | None = None) -> None:
        self.threads = threads or {}

    def get_thread(self, gmail_thread_id: str, exclude_email_id: str) -> list[EmailRecord]:
        return [m for m in self.threads.get(gmail_thread_id, []) if m.email_id != exclude_email_id]

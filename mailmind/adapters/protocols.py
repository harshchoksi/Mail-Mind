"""Ports the agent depends on. Real Gmail/SQLite adapters arrive in later phases; in-memory ones live in memory.py."""
from __future__ import annotations

from dataclasses import dataclass
from typing import Protocol

from ..domain.models import EmailRecord


@dataclass
class DraftToSave:
    email_id: str
    gmail_thread_id: str | None
    to: str
    subject: str
    body: str
    in_reply_to: str | None
    references: str | None
    draft_version: int


class DraftStore(Protocol):
    def save(self, draft: DraftToSave) -> str:
        """Create a DRAFT (never send). Must be idempotent on (email_id, draft_version). Returns the draft id."""


class TaskStore(Protocol):
    def add(self, email_id: str, title: str, due: str | None) -> tuple[str, bool]:
        """Returns (task_id, created). Idempotent on (email_id, title)."""


class FollowupStore(Protocol):
    def schedule(self, gmail_thread_id: str, email_id: str, due_date: str, reason: str) -> tuple[str, bool]:
        """Returns (followup_id, created). At most one per thread."""


class ThreadProvider(Protocol):
    def get_thread(self, gmail_thread_id: str, exclude_email_id: str) -> list[EmailRecord]: ...

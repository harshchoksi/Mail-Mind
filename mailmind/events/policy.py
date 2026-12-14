"""Ingest safety rules, applied by the worker before an email reaches the (costly) agent."""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta

from ..domain.models import EmailRecord
from ..settings import Settings
from .outbox import Outbox


@dataclass
class Decision:
    kind: str  # proceed | skip | defer
    reason: str = ""
    until: datetime | None = None


class IngestPolicy:
    """Note what is NOT skipped: mailing lists, no-reply senders and auto-replies are still triaged (cheap, useful).
    Reply-safety for them is enforced where it matters, in the draft policy, so no draft is ever created for them."""

    def __init__(self, outbox: Outbox, settings: Settings) -> None:
        self.ob, self.s = outbox, settings

    def check(self, event: dict, email: EmailRecord) -> Decision:
        now = self.ob.now()
        if email.flags.is_own_mail:
            return Decision("skip", "own_message")  # loop protection: never process mail we sent ourselves
        sender = event.get("sender")
        if sender and self.ob.count_sender_since(sender, now - timedelta(hours=1), event.get("id")) > self.s.sender_rate_limit_per_hour:
            return Decision("skip", "sender_rate_limited")
        if self.ob.count_processed_since("new_email", now - timedelta(hours=1)) >= self.s.max_runs_per_hour:
            return Decision("defer", "hourly_run_budget_reached", now + timedelta(minutes=10))  # defer, never drop
        return Decision("proceed")

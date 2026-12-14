"""Scheduled scans. They only ENQUEUE events (idempotent keys), so firing twice is harmless."""
from __future__ import annotations

from datetime import timedelta

from ..service import MailMindService
from ..settings import Settings
from ..store.adapters import SqliteFollowupStore
from .outbox import Outbox
from .timeutil import local_date_and_hour


class Scans:
    def __init__(self, service: MailMindService, outbox: Outbox, followups: SqliteFollowupStore, settings: Settings) -> None:
        self.svc, self.ob, self.fu, self.s = service, outbox, followups, settings

    def followups_due(self) -> int:
        today, _ = local_date_and_hour(self.ob.now(), self.s.timezone)
        n = 0
        for f in self.fu.due(today):
            n += self.ob.enqueue(f"followup:{f['thread_key']}", "followup_due", "scheduler",
                                 {"thread_key": f["thread_key"], "email_id": f["email_id"]})[1]
        return n

    def stale_reviews(self) -> int:
        today, _ = local_date_and_hour(self.ob.now(), self.s.timezone)
        cutoff = (self.ob.now() - timedelta(hours=self.s.stale_review_hours)).isoformat()
        n = 0
        for r in self.svc.store.list_reviews("pending"):
            if r["created_at"] <= cutoff:  # one nudge per review per day
                n += self.ob.enqueue(f"stale:{r['id']}:{today}", "stale_review", "scheduler", {"review_id": r["id"], "date": today})[1]
        return n

    def daily_digest(self) -> bool:
        """Runs every few minutes; the unique key makes it fire once per local day, and catches up if we were down at the digest hour."""
        today, hour = local_date_and_hour(self.ob.now(), self.s.timezone)
        if hour < self.s.digest_hour:
            return False
        return self.ob.enqueue(f"digest:{today}", "daily_digest", "scheduler", {"date": today})[1]

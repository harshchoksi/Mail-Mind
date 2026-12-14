"""Routes outbox events to behavior. Every handler is idempotent (events can be replayed)."""
from __future__ import annotations

import logging
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any, Callable

from ..adapters.protocols import ThreadProvider
from ..domain.models import EmailRecord
from ..notify.notifier import Notification, Notifier
from ..service import MailMindService, Paused
from ..settings import Settings
from ..store.adapters import SqliteFollowupStore
from .outbox import Outbox
from .policy import IngestPolicy
from .timeutil import local_date_and_hour, quiet_end

log = logging.getLogger("mailmind.handlers")


@dataclass
class Result:
    kind: str = "done"  # done | skip | defer
    reason: str = ""
    until: datetime | None = None


class EventHandlers:
    def __init__(self, service: MailMindService, outbox: Outbox, notifier: Notifier, settings: Settings,
                 followups: SqliteFollowupStore, threads: ThreadProvider | None = None, drafts: Any = None) -> None:
        self.svc, self.ob, self.notifier, self.s, self.fu, self.threads = service, outbox, notifier, settings, followups, threads
        self.drafts = drafts  # GmailDraftStore (has .sync) or None
        self.policy = IngestPolicy(outbox, settings)

    def handle(self, ev: dict[str, Any]) -> Result:
        fn: Callable[[dict[str, Any]], Result] | None = getattr(self, f"_on_{ev['type']}", None)
        if fn is None:
            return Result("skip", f"unknown_event_type:{ev['type']}")
        return fn(ev)

    # ------------------------------------------------------------------ helpers
    def _notify(self, key: str, kind: str, title: str, body: str) -> None:
        """Queue a notification; quiet hours simply hold it back until they end."""
        now = self.ob.now()
        hold = quiet_end(now, self.s.timezone, self.s.quiet_hours)
        self.ob.enqueue(key, "notify", "system", {"kind": kind, "title": title, "body": body, "link": self.s.ui_base_url}, not_before=hold)

    # ------------------------------------------------------------------ new mail
    def _on_new_email(self, ev: dict[str, Any]) -> Result:
        email = EmailRecord.model_validate(ev["payload"]["email"])
        d = self.policy.check(ev, email)
        if d.kind == "skip":
            return Result("skip", d.reason)
        if d.kind == "defer":
            return Result("defer", d.reason, d.until)
        try:
            run = self.svc.process_email(email, "new_email", source=ev["source"], idempotency_key=ev["key"])
        except Paused:
            return Result("defer", "paused", self.ob.now() + timedelta(seconds=60))
        if run.get("open_review_id"):
            flagged = " (needs your confirmation)" if run.get("needs_human") else ""
            self._notify(f"notify:review:{run['open_review_id']}", "review", f"Review needed: {run['subject'][:80]}",
                         f"{run['category']} · urgency {run['urgency']}{flagged}")
        elif run["status"] in ("escalated", "failed"):
            self._notify(f"notify:attention:{run['thread_id']}", "attention", f"Agent needs attention: {run['subject'][:80]}",
                         f"Run {run['status']}: {run.get('status_reason') or 'see trace'}")
        return Result()

    # ------------------------------------------------------------------ follow-ups
    def _user_replied(self, thread_key: str, email_id: str) -> bool:
        if not self.threads:
            return False
        msgs = [m for m in self.threads.get_thread(thread_key, "") if not m.flags.is_draft]  # chronological; an unsent draft is no reply
        idx = next((i for i, m in enumerate(msgs) if m.email_id == email_id), -1)
        return any(m.flags.is_own_mail for m in msgs[idx + 1:])

    def _on_followup_due(self, ev: dict[str, Any]) -> Result:
        key, email_id = ev["payload"]["thread_key"], ev["payload"]["email_id"]
        row = self.fu.get(key)
        if not row or row["status"] != "scheduled":
            return Result("skip", "followup_already_resolved")
        if self._user_replied(key, email_id):  # raising here (Gmail down) -> outbox retries; we never guess
            self.fu.mark(key, "satisfied")
            return Result("done")
        run = self.svc.store.latest_run_for_email(email_id)
        subject = (run or {}).get("subject") or "an earlier email"
        self.fu.mark(key, "fired")
        self._notify(f"notify:followup:{key}", "followup", f"No reply yet: {subject[:80]}", f"You planned to follow up by {row['due_date']}.")
        return Result()

    def _on_stale_review(self, ev: dict[str, Any]) -> Result:
        rev = self.svc.store.get_review(ev["payload"]["review_id"])
        if not rev or rev["status"] != "pending":
            return Result("skip", "no_longer_pending")
        p = rev["payload"]
        self._notify(f"notify:stale:{rev['id']}:{ev['payload']['date']}", "stale_review", f"Still waiting for you: {p['email']['subject'][:80]}",
                     f"Pending since {rev['created_at'][:16]}.")
        return Result()

    # ------------------------------------------------------------------ digest
    def build_digest(self, now: datetime) -> str:
        st = self.svc.store
        pending = st.list_reviews("pending")
        attention = [r for r in st.list_runs(limit=500) if r["status"] in ("escalated", "failed")]
        since = (now - timedelta(hours=24)).isoformat()
        recent = [r for r in st.list_runs(limit=1000) if r["created_at"] >= since]
        cats: dict[str, int] = {}
        for r in recent:
            cats[r["category"] or "unclassified"] = cats.get(r["category"] or "unclassified", 0) + 1
        today = local_date_and_hour(now, self.s.timezone)[0]
        due = self.fu.due(today)
        tasks = st._q("SELECT title, due FROM tasks WHERE created_at>=? ORDER BY created_at DESC LIMIT 10", (since,))
        lines = [f"MailMind digest for {today}", f"- {len(pending)} review(s) waiting for you",
                 f"- {len(attention)} run(s) need attention (escalated/failed)", f"- {len(due)} follow-up(s) due",
                 f"- {len(recent)} email(s) handled in the last 24h" + (": " + ", ".join(f"{n} {c}" for c, n in sorted(cats.items())) if cats else "")]
        if tasks:
            lines.append("- New tasks: " + "; ".join(f"{t['title'][:50]}" + (f" (due: {t['due']})" if t["due"] else "") for t in tasks))
        return "\n".join(lines)

    def _on_daily_digest(self, ev: dict[str, Any]) -> Result:
        date = ev["payload"]["date"]
        text = self.build_digest(self.ob.now())
        self.ob.add_digest(date, text)
        self._notify(f"notify:digest:{date}", "digest", f"Your MailMind digest ({date})", text)
        return Result()

    # ------------------------------------------------------------------ draft sync (retry after a transient Gmail failure)
    def _on_draft_sync(self, ev: dict[str, Any]) -> Result:
        if not self.drafts:
            return Result("skip", "no_gmail_draft_store")
        status = self.drafts.sync(ev["payload"]["draft_id"], schedule_retry=False)  # we ARE the retry; do not enqueue another
        if status == "pending_sync":
            raise RuntimeError("Gmail still unavailable")  # outbox retries with exponential backoff, then parks it as failed
        return Result()  # synced, or sync_failed (the store already notified the user)

    # ------------------------------------------------------------------ delivery
    def _on_notify(self, ev: dict[str, Any]) -> Result:
        hold = quiet_end(self.ob.now(), self.s.timezone, self.s.quiet_hours)
        if hold:  # enqueued before quiet hours began, or the clock moved: still honor them
            return Result("defer", "quiet_hours", hold)
        p = ev["payload"]
        self.ob.record_notification(ev["key"], p["kind"], p["title"], p["body"], p.get("link"))
        self.notifier.send(Notification(p["kind"], p["title"], p["body"], p.get("link")))  # raises -> retry with backoff
        self.ob.mark_notification_sent(ev["key"])
        return Result()

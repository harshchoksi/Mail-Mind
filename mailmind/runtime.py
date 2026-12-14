"""Wires poller + outbox + worker + scheduler around the MailMindService."""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any, Callable

from .events.handlers import EventHandlers
from .events.jobs import Scans
from .events.outbox import Outbox
from .events.scheduler import Job, Scheduler
from .events.worker import EventWorker
from .gmail.api import GmailApi
from .gmail.poller import GmailHistoryPoller
from .notify.notifier import CompositeNotifier, LogNotifier, Notifier, SlackWebhookNotifier
from .service import MailMindService
from .settings import Settings
from .store.adapters import SqliteFollowupStore


@dataclass
class Runtime:
    outbox: Outbox
    poller: GmailHistoryPoller | None
    worker: EventWorker
    scheduler: Scheduler
    handlers: EventHandlers
    gmail: GmailApi | None = None

    def start(self) -> None:
        self.worker.start()
        self.scheduler.start()

    def stop(self) -> None:
        self.scheduler.stop()
        self.worker.stop()

    def poll_now(self) -> dict[str, Any]:
        if not self.poller:
            raise RuntimeError("no Gmail poller configured")
        r = self.poller.poll()
        return r.__dict__

    def status(self) -> dict[str, Any]:
        cur = self.outbox.get_cursor(self.poller.account) if self.poller else None
        return {"worker_running": self.worker.running, "events": self.outbox.counts(), "cursor": cur, "jobs": self.scheduler.status()}


def build_notifier(s: Settings) -> Notifier:
    chans: list[Notifier] = [LogNotifier()]
    if s.slack_webhook_url:
        chans.append(SlackWebhookNotifier(s.slack_webhook_url))
    return CompositeNotifier(*chans)


def build_runtime(service: MailMindService, settings: Settings, gmail: GmailApi | None, notifier: Notifier | None = None,
                  threads: Any = None, clock: Callable[[], datetime] | None = None, poll_interval_s: float | None = None,
                  drafts: Any = None) -> Runtime:
    clock = clock or (lambda: datetime.now(timezone.utc))
    outbox = Outbox(service.store, clock)
    followups = SqliteFollowupStore(service.store)
    handlers = EventHandlers(service, outbox, notifier or build_notifier(settings), settings, followups, threads, drafts)
    if drafts is not None and hasattr(drafts, "hooks"):
        from .gmail.drafts import DraftHooks

        drafts.hooks = DraftHooks(
            enqueue_sync=lambda draft_id: outbox.enqueue(f"draftsync:{draft_id}", "draft_sync", "system", {"draft_id": draft_id}),
            notify_failure=lambda draft_id, subject, error: handlers._notify(
                f"notify:draftfail:{draft_id}", "attention", f"Draft not saved to Gmail: {subject[:70]}",
                f"{error[:200]}. Your approved text is safe locally; fix the problem and press Retry sync in Saved drafts."))
    poller = GmailHistoryPoller(gmail, outbox, settings) if gmail else None
    scans = Scans(service, outbox, followups, settings)
    jobs = [Job("followups_due", settings.followup_scan_interval_s, scans.followups_due),
            Job("stale_reviews", 3600, scans.stale_reviews),
            Job("daily_digest", 300, scans.daily_digest)]
    if poller:
        jobs.insert(0, Job("poll_gmail", poll_interval_s or settings.poll_interval_s, poller.poll))
    return Runtime(outbox, poller, EventWorker(outbox, handlers, settings), Scheduler(jobs, clock), handlers, gmail)

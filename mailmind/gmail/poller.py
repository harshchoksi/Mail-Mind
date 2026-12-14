"""Gmail History-API poller.

Instead of rescanning the inbox, it stores the last historyId and asks Gmail only for changes since then.

Ordering guarantees (the whole point):
  1. fetch changes since the cursor
  2. durably ENQUEUE one event per new message (idempotent key  gmail:<message_id>)
  3. only then advance the cursor
A crash anywhere replays at worst some already-enqueued events, which the unique key collapses. Nothing is lost.
"""
from __future__ import annotations

import logging
from dataclasses import dataclass
from email.utils import parseaddr

from ..events.outbox import Outbox
from ..settings import Settings
from .api import GmailApi, GmailTransientError, HistoryExpired, MessageNotFound
from .parser import parse_message

log = logging.getLogger("mailmind.poller")


@dataclass
class PollResult:
    new_events: int = 0
    scanned: int = 0
    skipped: int = 0
    resynced: bool = False
    bootstrapped: bool = False
    history_id: str | None = None


class GmailHistoryPoller:
    def __init__(self, api: GmailApi, outbox: Outbox, settings: Settings) -> None:
        self.api, self.outbox, self.s = api, outbox, settings
        self.account = settings.gmail_account
        self.own: set[str] = set()

    # ------------------------------------------------------------------ public
    def poll(self) -> PollResult:
        try:
            res = self._poll()
        except Exception as e:  # noqa: BLE001 - record for the UI, then let the scheduler log/continue
            self.outbox.record_poll(self.account, error=f"{type(e).__name__}: {str(e)[:200]}")
            raise
        self.outbox.record_poll(self.account, error=None, new_events=res.new_events, resynced=res.resynced)
        return res

    # ------------------------------------------------------------------ internals
    def _own(self) -> set[str]:
        if not self.own:
            self.own = {self.api.get_profile()["emailAddress"].lower()}
        return self.own

    def _poll(self) -> PollResult:
        cursor = self.outbox.get_cursor(self.account)
        if not cursor or not cursor.get("history_id"):
            return self._bootstrap()
        try:
            ids, latest = self._collect_history(cursor["history_id"])
        except HistoryExpired:
            log.warning("historyId %s expired; running bounded resync", cursor["history_id"])
            return self._resync()
        res = self._enqueue(ids)
        self.outbox.set_cursor(self.account, latest)  # <- strictly AFTER the events are stored
        res.history_id = latest
        return res

    def _collect_history(self, start: str) -> tuple[list[str], str]:
        ids: list[str] = []
        seen: set[str] = set()
        latest, token = start, None
        while True:
            page = self.api.list_history(start, token)
            for rec in page.get("history", []):
                for added in rec.get("messagesAdded", []):  # use messagesAdded, not the duplicate-prone generic 'messages'
                    mid = added["message"]["id"]
                    if mid not in seen:
                        seen.add(mid)
                        ids.append(mid)
            latest = page.get("historyId", latest)
            token = page.get("nextPageToken")
            if not token:
                return ids, latest

    def _enqueue(self, message_ids: list[str], source: str = "gmail_history") -> PollResult:
        res = PollResult()
        own = self._own()
        for mid in message_ids:
            res.scanned += 1
            try:
                raw = self.api.get_message(mid)
            except MessageNotFound:
                res.skipped += 1  # deleted before we could read it
                continue
            labels = set(raw.get("labelIds", []))
            if "INBOX" not in labels or labels & {"SENT", "DRAFT"}:
                res.skipped += 1
                continue
            email = parse_message(raw, own)
            _, created = self.outbox.enqueue(
                f"gmail:{mid}", "new_email", source, {"email": email.model_dump()}, sender=parseaddr(email.sender)[1].lower() or email.sender)
            res.new_events += int(created)
        return res

    def _bootstrap(self) -> PollResult:
        profile = self.api.get_profile()  # capture the cursor BEFORE any listing so nothing slips through the gap
        self.own = {profile["emailAddress"].lower()}
        res = PollResult(bootstrapped=True, history_id=str(profile["historyId"]))
        if self.s.backfill_max:
            ids = list(reversed(self.api.list_messages(self.s.backfill_query, self.s.backfill_max)))  # oldest first
            r = self._enqueue(ids, "gmail_backfill")
            res.new_events, res.scanned, res.skipped = r.new_events, r.scanned, r.skipped
        self.outbox.set_cursor(self.account, res.history_id)
        return res

    def _resync(self) -> PollResult:
        """Cursor expired (Gmail returned 404): triage the recent inbox again. Already-seen messages dedupe by key."""
        profile = self.api.get_profile()  # new cursor is taken BEFORE listing: mail arriving mid-resync is caught next poll
        hid = str(profile["historyId"])
        ids = list(reversed(self.api.list_messages(self.s.resync_query, self.s.resync_limit)))
        res = self._enqueue(ids, "gmail_resync")
        res.resynced, res.history_id = True, hid
        self.outbox.set_cursor(self.account, hid)
        return res

"""Durable event outbox (SQLite). Producers enqueue idempotently by key; workers claim with a lease.

Why durable: the Gmail poller advances its historyId cursor only AFTER events are safely stored here, so a crash
between 'fetched' and 'processed' can never lose mail. Replays are harmless because `key` is UNIQUE.
"""
from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone
from typing import Any, Callable

from ..store.db import AppStore

DDL = """
CREATE TABLE IF NOT EXISTS events (
  id INTEGER PRIMARY KEY AUTOINCREMENT, key TEXT NOT NULL UNIQUE, type TEXT NOT NULL, source TEXT NOT NULL, sender TEXT,
  payload TEXT NOT NULL, status TEXT NOT NULL DEFAULT 'pending', attempts INTEGER NOT NULL DEFAULT 0,
  next_attempt_at TEXT NOT NULL, lease_until TEXT, last_error TEXT, skip_reason TEXT, created_at TEXT NOT NULL, processed_at TEXT);
CREATE INDEX IF NOT EXISTS idx_events_claim ON events(status, next_attempt_at);
CREATE INDEX IF NOT EXISTS idx_events_sender ON events(type, sender, created_at);
CREATE TABLE IF NOT EXISTS poll_cursor (
  account TEXT PRIMARY KEY, history_id TEXT, updated_at TEXT, last_poll_at TEXT, last_error TEXT,
  last_new_events INTEGER NOT NULL DEFAULT 0, last_resync_at TEXT);
CREATE TABLE IF NOT EXISTS notifications (
  id INTEGER PRIMARY KEY AUTOINCREMENT, event_key TEXT NOT NULL UNIQUE, kind TEXT NOT NULL, title TEXT NOT NULL,
  body TEXT, link TEXT, created_at TEXT NOT NULL, sent_at TEXT);
CREATE TABLE IF NOT EXISTS digests (date TEXT PRIMARY KEY, text TEXT NOT NULL, created_at TEXT NOT NULL);
"""


def _iso(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).isoformat(timespec="seconds")


class Outbox:
    def __init__(self, store: AppStore, clock: Callable[[], datetime] | None = None) -> None:
        self.s = store
        self.clock = clock or (lambda: datetime.now(timezone.utc))
        with self.s._lock:
            self.s._conn.executescript(DDL)
            self.s._conn.commit()

    def now(self) -> datetime:
        return self.clock()

    @staticmethod
    def _dec(r: dict[str, Any]) -> dict[str, Any]:
        r = dict(r)
        r["payload"] = json.loads(r["payload"])
        return r

    # ------------------------------------------------------------------ producing
    def enqueue(self, key: str, type: str, source: str, payload: dict[str, Any], *, sender: str | None = None,
                not_before: datetime | None = None) -> tuple[int, bool]:
        """Idempotent on key. Returns (event_id, created)."""
        now = self.now()
        with self.s._lock:
            cur = self.s._conn.execute(
                "INSERT OR IGNORE INTO events(key,type,source,sender,payload,next_attempt_at,created_at) VALUES (?,?,?,?,?,?,?)",
                (key, type, source, sender, json.dumps(payload, default=str), _iso(not_before or now), _iso(now)))
            self.s._conn.commit()
            created = cur.rowcount == 1
            row = self.s._conn.execute("SELECT id FROM events WHERE key=?", (key,)).fetchone()
        return row["id"], created

    # ------------------------------------------------------------------ consuming
    def claim_next(self, lease_s: float = 600, exclude_types: tuple[str, ...] = ()) -> dict[str, Any] | None:
        now = self.now()
        for _ in range(5):  # lose a race a few times before giving up
            ph = ",".join("?" * len(exclude_types))
            where = f" AND type NOT IN ({ph})" if exclude_types else ""
            rows = self.s._q(f"SELECT id FROM events WHERE status='pending' AND next_attempt_at<=?{where} ORDER BY next_attempt_at, id LIMIT 1",
                             (_iso(now), *exclude_types))
            if not rows:
                return None
            eid = rows[0]["id"]
            if self.s._x("UPDATE events SET status='processing', lease_until=? WHERE id=? AND status='pending'",
                         (_iso(now + timedelta(seconds=lease_s)), eid)) == 1:
                return self.get(eid)
        return None

    def reclaim_expired(self) -> int:
        """A worker that died mid-event leaves status='processing'; after the lease expires the event is retried."""
        return self.s._x("UPDATE events SET status='pending', lease_until=NULL, attempts=attempts+1, last_error='lease expired (worker died?)' "
                         "WHERE status='processing' AND lease_until<?", (_iso(self.now()),))

    def complete(self, eid: int) -> None:
        self.s._x("UPDATE events SET status='done', processed_at=?, lease_until=NULL WHERE id=?", (_iso(self.now()), eid))

    def skip(self, eid: int, reason: str) -> None:
        self.s._x("UPDATE events SET status='skipped', skip_reason=?, processed_at=?, lease_until=NULL WHERE id=?", (reason, _iso(self.now()), eid))

    def defer(self, eid: int, until: datetime, reason: str) -> None:
        """Try again later WITHOUT counting an attempt (paused, budget exhausted, quiet hours)."""
        self.s._x("UPDATE events SET status='pending', next_attempt_at=?, last_error=?, lease_until=NULL WHERE id=?", (_iso(until), reason, eid))

    def fail(self, eid: int, error: str, max_attempts: int, base_backoff_s: float = 30.0) -> str:
        """Exponential backoff; after max_attempts the event is parked as 'failed' for a human to retry."""
        ev = self.get(eid)
        attempts = ev["attempts"] + 1
        if attempts >= max_attempts:
            self.s._x("UPDATE events SET status='failed', attempts=?, last_error=?, processed_at=?, lease_until=NULL WHERE id=?",
                      (attempts, error[:500], _iso(self.now()), eid))
            return "failed"
        delay = min(3600.0, base_backoff_s * (2 ** (attempts - 1)))
        self.s._x("UPDATE events SET status='pending', attempts=?, last_error=?, next_attempt_at=?, lease_until=NULL WHERE id=?",
                  (attempts, error[:500], _iso(self.now() + timedelta(seconds=delay)), eid))
        return "pending"

    def retry(self, eid: int) -> bool:
        return self.s._x("UPDATE events SET status='pending', attempts=0, next_attempt_at=?, last_error=NULL WHERE id=? AND status IN ('failed','skipped')",
                         (_iso(self.now()), eid)) == 1

    # ------------------------------------------------------------------ queries
    def get(self, eid: int) -> dict[str, Any] | None:
        r = self.s._q("SELECT * FROM events WHERE id=?", (eid,))
        return self._dec(r[0]) if r else None

    def by_key(self, key: str) -> dict[str, Any] | None:
        r = self.s._q("SELECT * FROM events WHERE key=?", (key,))
        return self._dec(r[0]) if r else None

    def list(self, status: str | None = None, type: str | None = None, limit: int = 200) -> list[dict[str, Any]]:
        q, a = "SELECT * FROM events", []
        conds = [c for c, v in (("status=?", status), ("type=?", type)) if v]
        a = [v for v in (status, type) if v]
        if conds:
            q += " WHERE " + " AND ".join(conds)
        return [self._dec(r) for r in self.s._q(q + " ORDER BY id DESC LIMIT ?", (*a, limit))]

    def counts(self) -> dict[str, int]:
        return {r["status"]: r["n"] for r in self.s._q("SELECT status, COUNT(*) AS n FROM events GROUP BY status")}

    def count_processed_since(self, type: str, since: datetime) -> int:
        return self.s._q("SELECT COUNT(*) AS n FROM events WHERE type=? AND status='done' AND processed_at>=?", (type, _iso(since)))[0]["n"]

    def count_sender_since(self, sender: str, since: datetime, up_to_id: int | None = None) -> int:
        """Non-skipped new_email events from this sender created since `since`, counting only events up to `up_to_id`
        (the one being evaluated). Without the id bound, a burst already sitting in the queue would count against its own head."""
        return self.s._q("SELECT COUNT(*) AS n FROM events WHERE type='new_email' AND sender=? AND status!='skipped' AND created_at>=? AND id<=?",
                         (sender, _iso(since), up_to_id if up_to_id is not None else 2**62))[0]["n"]

    # ------------------------------------------------------------------ poll cursor
    def get_cursor(self, account: str) -> dict[str, Any] | None:
        r = self.s._q("SELECT * FROM poll_cursor WHERE account=?", (account,))
        return r[0] if r else None

    def set_cursor(self, account: str, history_id: str) -> None:
        self.s._x("INSERT INTO poll_cursor(account,history_id,updated_at) VALUES (?,?,?) "
                  "ON CONFLICT(account) DO UPDATE SET history_id=excluded.history_id, updated_at=excluded.updated_at",
                  (account, str(history_id), _iso(self.now())))

    def record_poll(self, account: str, *, error: str | None, new_events: int = 0, resynced: bool = False) -> None:
        self.s._x("INSERT INTO poll_cursor(account,last_poll_at,last_error,last_new_events) VALUES (?,?,?,?) "
                  "ON CONFLICT(account) DO UPDATE SET last_poll_at=excluded.last_poll_at, last_error=excluded.last_error, "
                  "last_new_events=excluded.last_new_events", (account, _iso(self.now()), error, new_events))
        if resynced:
            self.s._x("UPDATE poll_cursor SET last_resync_at=? WHERE account=?", (_iso(self.now()), account))

    # ------------------------------------------------------------------ notifications / digests
    def record_notification(self, event_key: str, kind: str, title: str, body: str, link: str | None) -> None:
        self.s._x("INSERT OR IGNORE INTO notifications(event_key,kind,title,body,link,created_at) VALUES (?,?,?,?,?,?)",
                  (event_key, kind, title, body, link, _iso(self.now())))

    def mark_notification_sent(self, event_key: str) -> None:
        self.s._x("UPDATE notifications SET sent_at=? WHERE event_key=?", (_iso(self.now()), event_key))

    def list_notifications(self, limit: int = 100) -> list[dict[str, Any]]:
        return self.s._q("SELECT * FROM notifications ORDER BY id DESC LIMIT ?", (limit,))

    def add_digest(self, date: str, text: str) -> None:
        self.s._x("INSERT OR IGNORE INTO digests(date,text,created_at) VALUES (?,?,?)", (date, text, _iso(self.now())))

    def list_digests(self, limit: int = 30) -> list[dict[str, Any]]:
        return self.s._q("SELECT * FROM digests ORDER BY date DESC LIMIT ?", (limit,))

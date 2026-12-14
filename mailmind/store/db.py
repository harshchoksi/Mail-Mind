"""SQLite app store: runs index, pending reviews, decision history (labeled feedback), control flags, adapter tables."""
from __future__ import annotations

import json
import sqlite3
import statistics
import threading
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable

SCHEMA = """
CREATE TABLE IF NOT EXISTS runs (
  thread_id TEXT PRIMARY KEY, run_key TEXT NOT NULL, run_n INTEGER NOT NULL, email_id TEXT NOT NULL,
  gmail_thread_id TEXT, idempotency_key TEXT UNIQUE, trigger_type TEXT, sender TEXT, subject TEXT, received_at TEXT,
  status TEXT NOT NULL, status_reason TEXT, category TEXT, urgency TEXT, needs_human INTEGER DEFAULT 0,
  revisions INTEGER DEFAULT 0, summary TEXT, draft_saved_id TEXT, snoozed_until TEXT,
  created_at TEXT NOT NULL, updated_at TEXT NOT NULL);
CREATE INDEX IF NOT EXISTS idx_runs_key ON runs(run_key);
CREATE INDEX IF NOT EXISTS idx_runs_email ON runs(email_id);
CREATE TABLE IF NOT EXISTS reviews (
  id INTEGER PRIMARY KEY AUTOINCREMENT, thread_id TEXT NOT NULL, draft_version INTEGER NOT NULL DEFAULT 0,
  payload TEXT NOT NULL, status TEXT NOT NULL, created_at TEXT NOT NULL, resolved_at TEXT);
CREATE INDEX IF NOT EXISTS idx_reviews_thread ON reviews(thread_id, status);
CREATE TABLE IF NOT EXISTS decisions (
  id INTEGER PRIMARY KEY AUTOINCREMENT, thread_id TEXT NOT NULL, review_id INTEGER NOT NULL, email_id TEXT NOT NULL,
  action TEXT NOT NULL, draft_version INTEGER, predicted_category TEXT, new_category TEXT, feedback TEXT,
  edited_body TEXT, original_draft TEXT, edit_ratio REAL, seconds_to_decide REAL, created_at TEXT NOT NULL,
  excluded INTEGER NOT NULL DEFAULT 0);
CREATE TABLE IF NOT EXISTS control (key TEXT PRIMARY KEY, value TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS saved_drafts (
  draft_id TEXT PRIMARY KEY, email_id TEXT NOT NULL, draft_version INTEGER NOT NULL, gmail_thread_id TEXT,
  to_addr TEXT NOT NULL, subject TEXT, body TEXT, in_reply_to TEXT, refs TEXT, created_at TEXT NOT NULL,
  gmail_draft_id TEXT, sync_status TEXT NOT NULL DEFAULT 'local', sync_error TEXT, synced_at TEXT,
  UNIQUE(email_id, draft_version));
CREATE TABLE IF NOT EXISTS tasks (
  id TEXT PRIMARY KEY, email_id TEXT NOT NULL, title TEXT NOT NULL, due TEXT, created_at TEXT NOT NULL,
  UNIQUE(email_id, title));
CREATE TABLE IF NOT EXISTS followups (
  thread_key TEXT PRIMARY KEY, email_id TEXT NOT NULL, due_date TEXT NOT NULL, reason TEXT, created_at TEXT NOT NULL,
  status TEXT NOT NULL DEFAULT 'scheduled', fired_at TEXT);
"""

OPEN_REVIEW = ("pending", "resuming")


class AppStore:
    def __init__(self, path: str, clock: Callable[[], datetime] | None = None) -> None:
        if path != ":memory:":
            Path(path).parent.mkdir(parents=True, exist_ok=True)
        self._conn = sqlite3.connect(path, check_same_thread=False)
        self._conn.row_factory = sqlite3.Row
        self._lock = threading.RLock()
        self._clock = clock or (lambda: datetime.now(timezone.utc))
        with self._lock:
            if path != ":memory:":
                self._conn.execute("PRAGMA journal_mode=WAL")
            self._conn.executescript(SCHEMA)
            self._ensure_column("followups", "status", "TEXT NOT NULL DEFAULT 'scheduled'")  # Phase 4 -> 5 migration
            self._ensure_column("followups", "fired_at", "TEXT")
            self._ensure_column("decisions", "excluded", "INTEGER NOT NULL DEFAULT 0")  # Phase 5 -> 6 migration
            for col, ddl in (("gmail_draft_id", "TEXT"), ("sync_status", "TEXT NOT NULL DEFAULT 'local'"), ("sync_error", "TEXT"), ("synced_at", "TEXT")):
                self._ensure_column("saved_drafts", col, ddl)  # Phase 5 -> 6 migration
            self._conn.commit()

    def _ensure_column(self, table: str, column: str, ddl: str) -> None:
        cols = {r["name"] for r in self._conn.execute(f"PRAGMA table_info({table})").fetchall()}
        if column not in cols:
            self._conn.execute(f"ALTER TABLE {table} ADD COLUMN {column} {ddl}")

    def now(self) -> str:
        return self._clock().isoformat()

    def _q(self, sql: str, args: tuple = ()) -> list[dict[str, Any]]:
        with self._lock:
            return [dict(r) for r in self._conn.execute(sql, args).fetchall()]

    def _x(self, sql: str, args: tuple = ()) -> int:
        with self._lock:
            cur = self._conn.execute(sql, args)
            self._conn.commit()
            return cur.rowcount

    # ------------------------------------------------------------------ runs
    def next_run_n(self, run_key: str) -> int:
        r = self._q("SELECT COALESCE(MAX(run_n),0)+1 AS n FROM runs WHERE run_key=?", (run_key,))
        return r[0]["n"]

    def get_run_by_idempotency(self, key: str) -> dict[str, Any] | None:
        r = self._q("SELECT * FROM runs WHERE idempotency_key=?", (key,))
        return r[0] if r else None

    def get_run(self, thread_id: str) -> dict[str, Any] | None:
        r = self._q("SELECT * FROM runs WHERE thread_id=?", (thread_id,))
        return r[0] if r else None

    def latest_run_for_email(self, email_id: str) -> dict[str, Any] | None:
        r = self._q("SELECT * FROM runs WHERE email_id=? ORDER BY created_at DESC, run_n DESC LIMIT 1", (email_id,))
        return r[0] if r else None

    def create_run(self, **f: Any) -> None:
        ts = self.now()
        cols = {**f, "created_at": ts, "updated_at": ts}
        self._x(f"INSERT INTO runs({','.join(cols)}) VALUES ({','.join('?' * len(cols))})", tuple(cols.values()))

    def update_run(self, thread_id: str, **f: Any) -> None:
        if not f:
            return
        f["updated_at"] = self.now()
        self._x(f"UPDATE runs SET {','.join(k + '=?' for k in f)} WHERE thread_id=?", (*f.values(), thread_id))

    def list_runs(self, status: str | None = None, limit: int = 200) -> list[dict[str, Any]]:
        if status:
            return self._q("SELECT * FROM runs WHERE status=? ORDER BY updated_at DESC LIMIT ?", (status, limit))
        return self._q("SELECT * FROM runs ORDER BY updated_at DESC LIMIT ?", (limit,))

    def supersede_open(self, run_key: str, keep_thread_id: str) -> list[str]:
        """A newer run for the same mail thread replaces older runs that are still waiting on a human."""
        old = self._q("SELECT thread_id FROM runs WHERE run_key=? AND thread_id!=? AND status='awaiting_human'", (run_key, keep_thread_id))
        for r in old:
            self.update_run(r["thread_id"], status="superseded", status_reason="a newer run replaced this one")
            self._x("UPDATE reviews SET status='superseded', resolved_at=? WHERE thread_id=? AND status IN ('pending','resuming')",
                    (self.now(), r["thread_id"]))
        return [r["thread_id"] for r in old]

    # ------------------------------------------------------------------ reviews
    def open_review(self, thread_id: str) -> dict[str, Any] | None:
        r = self._q("SELECT * FROM reviews WHERE thread_id=? AND status IN ('pending','resuming') ORDER BY id DESC LIMIT 1", (thread_id,))
        return self._decode(r[0]) if r else None

    def upsert_open_review(self, thread_id: str, draft_version: int, payload: dict[str, Any]) -> int:
        """At most one open review per thread; a repeated report of the same interrupt refreshes it instead of duplicating."""
        with self._lock:
            cur = self.open_review(thread_id)
            blob = json.dumps(payload, default=str)
            if cur:
                self._conn.execute("UPDATE reviews SET payload=?, draft_version=? WHERE id=?", (blob, draft_version, cur["id"]))
                self._conn.commit()
                return cur["id"]
            c = self._conn.execute("INSERT INTO reviews(thread_id, draft_version, payload, status, created_at) VALUES (?,?,?,?,?)",
                                   (thread_id, draft_version, blob, "pending", self.now()))
            self._conn.commit()
            return c.lastrowid

    @staticmethod
    def _decode(r: dict[str, Any]) -> dict[str, Any]:
        r = dict(r)
        r["payload"] = json.loads(r["payload"])
        return r

    def get_review(self, review_id: int) -> dict[str, Any] | None:
        r = self._q("SELECT * FROM reviews WHERE id=?", (review_id,))
        return self._decode(r[0]) if r else None

    def list_reviews(self, status: str | None = "pending", limit: int = 200) -> list[dict[str, Any]]:
        rows = (self._q("SELECT * FROM reviews WHERE status=? ORDER BY id DESC LIMIT ?", (status, limit)) if status
                else self._q("SELECT * FROM reviews ORDER BY id DESC LIMIT ?", (limit,)))
        return [self._decode(r) for r in rows]

    def claim_review(self, review_id: int) -> bool:
        """Atomic pending -> resuming. Exactly one caller wins; this is the double-click / double-resume guard."""
        return self._x("UPDATE reviews SET status='resuming' WHERE id=? AND status='pending'", (review_id,)) == 1

    def release_review(self, review_id: int) -> None:
        self._x("UPDATE reviews SET status='pending' WHERE id=? AND status='resuming'", (review_id,))

    def resolve_review(self, review_id: int) -> None:
        self._x("UPDATE reviews SET status='resolved', resolved_at=? WHERE id=?", (self.now(), review_id))

    # ------------------------------------------------------------------ decisions
    def add_decision(self, **f: Any) -> int:
        cols = {**f, "created_at": self.now()}
        with self._lock:
            c = self._conn.execute(f"INSERT INTO decisions({','.join(cols)}) VALUES ({','.join('?' * len(cols))})", tuple(cols.values()))
            self._conn.commit()
            return c.lastrowid

    def list_decisions(self, limit: int = 200) -> list[dict[str, Any]]:
        return self._q("SELECT * FROM decisions ORDER BY id DESC LIMIT ?", (limit,))

    # ------------------------------------------------------------------ control flags
    def get_flag(self, key: str) -> bool:
        r = self._q("SELECT value FROM control WHERE key=?", (key,))
        return bool(r) and r[0]["value"] == "1"

    def set_flag(self, key: str, value: bool) -> None:
        self._x("INSERT OR REPLACE INTO control(key,value) VALUES (?,?)", (key, "1" if value else "0"))

    def is_paused(self) -> bool:
        return self.get_flag("paused")

    def set_paused(self, paused: bool) -> None:
        self.set_flag("paused", paused)

    # ------------------------------------------------------------------ analytics
    def analytics(self) -> dict[str, Any]:
        runs = self._q("SELECT status, category, needs_human, revisions FROM runs")
        decs = self._q("SELECT * FROM decisions")
        by = lambda rows, k: {key: sum(1 for r in rows if r[k] == key) for key in sorted({r[k] for r in rows if r[k] is not None})}  # noqa: E731
        draft_decs = [d for d in decs if d["action"] in ("approve", "edit_approve", "reject") and d["original_draft"] is not None]
        approved = [d for d in draft_decs if d["action"] in ("approve", "edit_approve")]
        edited = [d for d in draft_decs if d["action"] == "edit_approve"]
        ratios = [d["edit_ratio"] for d in edited if d["edit_ratio"] is not None]
        secs = [d["seconds_to_decide"] for d in decs if d["seconds_to_decide"] is not None]
        corrections: dict[str, dict[str, int]] = {}
        for d in decs:
            if d["predicted_category"]:
                c = corrections.setdefault(d["predicted_category"], {"reviewed": 0, "reassigned": 0})
                c["reviewed"] += 1
                c["reassigned"] += d["action"] == "reassign_category"
        n_runs = len(runs)
        return {
            "runs_total": n_runs,
            "runs_by_status": by(runs, "status"),
            "runs_by_category": by(runs, "category"),
            "needs_human_rate": (sum(1 for r in runs if r["needs_human"]) / n_runs) if n_runs else None,
            "avg_revisions": (sum(r["revisions"] or 0 for r in runs) / n_runs) if n_runs else None,
            "decisions_total": len(decs),
            "decisions_by_action": by(decs, "action"),
            "draft_approval_rate": (len(approved) / len(draft_decs)) if draft_decs else None,
            "draft_edit_rate": (len(edited) / len(approved)) if approved else None,
            "avg_edit_change": (1 - sum(ratios) / len(ratios)) if ratios else None,  # 0 = untouched, 1 = fully rewritten
            "median_seconds_to_decide": statistics.median(secs) if secs else None,
            "classifier_corrections": {k: {**v, "correction_rate": v["reassigned"] / v["reviewed"]} for k, v in corrections.items()},
        }

    # ------------------------------------------------------------------ adapter tables
    def saved_drafts(self, limit: int = 100) -> list[dict[str, Any]]:
        return self._q("SELECT * FROM saved_drafts ORDER BY created_at DESC LIMIT ?", (limit,))

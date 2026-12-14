from __future__ import annotations

import logging
import threading
from typing import Any

from ..settings import Settings
from .handlers import EventHandlers
from .outbox import Outbox

log = logging.getLogger("mailmind.worker")


class EventWorker:
    def __init__(self, outbox: Outbox, handlers: EventHandlers, settings: Settings, idle_sleep_s: float = 1.0) -> None:
        self.ob, self.h, self.s, self.idle = outbox, handlers, settings, idle_sleep_s
        self._stop = threading.Event()
        self._threads: list[threading.Thread] = []

    def _exclude(self) -> tuple[str, ...]:
        # kill switch: while paused, never start new agent runs (notifications/follow-ups may still flow)
        return ("new_email",) if self.h.svc.store.is_paused() else ()

    def run_once(self, max_events: int = 100) -> dict[str, int]:
        """Process everything currently claimable. Returns counts by outcome (used directly by tests and by the loop)."""
        self.ob.reclaim_expired()
        out = {"done": 0, "skipped": 0, "deferred": 0, "retry": 0, "failed": 0}
        for _ in range(max_events):
            ev = self.ob.claim_next(self.s.event_lease_s, self._exclude())
            if ev is None:
                break
            try:
                res = self.h.handle(ev)
            except Exception as e:  # noqa: BLE001 - one bad event must never kill the worker
                log.exception("event %s (%s) failed", ev["id"], ev["type"])
                new = self.ob.fail(ev["id"], f"{type(e).__name__}: {e}", self.s.max_event_attempts)
                out["failed" if new == "failed" else "retry"] += 1
                continue
            if res.kind == "skip":
                self.ob.skip(ev["id"], res.reason)
                out["skipped"] += 1
            elif res.kind == "defer":
                self.ob.defer(ev["id"], res.until, res.reason)
                out["deferred"] += 1
            else:
                self.ob.complete(ev["id"])
                out["done"] += 1
        return out

    def _loop(self) -> None:
        while not self._stop.is_set():
            try:
                n = sum(self.run_once().values())
            except Exception:  # noqa: BLE001
                log.exception("worker loop error")
                n = 0
            if n == 0:
                self._stop.wait(self.idle)

    def start(self) -> None:
        self._stop.clear()
        for i in range(self.s.worker_concurrency):
            t = threading.Thread(target=self._loop, name=f"mailmind-worker-{i}", daemon=True)
            t.start()
            self._threads.append(t)

    def stop(self) -> None:
        self._stop.set()
        for t in self._threads:
            t.join(timeout=5)
        self._threads.clear()

    @property
    def running(self) -> bool:
        return any(t.is_alive() for t in self._threads)

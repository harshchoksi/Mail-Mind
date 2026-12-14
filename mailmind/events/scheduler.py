from __future__ import annotations

import logging
import threading
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import Any, Callable

log = logging.getLogger("mailmind.scheduler")


@dataclass
class Job:
    name: str
    interval_s: float
    fn: Callable[[], Any]
    next_run: datetime | None = None
    last_run: datetime | None = None
    last_error: str | None = None
    runs: int = 0


class Scheduler:
    """Tiny interval scheduler with an injectable clock. A failing job is recorded and retried next interval;
    it never stops the loop or the other jobs. (Chosen over APScheduler for determinism in tests and zero extra deps.)"""

    def __init__(self, jobs: list[Job], clock: Callable[[], datetime], tick_s: float = 1.0) -> None:
        self.jobs, self.clock, self.tick_s = jobs, clock, tick_s
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None

    def tick(self) -> list[str]:
        now, ran = self.clock(), []
        for j in self.jobs:
            if j.next_run is not None and now < j.next_run:
                continue
            j.next_run = now + timedelta(seconds=j.interval_s)  # schedule first: a crash can't cause a hot loop
            j.last_run, j.runs = now, j.runs + 1
            try:
                j.fn()
                j.last_error = None
            except Exception as e:  # noqa: BLE001
                j.last_error = f"{type(e).__name__}: {str(e)[:200]}"
                log.warning("job %s failed: %s", j.name, j.last_error)
            ran.append(j.name)
        return ran

    def start(self) -> None:
        self._stop.clear()

        def loop() -> None:
            while not self._stop.is_set():
                self.tick()
                self._stop.wait(self.tick_s)

        self._thread = threading.Thread(target=loop, name="mailmind-scheduler", daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()
        if self._thread:
            self._thread.join(timeout=5)

    def status(self) -> list[dict[str, Any]]:
        return [{"name": j.name, "interval_s": j.interval_s, "runs": j.runs, "last_run": j.last_run.isoformat() if j.last_run else None,
                 "last_error": j.last_error} for j in self.jobs]

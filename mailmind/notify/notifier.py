from __future__ import annotations

import logging
from dataclasses import dataclass
from typing import Any, Protocol

log = logging.getLogger("mailmind.notify")


@dataclass
class Notification:
    kind: str  # review | attention | followup | stale_review | digest
    title: str
    body: str
    link: str | None = None


class Notifier(Protocol):
    def send(self, n: Notification) -> None: ...


class LogNotifier:
    """Default: the notification is already stored in the DB (shown in the UI); this just logs it."""

    def send(self, n: Notification) -> None:
        log.info("NOTIFY [%s] %s - %s", n.kind, n.title, n.body.replace("\n", " | ")[:200])


class SlackWebhookNotifier:
    """Slack incoming webhook (plain text; interactive Block Kit buttons would need a Slack app + public URL)."""

    def __init__(self, webhook_url: str, client: Any = None) -> None:
        import httpx

        self.url, self.client = webhook_url, client or httpx.Client(timeout=10)

    def send(self, n: Notification) -> None:
        text = f"*{n.title}*\n{n.body}" + (f"\n<{n.link}|Open MailMind>" if n.link else "")
        r = self.client.post(self.url, json={"text": text})
        r.raise_for_status()  # non-2xx -> exception -> the outbox retries with backoff


class CompositeNotifier:
    def __init__(self, *notifiers: Notifier) -> None:
        self.notifiers = notifiers

    def send(self, n: Notification) -> None:
        errors = []
        for x in self.notifiers:
            try:
                x.send(n)
            except Exception as e:  # noqa: BLE001
                errors.append(f"{type(x).__name__}: {e}")
        if errors and len(errors) == len(self.notifiers):
            raise RuntimeError("; ".join(errors))  # only fail (and retry) if EVERY channel failed

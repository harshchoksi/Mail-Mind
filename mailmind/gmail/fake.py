"""In-memory Gmail implementing History-API semantics (cursor ids, pagination, expiry, deletes, injected faults).

It proves OUR logic (cursor handling, dedupe, resync, error handling). It cannot prove Google's behavior: that needs
a live account. Also powers demo mode: deliver() makes mail 'arrive' for the poller to find.
"""
from __future__ import annotations

import base64
import email as _email
from email import policy as _policy
from typing import Any

from ..domain.models import EmailRecord
from .api import HistoryExpired, MessageNotFound


def _enc(text: str) -> str:
    return base64.urlsafe_b64encode(text.encode("utf-8")).decode().rstrip("=")


def make_raw(msg_id: str, thread_id: str, sender: str, subject: str, body: str, *, labels: list[str] | None = None,
             headers: dict[str, str] | None = None, html: str | None = None, attachments: list[tuple[str, str, int]] | None = None,
             internal_ms: int = 1_700_000_000_000) -> dict[str, Any]:
    hdrs = {"From": sender, "To": "me@example.test", "Subject": subject, "Message-ID": f"<{msg_id}@fake>", **(headers or {})}
    parts: list[dict[str, Any]] = [{"mimeType": "text/plain", "body": {"data": _enc(body), "size": len(body)}}]
    if html:
        parts.append({"mimeType": "text/html", "body": {"data": _enc(html)}})
    for name, mime, size in attachments or []:
        parts.append({"mimeType": mime, "filename": name, "body": {"attachmentId": f"att-{name}", "size": size}})
    return {"id": msg_id, "threadId": thread_id, "labelIds": labels if labels is not None else ["INBOX", "UNREAD"],
            "internalDate": str(internal_ms),
            "payload": {"mimeType": "multipart/mixed", "headers": [{"name": k, "value": v} for k, v in hdrs.items()], "parts": parts}}


class FakeGmailApi:
    def __init__(self, address: str = "me@example.test", page_size: int = 100) -> None:
        self.address, self.page_size = address, page_size
        self.messages: dict[str, dict[str, Any]] = {}
        self.history: list[tuple[int, str]] = []  # (history_id, message_id) for INBOX arrivals
        self.hid = 1000
        self.min_valid = 0  # start ids below this are 'expired'
        self.drafts: dict[str, dict[str, Any]] = {}
        self.faults: list[Exception] = []
        self.calls: list[str] = []
        self._n = 0

    # ---- test/demo controls
    def deliver(self, sender: str, subject: str, body: str, *, thread_id: str | None = None, msg_id: str | None = None, **kw: Any) -> str:
        self._n += 1
        mid = msg_id or f"m{self._n}"
        raw = make_raw(mid, thread_id or f"th-{mid}", sender, subject, body, internal_ms=1_700_000_000_000 + self._n * 1000, **kw)
        self.messages[mid] = raw
        self.hid += 1
        if "INBOX" in raw["labelIds"]:
            self.history.append((self.hid, mid))
        return mid

    def deliver_email(self, e: EmailRecord) -> str:
        return self.deliver(e.sender, e.subject, e.body, thread_id=e.gmail_thread_id, msg_id=e.email_id)

    def send_as_me(self, thread_id: str, subject: str, body: str) -> str:
        """The user replies from their own account (label SENT; never appears in INBOX history)."""
        return self.deliver(f"Me <{self.address}>", subject, body, thread_id=thread_id, labels=["SENT"])

    def delete(self, mid: str) -> None:
        self.messages.pop(mid, None)

    def expire_history(self) -> None:
        self.min_valid = self.hid + 1

    def fail_next(self, *exc: Exception) -> None:
        self.faults += list(exc)

    def _maybe_fail(self, name: str) -> None:
        self.calls.append(name)
        if self.faults:
            raise self.faults.pop(0)

    # ---- GmailApi
    def get_profile(self) -> dict[str, Any]:
        self._maybe_fail("get_profile")
        return {"emailAddress": self.address, "historyId": str(self.hid)}

    def list_history(self, start_history_id: str, page_token: str | None = None) -> dict[str, Any]:
        self._maybe_fail("list_history")
        start = int(start_history_id)
        if start < self.min_valid:
            raise HistoryExpired("startHistoryId too old")
        recs = [(h, m) for h, m in self.history if h > start]
        off = int(page_token or 0)
        page = recs[off: off + self.page_size]
        out: dict[str, Any] = {"historyId": str(self.hid)}
        if page:
            out["history"] = [{"id": str(h), "messagesAdded": [{"message": {"id": m, "threadId": self.messages.get(m, {}).get("threadId", "")}}]} for h, m in page]
        if off + self.page_size < len(recs):
            out["nextPageToken"] = str(off + self.page_size)
        return out

    def get_message(self, message_id: str) -> dict[str, Any]:
        self._maybe_fail("get_message")
        if message_id not in self.messages:
            raise MessageNotFound(message_id)
        return self.messages[message_id]

    def list_messages(self, query: str, max_results: int) -> list[str]:
        self._maybe_fail("list_messages")
        inbox = [m for m, r in self.messages.items() if "INBOX" in r["labelIds"]]
        return list(reversed(inbox))[:max_results]

    def get_thread(self, thread_id: str) -> list[dict[str, Any]]:
        self._maybe_fail("get_thread")
        return sorted((r for r in self.messages.values() if r["threadId"] == thread_id), key=lambda r: int(r["internalDate"]))

    # ---- drafts: stored as DRAFT-labeled messages (never in INBOX history, like real Gmail)
    def create_draft(self, raw_b64url: str, thread_id: str | None) -> dict[str, Any]:
        self._maybe_fail("create_draft")
        raw = base64.urlsafe_b64decode(raw_b64url + "=" * (-len(raw_b64url) % 4))
        msg = _email.message_from_bytes(raw, policy=_policy.default)
        self._n += 1
        body = msg.get_body(preferencelist=("plain",))
        mid = f"dm{self._n}"
        res = make_raw(mid, thread_id or f"th-{mid}", str(msg["From"] or self.address), str(msg["Subject"] or ""),
                       body.get_content() if body else "", labels=["DRAFT"],
                       headers={k: str(v) for k, v in msg.items() if k.lower() not in ("from", "subject", "to")} | {"To": str(msg["To"] or "")},
                       internal_ms=1_700_000_000_000 + self._n * 1000)
        res["_raw_headers"] = {k.lower(): str(v) for k, v in msg.items()}  # exactly what we sent, for assertions
        self.messages[mid] = res
        did = f"r{self._n}"
        self.drafts[did] = {"id": did, "message": {"id": mid, "threadId": res["threadId"]}}
        return self.drafts[did]

    def find_draft(self, rfc822_message_id: str) -> str | None:
        self._maybe_fail("find_draft")
        for did, d in self.drafts.items():
            if self.messages[d["message"]["id"]]["_raw_headers"].get("message-id") == rfc822_message_id:
                return did
        return None

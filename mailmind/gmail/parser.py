"""Gmail API message resource -> EmailRecord. Fixes the original reader's gaps: nested multipart, HTML-only bodies,
charsets, RFC2047 subjects, attachments metadata, and the threading headers needed for proper reply drafts."""
from __future__ import annotations

import base64
from datetime import datetime, timezone
from email.header import decode_header, make_header
from html.parser import HTMLParser
from typing import Any

from ..domain.flags import compute_flags
from ..domain.models import AttachmentMeta, EmailRecord

MAX_BODY_CHARS = 20000


def _b64(data: str) -> bytes:
    return base64.urlsafe_b64decode(data + "=" * (-len(data) % 4))


class _Html2Text(HTMLParser):
    BLOCK = {"p", "div", "br", "tr", "li", "h1", "h2", "h3", "h4", "table"}

    def __init__(self) -> None:
        super().__init__()
        self.out: list[str] = []
        self.skip = 0

    def handle_starttag(self, tag: str, attrs: Any) -> None:
        if tag in ("script", "style"):
            self.skip += 1
        elif tag in self.BLOCK:
            self.out.append("\n")

    def handle_endtag(self, tag: str) -> None:
        if tag in ("script", "style"):
            self.skip = max(0, self.skip - 1)
        elif tag in self.BLOCK:
            self.out.append("\n")

    def handle_data(self, data: str) -> None:
        if not self.skip:
            self.out.append(data)


def html_to_text(html: str) -> str:
    p = _Html2Text()
    p.feed(html)
    text = "".join(p.out)
    return "\n".join(line.strip() for line in text.splitlines() if line.strip())


def _decode_header(v: str) -> str:
    try:
        return str(make_header(decode_header(v)))
    except Exception:  # noqa: BLE001 - malformed encoded-words must not break ingestion
        return v


def _charset(part: dict[str, Any]) -> str:
    for h in part.get("headers", []):
        if h["name"].lower() == "content-type" and "charset=" in h["value"].lower():
            return h["value"].lower().split("charset=")[1].split(";")[0].strip(' "')
    return "utf-8"


def _walk(part: dict[str, Any], plain: list[str], html: list[str], atts: list[AttachmentMeta]) -> None:
    mime = (part.get("mimeType") or "").lower()
    body = part.get("body", {})
    filename = part.get("filename") or ""
    if filename or body.get("attachmentId"):
        atts.append(AttachmentMeta(filename=filename or "(unnamed)", mime=mime, size=int(body.get("size", 0))))
    elif mime in ("text/plain", "text/html") and body.get("data"):
        try:
            text = _b64(body["data"]).decode(_charset(part), errors="replace")
        except LookupError:
            text = _b64(body["data"]).decode("utf-8", errors="replace")
        (plain if mime == "text/plain" else html).append(text)
    for sub in part.get("parts", []) or []:
        _walk(sub, plain, html, atts)


def parse_message(raw: dict[str, Any], own_addresses: set[str] | None = None) -> EmailRecord:
    payload = raw.get("payload", {})
    headers = {h["name"].lower(): h["value"] for h in payload.get("headers", [])}
    plain: list[str] = []
    html: list[str] = []
    atts: list[AttachmentMeta] = []
    _walk(payload, plain, html, atts)
    body = "\n".join(plain).strip() or html_to_text("\n".join(html))
    sender = _decode_header(headers.get("from", ""))
    subject = _decode_header(headers.get("subject", ""))
    flags = compute_flags(sender, subject, headers, own_addresses)
    labels = raw.get("labelIds", [])
    if "SENT" in labels:
        flags = flags.model_copy(update={"is_own_mail": True})
    if "DRAFT" in labels:
        flags = flags.model_copy(update={"is_draft": True})
    received = ""
    if raw.get("internalDate"):
        received = datetime.fromtimestamp(int(raw["internalDate"]) / 1000, tz=timezone.utc).isoformat(timespec="seconds")
    return EmailRecord(
        email_id=raw["id"], gmail_thread_id=raw.get("threadId"), message_id=headers.get("message-id"),
        in_reply_to=headers.get("in-reply-to"), references=headers.get("references"), sender=sender,
        reply_to=headers.get("reply-to"), subject=subject, body=body[:MAX_BODY_CHARS], received_at=received or headers.get("date", ""),
        attachments=atts, flags=flags)

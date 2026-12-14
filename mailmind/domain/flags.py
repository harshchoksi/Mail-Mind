from __future__ import annotations

import re
from email.utils import parseaddr

from .models import EmailFlags

_NO_REPLY = re.compile(r"^(no[-_.]?reply|do[-_.]?not[-_.]?reply|donotreply|mailer-daemon|postmaster)$", re.I)
_AUTO_SUBJECT = re.compile(r"^\s*(automatic reply|auto[- ]?reply|autoreply|out of office|auto:)", re.I)


def compute_flags(
    sender: str,
    subject: str = "",
    headers: dict[str, str] | None = None,
    own_addresses: set[str] | None = None,
) -> EmailFlags:
    h = {k.lower(): (v or "") for k, v in (headers or {}).items()}
    addr = parseaddr(sender)[1].lower()
    local = addr.split("@", 1)[0]
    precedence = h.get("precedence", "").strip().lower()

    auto_submitted = h.get("auto-submitted", "").strip().lower()
    is_auto = (
        (auto_submitted not in ("", "no"))
        or "x-autoreply" in h
        or "x-autorespond" in h
        or precedence == "auto_reply"
        or bool(_AUTO_SUBJECT.match(subject or ""))
    )
    is_list = "list-unsubscribe" in h or "list-id" in h or precedence in ("bulk", "list", "junk")
    return EmailFlags(
        is_auto_reply=is_auto,
        is_mailing_list=is_list,
        no_reply_sender=bool(_NO_REPLY.match(local)),
        is_own_mail=addr in {a.lower() for a in (own_addresses or set())},
    )

from __future__ import annotations

from ..domain.models import EmailRecord
from .api import GmailApi
from .parser import parse_message


class GmailThreadProvider:
    """ThreadProvider backed by Gmail: used for drafting context AND for 'did the user already reply?' follow-up checks."""

    def __init__(self, api: GmailApi, own_addresses: set[str]) -> None:
        self.api, self.own = api, {a.lower() for a in own_addresses}

    def get_thread(self, gmail_thread_id: str, exclude_email_id: str) -> list[EmailRecord]:
        msgs = [parse_message(r, self.own) for r in self.api.get_thread(gmail_thread_id)]
        # unsent drafts (including the ones MailMind itself saved) are not conversation: a draft is not a reply
        return [m for m in msgs if m.email_id != exclude_email_id and not m.flags.is_draft]

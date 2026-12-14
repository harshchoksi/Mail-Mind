"""Gmail access behind a small port. GoogleGmailApi wraps googleapiclient; FakeGmailApi (fake.py) is used in tests/demo."""
from __future__ import annotations

from typing import Any, Protocol


class HistoryExpired(Exception):
    """startHistoryId is too old or invalid (Gmail answers HTTP 404). Recovery: bounded full resync."""


class GmailTransientError(Exception):
    """Rate limit / 5xx / network. Safe to retry on the next poll; the cursor must NOT advance."""


class GmailPermissionError(Exception):
    """401/403 that is not a rate limit: bad token or missing scope. Retrying will not help; the user must re-authorize."""


class MessageNotFound(Exception):
    """The message vanished between the history record and the fetch (deleted). Skip it."""


class GmailApi(Protocol):
    def get_profile(self) -> dict[str, Any]: ...  # {"emailAddress", "historyId"}
    def list_history(self, start_history_id: str, page_token: str | None = None) -> dict[str, Any]: ...
    def get_message(self, message_id: str) -> dict[str, Any]: ...
    def list_messages(self, query: str, max_results: int) -> list[str]: ...  # newest first
    def get_thread(self, thread_id: str) -> list[dict[str, Any]]: ...  # chronological
    def create_draft(self, raw_b64url: str, thread_id: str | None) -> dict[str, Any]: ...  # -> {"id": draft_id, ...}
    def find_draft(self, rfc822_message_id: str) -> str | None: ...  # draft id, if one with this Message-ID exists


class GoogleGmailApi:
    """Read-only (scope gmail.readonly). `service` is the object returned by googleapiclient.discovery.build('gmail','v1')."""

    def __init__(self, service: Any, user_id: str = "me") -> None:
        self.svc, self.user = service, user_id

    @staticmethod
    def _status(e: Exception) -> int | None:
        return getattr(getattr(e, "resp", None), "status", None)

    def _exec(self, request: Any, *, not_found: type[Exception] | None = None) -> Any:
        try:
            return request.execute(num_retries=2)  # googleapiclient retries 5xx / 429 itself, with backoff
        except Exception as e:  # noqa: BLE001 - HttpError, socket errors, auth refresh errors...
            status = self._status(e)
            if status == 404 and not_found:
                raise not_found(str(e)) from e
            text = str(e).lower()
            rate_limited = status == 403 and any(k in text for k in ("ratelimit", "rate limit", "quota"))
            if status in (429, 500, 502, 503, 504) or rate_limited or status is None:
                raise GmailTransientError(f"{type(e).__name__}: {str(e)[:200]}") from e
            if status in (401, 403):
                raise GmailPermissionError(f"Gmail refused the request (HTTP {status}); re-run `python -m mailmind.gmail.auth`") from e
            raise

    def get_profile(self) -> dict[str, Any]:
        return self._exec(self.svc.users().getProfile(userId=self.user))

    def list_history(self, start_history_id: str, page_token: str | None = None) -> dict[str, Any]:
        req = self.svc.users().history().list(
            userId=self.user, startHistoryId=start_history_id, historyTypes=["messageAdded"], labelId="INBOX",
            maxResults=500, **({"pageToken": page_token} if page_token else {}))
        return self._exec(req, not_found=HistoryExpired)

    def get_message(self, message_id: str) -> dict[str, Any]:
        return self._exec(self.svc.users().messages().get(userId=self.user, id=message_id, format="full"), not_found=MessageNotFound)

    def list_messages(self, query: str, max_results: int) -> list[str]:
        ids: list[str] = []
        token = None
        while len(ids) < max_results:
            resp = self._exec(self.svc.users().messages().list(
                userId=self.user, q=query, maxResults=min(100, max_results - len(ids)), **({"pageToken": token} if token else {})))
            ids += [m["id"] for m in resp.get("messages", [])]
            token = resp.get("nextPageToken")
            if not token:
                break
        return ids[:max_results]

    def get_thread(self, thread_id: str) -> list[dict[str, Any]]:
        try:
            return self._exec(self.svc.users().threads().get(userId=self.user, id=thread_id, format="full"),
                              not_found=MessageNotFound).get("messages", [])
        except MessageNotFound:
            return []

    # ---- drafts (scope gmail.compose). There is deliberately NO send method anywhere in this class.
    def create_draft(self, raw_b64url: str, thread_id: str | None) -> dict[str, Any]:
        message: dict[str, Any] = {"raw": raw_b64url}
        if thread_id:
            message["threadId"] = thread_id
        return self._exec(self.svc.users().drafts().create(userId=self.user, body={"message": message}))

    def find_draft(self, rfc822_message_id: str) -> str | None:
        resp = self._exec(self.svc.users().drafts().list(userId=self.user, q=f"rfc822msgid:{rfc822_message_id}", maxResults=1))
        drafts = resp.get("drafts", [])
        return drafts[0]["id"] if drafts else None

"""Thin HTTP client used by the Streamlit app (the UI never touches the database or the agent directly)."""
from __future__ import annotations

from typing import Any

import httpx

from ..settings import get_settings


class ApiError(Exception):
    def __init__(self, status: int, detail: str) -> None:
        super().__init__(f"{status}: {detail}")
        self.status, self.detail = status, detail


class ApiClient:
    def __init__(self, base_url: str, token: str | None = None, timeout: float = 120.0, transport: Any = None) -> None:
        headers = {"X-API-Token": token} if token else {}
        self._c = httpx.Client(base_url=base_url, headers=headers, timeout=timeout, transport=transport)

    def _req(self, method: str, path: str, **kw: Any) -> Any:
        try:
            r = self._c.request(method, path, **kw)
        except httpx.HTTPError as e:
            raise ApiError(0, f"cannot reach the API ({type(e).__name__})") from e
        if r.status_code >= 400:
            try:
                detail = r.json().get("detail", r.text)
            except ValueError:
                detail = r.text
            raise ApiError(r.status_code, str(detail))
        return r.json()

    def health(self): return self._req("GET", "/health")
    def reviews(self): return self._req("GET", "/reviews", params={"status": "pending"})
    def resume(self, review_id: int, decision: dict): return self._req("POST", f"/reviews/{review_id}/resume", json=decision)
    def runs(self, status: str | None = None): return self._req("GET", "/runs", params={"status": status} if status else None)
    def thread(self, thread_id: str): return self._req("GET", f"/threads/{thread_id}")
    def process(self, email: dict, trigger_type: str = "new_email"): return self._req("POST", "/emails/process", json={"email": email, "trigger_type": trigger_type})
    def reprocess(self, email_id: str, trigger_type: str = "new_email"): return self._req("POST", f"/emails/{email_id}/reprocess", json={"trigger_type": trigger_type})
    def decisions(self): return self._req("GET", "/decisions")
    def analytics(self): return self._req("GET", "/analytics")
    def drafts(self): return self._req("GET", "/drafts")
    def samples(self): return self._req("GET", "/samples")
    def poller(self): return self._req("GET", "/poller")
    def poll_now(self): return self._req("POST", "/poller/poll-now")
    def events(self, status: str | None = None): return self._req("GET", "/events", params={"status": status} if status else None)
    def retry_event(self, event_id: int): return self._req("POST", f"/events/{event_id}/retry")
    def notifications(self): return self._req("GET", "/notifications")
    def digests(self): return self._req("GET", "/digests")
    def demo_deliver(self, sender: str, subject: str, body: str): return self._req("POST", "/demo/inbox", json={"sender": sender, "subject": subject, "body": body})
    def sync_draft(self, draft_id: str): return self._req("POST", f"/drafts/{draft_id}/sync")
    def learning(self): return self._req("GET", "/learning")
    def learning_pause(self): return self._req("POST", "/learning/pause")
    def learning_resume(self): return self._req("POST", "/learning/resume")
    def learning_forget_all(self): return self._req("POST", "/learning/forget-all")
    def forget(self, decision_id: int): return self._req("POST", f"/decisions/{decision_id}/forget")
    def demo_drafts(self): return self._req("GET", "/demo/drafts")
    def pause(self): return self._req("POST", "/control/pause")
    def unpause(self): return self._req("POST", "/control/resume")


def make_client() -> ApiClient:
    s = get_settings()
    return ApiClient(s.mailmind_api_url, s.api_token)

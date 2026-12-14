from __future__ import annotations

import secrets
from contextlib import asynccontextmanager
from typing import Any, Literal

from fastapi import APIRouter, Depends, FastAPI, Header, HTTPException, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel

from ..domain.models import EmailRecord, HumanDecision
from ..evals.dataset import load_dataset
from ..events.outbox import Outbox
from ..learning.feedback import FeedbackStore
from ..service import MailMindService, ServiceError
from ..settings import Settings

VERSION = "0.6.0"


class ProcessEmailIn(BaseModel):
    email: EmailRecord
    trigger_type: Literal["new_email", "manual_draft"] = "new_email"


class ReprocessIn(BaseModel):
    trigger_type: Literal["new_email", "manual_draft"] = "new_email"


class DemoInboxIn(BaseModel):
    sender: str
    subject: str
    body: str
    thread_id: str | None = None


def create_app(service: MailMindService, settings: Settings | None = None, runtime: Any = None, demo_gmail: Any = None) -> FastAPI:
    settings = settings or service.settings

    @asynccontextmanager
    async def lifespan(_: FastAPI):
        if runtime:
            runtime.start()  # poller + scheduler + event worker run in background threads
        try:
            yield
        finally:
            if runtime:
                runtime.stop()

    app = FastAPI(title="MailMind-Agentic API", version=VERSION, lifespan=lifespan)
    outbox = runtime.outbox if runtime else Outbox(service.store)

    @app.exception_handler(ServiceError)
    async def _service_error(_: Request, exc: ServiceError) -> JSONResponse:
        return JSONResponse(status_code=exc.status_code, content={"detail": str(exc)})

    def auth(x_api_token: str | None = Header(default=None)) -> None:
        if settings.api_token and not (x_api_token and secrets.compare_digest(x_api_token, settings.api_token)):
            raise HTTPException(status_code=401, detail="missing or invalid X-API-Token")

    @app.get("/health")
    def health() -> dict[str, Any]:
        return {"status": "ok", "version": VERSION, "demo": service.demo, "paused": service.store.is_paused()}

    r = APIRouter(dependencies=[Depends(auth)])

    # ---- reviews (human-in-the-loop inbox)
    @r.get("/reviews")
    def list_reviews(status: str | None = "pending", limit: int = 200) -> list[dict[str, Any]]:
        return service.store.list_reviews(status or None, limit)

    @r.get("/reviews/{review_id}")
    def get_review(review_id: int) -> dict[str, Any]:
        rev = service.store.get_review(review_id)
        if not rev:
            raise HTTPException(404, f"review {review_id} not found")
        return rev

    @r.post("/reviews/{review_id}/resume")
    def resume_review(review_id: int, decision: HumanDecision) -> dict[str, Any]:
        return service.resume_review(review_id, decision)

    # ---- runs / threads
    @r.get("/runs")
    def list_runs(status: str | None = None, limit: int = 200) -> list[dict[str, Any]]:
        return service.store.list_runs(status, limit)

    @r.get("/threads/{thread_id:path}")
    def get_thread(thread_id: str) -> dict[str, Any]:
        return service.thread_view(thread_id)

    @r.post("/emails/process")
    def process_email(body: ProcessEmailIn) -> dict[str, Any]:
        return service.process_email(body.email, body.trigger_type, source="api")

    @r.post("/emails/{email_id}/reprocess")
    def reprocess(email_id: str, body: ReprocessIn | None = None) -> dict[str, Any]:
        return service.reprocess(email_id, (body or ReprocessIn()).trigger_type)

    # ---- control / observability
    @r.get("/control")
    def get_control() -> dict[str, Any]:
        return {"paused": service.store.is_paused()}

    @r.post("/control/pause")
    def pause() -> dict[str, Any]:
        service.store.set_paused(True)
        return {"paused": True}

    @r.post("/control/resume")
    def unpause() -> dict[str, Any]:
        service.store.set_paused(False)
        return {"paused": False}

    @r.get("/decisions")
    def decisions(limit: int = 200) -> list[dict[str, Any]]:
        return service.store.list_decisions(limit)

    @r.get("/analytics")
    def analytics() -> dict[str, Any]:
        return service.store.analytics()

    @r.get("/drafts")
    def drafts(limit: int = 100) -> list[dict[str, Any]]:
        return service.store.saved_drafts(limit)

    # ---- learning (transparent and controllable)
    fb = FeedbackStore(service.store)

    @r.get("/learning")
    def learning() -> dict[str, Any]:
        paused = service.store.get_flag("learning_paused")
        return {"enabled": settings.learning_enabled and not paused, "paused": paused, "configured": settings.learning_enabled, **fb.overview()}

    @r.post("/learning/pause")
    def learning_pause() -> dict[str, Any]:
        service.store.set_flag("learning_paused", True)
        return {"paused": True}

    @r.post("/learning/resume")
    def learning_resume() -> dict[str, Any]:
        service.store.set_flag("learning_paused", False)
        return {"paused": False}

    @r.post("/learning/forget-all")
    def learning_forget_all() -> dict[str, Any]:
        return {"forgotten": fb.forget_all()}

    @r.post("/decisions/{decision_id}/forget")
    def forget_decision(decision_id: int) -> dict[str, Any]:
        if not fb.forget(decision_id):
            raise HTTPException(404, f"decision {decision_id} not found")
        return {"forgotten": decision_id}

    @r.post("/drafts/{draft_id}/sync")
    def sync_draft(draft_id: str) -> dict[str, Any]:
        d = service.drafts
        if d is None or not hasattr(d, "sync"):
            raise HTTPException(400, "drafts are stored locally only (Gmail is not connected)")
        if not d.get(draft_id):
            raise HTTPException(404, f"draft {draft_id} not found")
        status = d.sync(draft_id, schedule_retry=False)
        return {"draft_id": draft_id, "sync_status": status, "sync_error": d.get(draft_id)["sync_error"]}

    @r.get("/samples")
    def samples() -> list[dict[str, Any]]:
        """Synthetic eval emails, handy for trying the pipeline from the UI."""
        return [ex.email.model_dump() for ex in load_dataset()]

    # ---- proactive layer (Phase 5)
    @r.get("/poller")
    def poller_status() -> dict[str, Any]:
        return {"enabled": True, **runtime.status()} if runtime else {"enabled": False, "events": outbox.counts()}

    @r.post("/poller/poll-now")
    def poll_now() -> dict[str, Any]:
        if not runtime or not runtime.poller:
            raise HTTPException(503, "proactive mode is off or no Gmail poller is configured")
        try:
            return runtime.poll_now()
        except Exception as e:  # noqa: BLE001
            raise HTTPException(502, f"poll failed: {type(e).__name__}: {str(e)[:200]}")

    @r.get("/events")
    def list_events(status: str | None = None, type: str | None = None, limit: int = 200) -> list[dict[str, Any]]:
        return outbox.list(status, type, limit)

    @r.post("/events/{event_id}/retry")
    def retry_event(event_id: int) -> dict[str, Any]:
        if not outbox.retry(event_id):
            raise HTTPException(409, "only failed or skipped events can be retried")
        return {"retried": event_id}

    @r.get("/notifications")
    def notifications(limit: int = 100) -> list[dict[str, Any]]:
        return outbox.list_notifications(limit)

    @r.get("/digests")
    def digests(limit: int = 30) -> list[dict[str, Any]]:
        return outbox.list_digests(limit)

    @r.get("/demo/drafts")
    def demo_drafts() -> list[dict[str, Any]]:
        if not demo_gmail:
            raise HTTPException(404, "only available in demo mode")
        out = []
        for d in demo_gmail.drafts.values():
            m = demo_gmail.messages[d["message"]["id"]]
            h = m["_raw_headers"]
            out.append({"draft_id": d["id"], "thread_id": d["message"]["threadId"], "to": h.get("to"), "subject": h.get("subject"),
                        "in_reply_to": h.get("in-reply-to"), "body": m["payload"]["parts"][0]["body"].get("data")})
        for o in out:  # decode the stored base64url body for display
            import base64
            o["body"] = base64.urlsafe_b64decode(o["body"] + "=" * (-len(o["body"]) % 4)).decode("utf-8", "replace")
        return out

    @r.post("/demo/inbox")
    def demo_inbox(body: DemoInboxIn) -> dict[str, Any]:
        if not demo_gmail:
            raise HTTPException(404, "only available in demo mode")
        return {"message_id": demo_gmail.deliver(body.sender, body.subject, body.body, thread_id=body.thread_id)}

    app.include_router(r)
    return app

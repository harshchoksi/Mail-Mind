import base64
import re
from email import message_from_bytes, policy
from pathlib import Path

import pytest

from mailmind.adapters.protocols import DraftToSave
from mailmind.domain.models import EmailRecord, HumanDecision
from mailmind.gmail.api import GmailPermissionError, GmailTransientError
from mailmind.gmail.auth import SCOPES, has_required_scopes
from mailmind.gmail.drafts import DraftHooks, GmailDraftStore, build_mime, draft_message_id
from mailmind.gmail.fake import FakeGmailApi
from mailmind.gmail.threads import GmailThreadProvider
from mailmind.store.db import AppStore

from .helpers import make_runtime, make_service

MAIL = ("Priya Nair <priya@northwind.io>", "Need the report", "Can you send the Q3 report by tomorrow? Please confirm.")


def D(**kw):
    base = dict(email_id="e1", gmail_thread_id="th-1", to="priya@northwind.io", subject="Re: Need the report",
                body="Hi Priya,\n\nWill do.\n\nBest,\nMe", in_reply_to="<m1@x>", references="<r0@x> <m1@x>", draft_version=1)
    return DraftToSave(**{**base, **kw})


@pytest.fixture
def env():
    g, st = FakeGmailApi(), AppStore(":memory:")
    calls = {"retry": [], "fail": []}
    ds = GmailDraftStore(g, st, DraftHooks(lambda i: calls["retry"].append(i), lambda i, s, e: calls["fail"].append((i, s, e))))
    return g, st, ds, calls


def sent_headers(g):
    d = next(iter(g.drafts.values()))
    return g.messages[d["message"]["id"]]["_raw_headers"], d


def test_draft_is_saved_to_gmail_with_threading_headers(env):
    g, st, ds, _ = env
    did = ds.save(D())
    row = st.saved_drafts()[0]
    assert did == "local-e1-v1" and row["sync_status"] == "synced" and row["gmail_draft_id"] and row["synced_at"]
    h, d = sent_headers(g)
    assert (h["to"], h["subject"], h["in-reply-to"], h["references"]) == ("priya@northwind.io", "Re: Need the report", "<m1@x>", "<r0@x> <m1@x>")
    assert h["message-id"] == draft_message_id("e1", 1) and h["x-mailmind-key"] == "e1:v1"
    assert d["message"]["threadId"] == "th-1" and "DRAFT" in g.messages[d["message"]["id"]]["labelIds"]  # Gmail threading needs threadId + headers + matching subject
    assert not {"cc", "bcc"} & set(h)


def test_header_injection_through_email_content_is_neutralized():
    row = {"to_addr": "a@b.io\r\nBcc: attacker@evil.test", "subject": "Hi\r\nBcc: attacker@evil.test\nX-Evil: 1", "body": "b",
           "in_reply_to": "<m@x>\r\nBcc: z@z.io", "refs": None, "email_id": "e\r\nBcc: q@q.io", "draft_version": 1}
    msg = build_mime(row)
    raw = msg.as_bytes().decode()
    parsed = message_from_bytes(msg.as_bytes(), policy=policy.default)
    assert parsed["Bcc"] is None and parsed["X-Evil"] is None  # no extra header was created
    assert "\r\nBcc:" not in raw and "\nBcc:" not in raw


def test_saving_twice_and_crash_recovery_never_create_duplicate_drafts(env):
    g, st, ds, _ = env
    ds.save(D())
    ds.save(D())
    assert len(g.drafts) == 1
    # a previous attempt created the Gmail draft but died before recording it locally:
    g2, st2 = FakeGmailApi(), AppStore(":memory:")
    ds2 = GmailDraftStore(g2, st2)
    row = D()
    msg = build_mime({"to_addr": row.to, "subject": row.subject, "body": row.body, "in_reply_to": row.in_reply_to, "refs": row.references,
                      "email_id": row.email_id, "draft_version": 1})
    g2.create_draft(base64.urlsafe_b64encode(msg.as_bytes()).decode(), "th-1")
    ds2.save(row)
    assert len(g2.drafts) == 1 and st2.saved_drafts()[0]["sync_status"] == "synced"  # found by Message-ID, not re-created


def test_revised_draft_versions_are_separate_drafts(env):
    g, st, ds, _ = env
    ds.save(D(draft_version=1))
    ds.save(D(draft_version=2, body="shorter"))
    assert len(g.drafts) == 2 and {r["draft_version"] for r in st.saved_drafts()} == {1, 2}


def test_transient_gmail_failure_keeps_the_text_and_schedules_a_retry(env):
    g, st, ds, calls = env
    g.fail_next(GmailTransientError("503"))  # find_draft fails
    did = ds.save(D())
    row = st.saved_drafts()[0]
    assert row["sync_status"] == "pending_sync" and row["body"].startswith("Hi Priya") and "503" in row["sync_error"]
    assert calls["retry"] == [did] and g.drafts == {}
    assert ds.sync(did, schedule_retry=False) == "synced" and len(g.drafts) == 1  # the retry succeeds, no duplicate
    assert calls["retry"] == [did]  # and a retry that is itself a retry does not enqueue yet another one


def test_permission_failure_is_loud_not_retried_and_never_loses_text(env):
    g, st, ds, calls = env
    g.fail_next(GmailPermissionError("Gmail refused the request (HTTP 403); re-run `python -m mailmind.gmail.auth`"))
    did = ds.save(D())
    row = st.saved_drafts()[0]
    assert row["sync_status"] == "sync_failed" and "re-run" in row["sync_error"] and row["body"].startswith("Hi Priya")
    assert calls["retry"] == [] and calls["fail"][0][0] == did and "re-run" in calls["fail"][0][2]  # user is told; no pointless retry loop
    assert ds.sync(did) == "synced"  # after re-authorizing, a manual retry works


def test_unexpected_errors_are_recorded_not_raised(env):
    g, st, ds, calls = env
    g.fail_next(ValueError("boom"))
    ds.save(D())
    assert st.saved_drafts()[0]["sync_status"] == "sync_failed" and "ValueError" in st.saved_drafts()[0]["sync_error"] and calls["fail"]


def test_scope_check_forces_reconsent_for_old_read_only_tokens():
    class C:
        def __init__(self, scopes): self.scopes = scopes
    assert has_required_scopes(C(SCOPES)) and has_required_scopes(C(SCOPES + ["x"]))
    assert not has_required_scopes(C([SCOPES[0]])) and not has_required_scopes(C(None))
    assert any(s.endswith("gmail.compose") for s in SCOPES) and not any("send" in s or "modify" in s for s in SCOPES)


def test_no_code_path_can_send_mail():
    """The OAuth scope technically allows sending; this test guarantees the CODE never does."""
    src = "\n".join(p.read_text(encoding="utf-8") for p in Path("mailmind").rglob("*.py"))
    for forbidden in (".messages().send", ".drafts().send", "messages().send(", "drafts().send(", "gmail.send", "mail.google.com"):
        assert forbidden not in src, forbidden
    from mailmind.gmail.api import GoogleGmailApi
    from mailmind.gmail.fake import FakeGmailApi as F
    assert not [m for m in dir(GoogleGmailApi) + dir(F) if "send" in m.lower().replace("send_as_me", "")]  # (test helper send_as_me simulates the USER replying)


def test_unsent_drafts_never_count_as_a_reply_or_as_thread_context(tmp_path):
    g = FakeGmailApi()
    g.deliver(*MAIL, thread_id="th-1")
    GmailDraftStore(g, AppStore(":memory:")).save(D())
    th = GmailThreadProvider(g, {g.address}).get_thread("th-1", "")
    assert [m.email_id for m in th] == ["m1"] and not any(m.flags.is_draft for m in th)  # our own draft is filtered out
    from mailmind.gmail.parser import parse_message
    raw_draft = [r for r in g.get_thread("th-1") if "DRAFT" in r["labelIds"]][0]
    assert parse_message(raw_draft, {g.address}).flags.is_draft is True


# ------------------------------------------------------------------ end to end through the agent
def pipeline(e):
    e.advance(seconds=61)
    e.rt.scheduler.tick()
    for _ in range(5):
        if not sum(e.rt.worker.run_once().values()):
            break


def make_gmail_env(tmp_path, **kw):
    """Runtime whose service saves drafts into the (fake) Gmail, like production."""
    from datetime import datetime, timedelta, timezone
    from mailmind.bootstrap import build_service
    from mailmind.runtime import build_runtime
    from mailmind.settings import Settings
    from .helpers import Env, Rec

    t = [datetime(2026, 11, 12, 10, 0, tzinfo=timezone.utc)]
    g, rec = FakeGmailApi(), Rec()
    s = Settings(_env_file=None, groq_api_key="x", user_name="Me", digest_hour=23, db_path=str(tmp_path / "a.sqlite"),
                 checkpoint_db_path=str(tmp_path / "c.sqlite"), cache_db_path=str(tmp_path / "k.sqlite"), **kw)
    th = GmailThreadProvider(g, {g.address})
    svc = build_service(s, demo=True, threads=th, drafts_factory=lambda store: GmailDraftStore(g, store))
    rt = build_runtime(svc, s, g, rec, th, clock=lambda: t[0], drafts=svc.drafts)
    return Env(svc=svc, rt=rt, g=g, rec=rec, t=t, ob=rt.outbox, advance=lambda **k: t.__setitem__(0, t[0] + timedelta(**k)))


def test_approval_creates_a_real_gmail_draft_in_the_right_thread_and_is_not_reingested(tmp_path):
    e = make_gmail_env(tmp_path)
    pipeline(e)
    e.g.deliver(*MAIL, thread_id="th-1")
    pipeline(e)
    rid = e.svc.store.list_reviews("pending")[0]["id"]
    out = e.svc.resume_review(rid, HumanDecision(action="approve", draft_version=1))
    assert out["run"]["status"] == "done" and len(e.g.drafts) == 1
    h, d = sent_headers(e.g)
    assert h["to"] == "priya@northwind.io" and h["subject"] == "Re: Need the report" and d["message"]["threadId"] == "th-1"
    assert e.svc.store.saved_drafts()[0]["sync_status"] == "synced"
    pipeline(e)
    assert len(e.ob.list(type="new_email")) == 1 and len(e.svc.store.list_runs()) == 1  # the poller never mistakes our draft for new mail


def test_gmail_outage_at_approval_time_recovers_through_the_retry_event(tmp_path):
    e = make_gmail_env(tmp_path)
    pipeline(e)
    e.g.deliver(*MAIL, thread_id="th-1")
    pipeline(e)
    rid = e.svc.store.list_reviews("pending")[0]["id"]
    e.g.fail_next(GmailTransientError("gmail down"))
    out = e.svc.resume_review(rid, HumanDecision(action="approve", draft_version=1))
    assert out["run"]["status"] == "done" and e.g.drafts == {}  # the human's approval is never blocked by Gmail
    assert e.svc.store.saved_drafts()[0]["sync_status"] == "pending_sync"
    assert e.ob.list(type="draft_sync", status="pending")
    e.advance(seconds=61)
    e.rt.worker.run_once()
    assert len(e.g.drafts) == 1 and e.svc.store.saved_drafts()[0]["sync_status"] == "synced"


def test_permission_failure_notifies_the_user_and_manual_sync_api_recovers(tmp_path):
    from fastapi.testclient import TestClient
    from mailmind.api.app import create_app

    e = make_gmail_env(tmp_path)
    pipeline(e)
    e.g.deliver(*MAIL, thread_id="th-1")
    pipeline(e)
    rid = e.svc.store.list_reviews("pending")[0]["id"]
    e.g.fail_next(GmailPermissionError("Gmail refused the request (HTTP 403); re-run `python -m mailmind.gmail.auth`"))
    e.svc.resume_review(rid, HumanDecision(action="approve", draft_version=1))
    assert e.svc.store.saved_drafts()[0]["sync_status"] == "sync_failed"
    e.rt.worker.run_once()
    assert any(n.kind == "attention" and "not saved to Gmail" in n.title for n in e.rec.sent)
    c = TestClient(create_app(e.svc, e.svc.settings, e.rt))
    did = c.get("/drafts").json()[0]["draft_id"]
    assert c.post(f"/drafts/{did}/sync").json()["sync_status"] == "synced" and len(e.g.drafts) == 1
    assert c.post("/drafts/nope/sync").status_code == 404


def test_sync_endpoint_explains_when_gmail_is_not_connected(tmp_path):
    from fastapi.testclient import TestClient
    from mailmind.api.app import create_app
    from .helpers import make_service

    svc = make_service(tmp_path)
    assert TestClient(create_app(svc, svc.settings)).post("/drafts/x/sync").status_code == 400


def test_demo_drafts_endpoint_shows_what_landed_in_the_fake_gmail(tmp_path):
    from fastapi.testclient import TestClient
    from mailmind.api.app import create_app

    e = make_gmail_env(tmp_path)
    c = TestClient(create_app(e.svc, e.svc.settings, e.rt, e.g))
    assert c.get("/demo/drafts").json() == []
    pipeline(e)
    e.g.deliver(*MAIL, thread_id="th-1")
    pipeline(e)
    e.svc.resume_review(e.svc.store.list_reviews("pending")[0]["id"], HumanDecision(action="approve", draft_version=1))
    d = c.get("/demo/drafts").json()
    assert len(d) == 1 and d[0]["thread_id"] == "th-1" and d[0]["subject"] == "Re: Need the report" and "Hi Priya" in d[0]["body"]
    (tmp_path / "plain").mkdir()
    plain = make_service(tmp_path / "plain")
    assert TestClient(create_app(plain, plain.settings)).get("/demo/drafts").status_code == 404  # not available outside demo mode


def test_followup_logic_itself_ignores_drafts_even_if_a_provider_returns_them(tmp_path):
    """Layer 2 (the provider already filters drafts): a draft by the user must never cancel a follow-up."""
    from mailmind.domain.models import EmailFlags
    from mailmind.store.adapters import SqliteFollowupStore

    e = make_runtime(tmp_path, digest_hour=23)
    orig = EmailRecord(email_id="m1", sender="Priya <p@x.io>", subject="s", body="b")
    own_draft = EmailRecord(email_id="d1", sender="Me <me@example.test>", subject="Re: s", body="draft",
                            flags=EmailFlags(is_own_mail=True, is_draft=True))
    own_sent = own_draft.model_copy(update={"email_id": "s1", "flags": EmailFlags(is_own_mail=True)})
    h = e.rt.handlers
    h.threads = type("T", (), {"get_thread": lambda self, k, x: [orig, own_draft]})()
    assert h._user_replied("th-1", "m1") is False  # an unsent draft is not a reply
    h.threads = type("T", (), {"get_thread": lambda self, k, x: [orig, own_draft, own_sent]})()
    assert h._user_replied("th-1", "m1") is True  # a real sent message is


def test_old_read_only_token_triggers_fresh_consent_and_a_complete_token_does_not(tmp_path, monkeypatch):
    import json

    import google_auth_oauthlib.flow as flow
    from mailmind.gmail import auth
    from mailmind.settings import Settings

    tok, secrets = tmp_path / "token.json", tmp_path / "credentials.json"
    secrets.write_text("{}")
    s = Settings(_env_file=None, gmail_token_path=str(tok), gmail_credentials_path=str(secrets))
    base = {"token": "t", "refresh_token": "r", "client_id": "c", "client_secret": "s", "token_uri": "https://oauth2.googleapis.com/token",
            "expiry": "2099-01-01T00:00:00Z"}  # not expired, so no network refresh is attempted

    class Flow:
        def run_local_server(self, port=0):
            raise RuntimeError("consent requested")

    monkeypatch.setattr(flow.InstalledAppFlow, "from_client_secrets_file", classmethod(lambda cls, *a, **k: Flow()))
    tok.write_text(json.dumps({**base, "scopes": [auth.SCOPES[0]]}))  # a Phase-5 token: read-only
    with pytest.raises(RuntimeError, match="consent requested"):
        auth.load_credentials(s)
    tok.write_text(json.dumps({**base, "scopes": auth.SCOPES}))
    assert auth.load_credentials(s).token == "t"  # complete scopes: reused silently, no browser


def test_a_retry_that_fails_again_does_not_spawn_more_retry_events(env):
    """The retry event handler calls sync(schedule_retry=False): backoff is the outbox's job; otherwise every failure would add a new event."""
    g, st, ds, calls = env
    g.fail_next(GmailTransientError("503"))
    did = ds.save(D())
    assert calls["retry"] == [did]
    g.fail_next(GmailTransientError("still 503"))
    assert ds.sync(did, schedule_retry=False) == "pending_sync"
    assert calls["retry"] == [did]  # unchanged: no new retry was scheduled by the retry itself
    assert ds.sync(did) == "synced"

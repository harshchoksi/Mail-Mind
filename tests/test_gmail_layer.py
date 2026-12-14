import base64
import socket

import httplib2
import pytest
from googleapiclient.errors import HttpError

from mailmind.gmail.api import GmailPermissionError, GmailTransientError, GoogleGmailApi, HistoryExpired, MessageNotFound
from mailmind.gmail.fake import make_raw
from mailmind.gmail.parser import html_to_text, parse_message


def http_error(status, msg=b'{"error": {"message": "x"}}'):
    return HttpError(httplib2.Response({"status": status}), msg)


class Req:
    def __init__(self, result=None, exc=None):
        self.result, self.exc = result, exc

    def execute(self, num_retries=0):
        if self.exc:
            raise self.exc
        return self.result


class StubService:
    """Mimics the googleapiclient call chain and records keyword args."""

    def __init__(self, responses):
        self.responses, self.calls = list(responses), []

    def __getattr__(self, name):
        if name in ("users", "history", "messages", "threads", "drafts"):
            return lambda: self
        def call(**kw):
            self.calls.append((name, kw))
            r = self.responses.pop(0)
            return Req(exc=r) if isinstance(r, Exception) else Req(r)
        return call


def b64(s: str, charset="utf-8", pad=True) -> str:
    out = base64.urlsafe_b64encode(s.encode(charset)).decode()
    return out if pad else out.rstrip("=")


# ------------------------------------------------------------------ GoogleGmailApi
def test_list_history_uses_messageAdded_inbox_filter_and_paging():
    svc = StubService([{"history": [], "historyId": "9"}])
    GoogleGmailApi(svc).list_history("100", "tok")
    name, kw = svc.calls[0]
    assert name == "list" and kw["startHistoryId"] == "100" and kw["historyTypes"] == ["messageAdded"]
    assert kw["labelId"] == "INBOX" and kw["pageToken"] == "tok" and kw["userId"] == "me"


def test_error_mapping():
    with pytest.raises(HistoryExpired):
        GoogleGmailApi(StubService([http_error(404)])).list_history("1")
    with pytest.raises(MessageNotFound):
        GoogleGmailApi(StubService([http_error(404)])).get_message("x")
    for status in (429, 500, 503):
        with pytest.raises(GmailTransientError):
            GoogleGmailApi(StubService([http_error(status)])).list_history("1")
    with pytest.raises(GmailTransientError):
        GoogleGmailApi(StubService([http_error(403, b'{"error":{"message":"User rate limit exceeded"}}')])).get_profile()
    with pytest.raises(GmailTransientError):
        GoogleGmailApi(StubService([socket.timeout("timed out")])).get_profile()  # network: no HTTP status at all
    for bad in (http_error(401), http_error(403, b'{"error":{"message":"Request had insufficient authentication scopes."}}')):
        with pytest.raises(GmailPermissionError, match="re-run"):  # auth/scope problems are NOT transient: retrying cannot fix them
            GoogleGmailApi(StubService([bad])).get_profile()
    with pytest.raises(HttpError):  # anything else (e.g. 400 bad request) is a bug, not something to hide
        GoogleGmailApi(StubService([http_error(400)])).get_profile()


def test_list_messages_paginates_to_limit_and_thread_404_is_empty():
    svc = StubService([{"messages": [{"id": "a"}, {"id": "b"}], "nextPageToken": "n"}, {"messages": [{"id": "c"}, {"id": "d"}]}])
    assert GoogleGmailApi(svc).list_messages("in:inbox", 3) == ["a", "b", "c"]
    assert GoogleGmailApi(StubService([http_error(404)])).get_thread("t") == []


# ------------------------------------------------------------------ parser
def test_nested_multipart_prefers_plain_and_collects_attachments():
    raw = make_raw("m1", "t1", "Ann <ann@x.io>", "Hi", "plain body", html="<p>html body</p>", attachments=[("contract.pdf", "application/pdf", 1234)])
    raw["payload"] = {"mimeType": "multipart/mixed", "headers": raw["payload"]["headers"],
                      "parts": [{"mimeType": "multipart/alternative", "parts": raw["payload"]["parts"][:2]}, raw["payload"]["parts"][2]]}
    e = parse_message(raw)
    assert e.body == "plain body" and e.attachments[0].filename == "contract.pdf" and e.attachments[0].size == 1234


def test_html_only_body_is_converted_to_text():
    raw = make_raw("m1", "t1", "a@x.io", "s", "")
    raw["payload"]["parts"] = [{"mimeType": "text/html", "body": {"data": b64("<style>p{x}</style><p>Hello<br>World</p><script>evil()</script><div>Bye</div>")}}]
    assert parse_message(raw).body == "Hello\nWorld\nBye"
    assert html_to_text("<p>a</p><p>b</p>") == "a\nb"


def test_charset_padding_subject_and_threading_headers():
    raw = make_raw("m1", "t1", "A <a@x.io>", "=?UTF-8?B?Q2Fmw6k=?=", "", headers={"In-Reply-To": "<p@x>", "References": "<r@x> <p@x>", "Reply-To": "Help <h@x.io>"})
    raw["payload"]["parts"] = [{"mimeType": "text/plain", "headers": [{"name": "Content-Type", "value": 'text/plain; charset="iso-8859-1"'}],
                                "body": {"data": b64("café", "latin-1", pad=False)}}]  # latin-1 AND missing base64 padding
    e = parse_message(raw)
    assert e.body == "café" and e.subject == "Café"
    assert (e.message_id, e.in_reply_to, e.references, e.reply_to) == ("<m1@fake>", "<p@x>", "<r@x> <p@x>", "Help <h@x.io>")
    raw["payload"]["parts"][0]["headers"][0]["value"] = "text/plain; charset=bogus-9"
    assert parse_message(raw).body  # unknown charset must not crash ingestion


def test_flags_dates_and_limits():
    news = parse_message(make_raw("m1", "t", "N <n@x.io>", "s", "b", headers={"List-Unsubscribe": "<mailto:u@x.io>"}))
    assert news.flags.is_mailing_list and not news.flags.is_own_mail
    auto = parse_message(make_raw("m2", "t", "no-reply@x.io", "Automatic reply: hi", "b", headers={"Auto-Submitted": "auto-replied"}))
    assert auto.flags.is_auto_reply and auto.flags.no_reply_sender
    own = parse_message(make_raw("m3", "t", "Me <me@example.test>", "s", "b", labels=["SENT"]), {"me@example.test"})
    assert own.flags.is_own_mail
    assert parse_message(make_raw("m4", "t", "Me <ME@Example.test>", "s", "b"), {"me@example.test"}).flags.is_own_mail
    e = parse_message(make_raw("m5", "t", "a@x.io", "s", "x" * 50000))
    assert len(e.body) == 20000 and e.received_at.startswith("2023-11-14")  # from internalDate
    bare = parse_message({"id": "z", "payload": {}})  # a message with no headers/parts at all
    assert bare.email_id == "z" and bare.body == "" and bare.sender == ""


def test_create_and_find_draft_requests():
    svc = StubService([{"id": "r1", "message": {"id": "m", "threadId": "t9"}}, {"drafts": [{"id": "r7"}]}, {}])
    api = GoogleGmailApi(svc)
    assert api.create_draft("RAW", "t9")["id"] == "r1"
    assert svc.calls[0] == ("create", {"userId": "me", "body": {"message": {"raw": "RAW", "threadId": "t9"}}})
    assert api.find_draft("<mailmind-e1-v1@mailmind.local>") == "r7"
    assert svc.calls[1][1]["q"] == "rfc822msgid:<mailmind-e1-v1@mailmind.local>"
    assert api.find_draft("<x>") is None
    svc2 = StubService([{"id": "r2"}])
    GoogleGmailApi(svc2).create_draft("RAW", None)
    assert "threadId" not in svc2.calls[0][1]["body"]["message"]  # no thread -> do not send an empty threadId

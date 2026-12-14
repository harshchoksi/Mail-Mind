from mailmind.domain.flags import compute_flags
from mailmind.settings import Settings


def test_flags():
    assert compute_flags("News <a@b.c>", "x", {"List-Unsubscribe": "<mailto:u@b.c>"}).is_mailing_list
    assert compute_flags("a@b.c", "x", {"Precedence": "bulk"}).is_mailing_list
    assert compute_flags("a@b.c", "x", {"Auto-Submitted": "auto-replied"}).is_auto_reply
    assert not compute_flags("a@b.c", "x", {"Auto-Submitted": "no"}).is_auto_reply
    assert compute_flags("a@b.c", "Automatic reply: hi").is_auto_reply
    assert compute_flags("No Reply <no-reply@x.com>").no_reply_sender
    assert compute_flags("Do Not Reply <donotreply@x.com>").no_reply_sender
    assert not compute_flags("Noah <noah@x.com>").no_reply_sender
    assert compute_flags("Me <ME@x.com>", own_addresses={"me@x.com"}).is_own_mail


def test_settings_defaults_and_overrides(monkeypatch):
    monkeypatch.setenv("CLASSIFY_MODEL", "openai/gpt-oss-120b")
    s = Settings(_env_file=None)
    assert s.classify_model == "openai/gpt-oss-120b" and s.confidence_threshold == 0.7

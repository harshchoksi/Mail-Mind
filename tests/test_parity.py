"""Backs docs/parity.json: behavior-equivalence with the ORIGINAL Mail Mind, plus a validator that keeps the matrix honest."""
import ast
import builtins
import logging
import re
from pathlib import Path

import pytest

from mailmind import cli, parity
from mailmind.domain.models import EmailRecord
from mailmind.graph.tools import recipient_first_name
from mailmind.logging_config import redact, setup_logging
from mailmind.settings import Settings

from .helpers import RoutingLLM, make_email, make_env, make_runtime, make_service

ROOT = Path(__file__).resolve().parents[1]


# ------------------------------------------------------------------ the original's recipient-name logic, copied verbatim
def original_parse_recipient_name(sender: str) -> str:  # agents/response_agent.py
    match = re.match(r'^"?([^"<]+)"?\s*<', sender)
    if match:
        return match.group(1).strip().split()[0]
    return "there"


@pytest.mark.parametrize("sender", [
    '"Karen Wu" <karen.wu@gmail.com>', "Priya Nair <priya@northwind.io>", "Rahul Mehta (CEO) <rahul@x.io>", "Prof. Lindqvist <p@u.edu>",
    "john.smith@acme.com", "<only@addr.io>", "", "Marco <marco@x.io>", "  Ana Ruiz  <ana@x.io>",
])
def test_recipient_first_name_matches_original_regex_behavior(sender):
    assert recipient_first_name(sender) == original_parse_recipient_name(sender)


def test_signature_name_comes_from_settings_not_a_prompt(tmp_path):
    for name in ("Alice", "Bob Jones"):
        llm = RoutingLLM()
        env = make_env([[("classify_email", {})], [("summarize_email", {})], [("draft_reply", {})], [("request_human_review", {})]], llm, user_name=name)
        env.runner.start(make_email())
        draft_call = [c for c in llm.calls if c["schema"].__name__ == "DraftOut"][0]
        assert f"Sign off with the name: {name}" in draft_call["messages"][-1]["content"]
    # and nothing in the code base can block waiting for keyboard input (the original asked for the name at startup)
    for path in (ROOT / "mailmind").rglob("*.py"):
        tree = ast.parse(path.read_text(encoding="utf-8"))
        calls = [n for n in ast.walk(tree) if isinstance(n, ast.Call) and isinstance(n.func, ast.Name) and n.func.id == "input"]
        assert not calls, f"{path} calls input()"


def test_summaries_are_skipped_for_spam_and_promotional():
    for cat in ("spam", "promotional"):
        env = make_env([[("classify_email", {})], [("summarize_email", {})], "done"], RoutingLLM(category=cat, needs_reply=False, urgency="low"))
        r = env.runner.start(make_email())
        assert r.state["summary"] is None and not [c for c in env.llm.calls if c["schema"].__name__ == "SummaryOut"]
        assert ("summarize_email", "denied") in [(t["tool"], t["outcome"]) for t in r.state["trace"]]


# ------------------------------------------------------------------ CLI (the old --test and --fetch)
def cli_settings(tmp_path, **kw):
    base = {"groq_api_key": "x", "user_name": "Me", "db_path": str(tmp_path / "a.sqlite"), "checkpoint_db_path": str(tmp_path / "c.sqlite"),
            "cache_db_path": str(tmp_path / "k.sqlite"), "log_dir": str(tmp_path / "logs")}
    return Settings(_env_file=None, **{**base, **kw})


def test_original_test_emails_run_through_the_cli_without_any_prompt(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(builtins, "input", lambda *a: (_ for _ in ()).throw(AssertionError("the CLI must never prompt")))
    path = str(ROOT / "mailmind" / "evals" / "legacy_test_emails.json")
    assert len(cli.load_email_file(path)) == 4 and cli.load_email_file(path)[0].email_id == "test_001"
    assert cli.main(["process-file", path, "--demo"], cli_settings(tmp_path)) == 0
    out = capsys.readouterr().out
    for subject in ("Contract renewal", "This week in AI", "flash sale", "URGENT: Confidential"):
        assert subject in out
    assert "Reviews page" in out
    assert cli.main(["process-file", path, "--demo"], cli_settings(tmp_path)) == 0  # re-running is idempotent
    from mailmind.store.db import AppStore
    assert len(AppStore(str(tmp_path / "a.sqlite")).list_runs()) == 4


def test_cli_status_export_and_friendly_errors(tmp_path, capsys):
    s = cli_settings(tmp_path)
    cli.main(["process-file", str(ROOT / "mailmind" / "evals" / "legacy_test_emails.json"), "--demo"], s)
    capsys.readouterr()
    assert cli.main(["status", "--demo"], s) == 0 and "pending reviews: 3" in capsys.readouterr().out
    assert cli.main(["export-feedback", "--out", str(tmp_path / "x" / "fb.jsonl"), "--demo"], s) == 0
    assert "REAL email text" in capsys.readouterr().out and (tmp_path / "x" / "fb.jsonl").exists()
    assert cli.main(["process-file", "whatever.json"], cli_settings(tmp_path, groq_api_key=None)) == 2  # no GROQ key and not --demo
    assert "GROQ_API_KEY" in capsys.readouterr().out
    assert cli.main(["fetch", "--n", "3", "--demo"], s) == 0 and "No emails found." in capsys.readouterr().out  # the original's wording


def test_fetch_n_processes_the_last_n_once_and_never_duplicates_with_the_poller(tmp_path):
    env = make_runtime(tmp_path, digest_hour=23)
    for i in range(5):
        env.g.deliver(f"Sender {i} <s{i}@x.io>", f"Subject {i}", "Can you please confirm?")
    runs = cli.fetch_recent(env.svc, env.g, 3)
    assert [r["email_id"] for r in runs] == ["m3", "m4", "m5"]  # the newest 3, oldest first
    assert cli.fetch_recent(env.svc, env.g, 3) and len(env.svc.store.list_runs()) == 3  # fetching again changes nothing
    from mailmind.gmail.parser import parse_message
    env.ob.enqueue("gmail:m5", "new_email", "gmail_history", {"email": parse_message(env.g.get_message("m5"), {env.g.address}).model_dump()}, sender="s4@x.io")
    env.rt.worker.run_once()
    assert len(env.svc.store.list_runs()) == 3  # the poller's event for the same message is recognized as a duplicate


# ------------------------------------------------------------------ logging
def test_logging_creates_missing_directory_and_redacts_addresses(tmp_path):
    log_dir = tmp_path / "does" / "not" / "exist" / "logs"
    assert not log_dir.exists()  # the original crashed at import in exactly this situation
    path = setup_logging(str(log_dir), "INFO")
    setup_logging(str(log_dir), "INFO")  # idempotent: must not duplicate every line
    logging.getLogger("mailmind.test").info("draft saved for priya.nair@northwind.io and %s", "bob@example.org")
    for h in logging.getLogger().handlers:
        h.flush()
    text = path.read_text(encoding="utf-8")
    assert "p***@northwind.io" in text and "b***@example.org" in text and "priya.nair" not in text
    assert text.count("draft saved") == 1
    assert redact("no address here") == "no address here" and redact("a@b.co") == "a***@b.co"
    logging.getLogger().handlers = [h for h in logging.getLogger().handlers if not getattr(h, "_mailmind_handler", False)]


# ------------------------------------------------------------------ the matrix keeps itself honest
def _test_functions(path: Path) -> set[str]:
    return {n.name for n in ast.parse(path.read_text(encoding="utf-8")).body if isinstance(n, ast.FunctionDef)}


def test_parity_matrix_is_complete_and_every_reference_exists():
    data = parity.load()
    feats = data["features"]
    assert [f["id"] for f in feats] == list(range(1, 15))  # all 14 features inventoried in Phase 0, none dropped
    for f in feats:
        assert f["status"] in ("kept", "adapted", "replaced") and f["notes"] and f["tests"] and f["new"]
        for p in f["new"]:
            assert (ROOT / p).exists(), f"feature {f['id']}: missing file {p}"
        for t in f["tests"]:
            file, name = t.split("::")
            assert (ROOT / file).exists() and name in _test_functions(ROOT / file), f"feature {f['id']}: missing test {t}"
    assert data["fixed_defects"] and data["intentionally_removed"]


def test_rendered_parity_document_is_not_stale():
    assert (ROOT / "docs" / "FEATURE_PARITY.md").read_text(encoding="utf-8") == parity.render(parity.load())

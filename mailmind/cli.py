"""Prompt-free command line (replaces the old interactive `main.py --test / --fetch`).

  python -m mailmind.cli process-file mailmind/evals/legacy_test_emails.json --demo     # the old --test mode
  python -m mailmind.cli fetch --n 10                                                   # the old --fetch N (needs Gmail)
  python -m mailmind.cli export-feedback --out data/feedback_eval.jsonl                 # your decisions -> eval data
  python -m mailmind.cli status

Nothing here asks questions: reviews are answered in the web UI (or through the API), exactly like production.
"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Any

from .bootstrap import build_app, demo_settings
from .domain.models import EmailRecord
from .events.outbox import Outbox
from .learning.export import export_feedback
from .logging_config import setup_logging
from .settings import Settings, get_settings
from .store.db import AppStore


def load_email_file(path: str) -> list[EmailRecord]:
    """Accepts the ORIGINAL Mail Mind test_emails.json format ({email_id, sender, subject, body, received_at})."""
    out = []
    for i, raw in enumerate(json.loads(Path(path).read_text(encoding="utf-8"))):
        out.append(EmailRecord(email_id=str(raw.get("email_id", f"file_{i + 1}")), gmail_thread_id=raw.get("thread_id"),
                               sender=raw.get("sender", ""), subject=raw.get("subject", ""), body=raw.get("body", ""),
                               received_at=raw.get("received_at", "")))
    return out


def _row(r: dict[str, Any]) -> str:
    rv = f"review #{r['open_review_id']}" if r.get("open_review_id") else ""
    return f"  {r['subject'][:48]:<48} {str(r.get('category')):<16} {r['status']:<15} {rv}"


def fetch_recent(service: Any, gmail: Any, n: int) -> list[dict[str, Any]]:
    """Process the last N inbox messages once (the old `--fetch N`). Uses the SAME idempotency key as the poller (gmail:<id>),
    so a later poll never processes them again."""
    from .gmail.parser import parse_message

    own = {gmail.get_profile()["emailAddress"].lower()}
    runs = []
    for mid in reversed(gmail.list_messages("in:inbox", n)):  # oldest first
        email = parse_message(gmail.get_message(mid), own)
        if email.flags.is_own_mail or email.flags.is_draft:
            continue
        runs.append(service.process_email(email, "new_email", "cli_fetch", f"gmail:{mid}"))
    return runs


def main(argv: list[str] | None = None, settings: Settings | None = None) -> int:
    ap = argparse.ArgumentParser(prog="mailmind", description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest="cmd", required=True)
    p = sub.add_parser("process-file", help="run emails from a JSON file through the agent (no Gmail needed)")
    p.add_argument("path")
    p.add_argument("--demo", action="store_true")
    p.add_argument("--manual-draft", action="store_true", help="treat each as 'draft a reply' (spam/promotional are still refused)")
    p = sub.add_parser("fetch", help="process the last N inbox emails once")
    p.add_argument("--n", type=int, default=10)
    p.add_argument("--demo", action="store_true")
    p = sub.add_parser("export-feedback", help="write your corrections/confirmations as eval JSONL")
    p.add_argument("--out", required=True)
    p.add_argument("--demo", action="store_true")
    p = sub.add_parser("status")
    p.add_argument("--demo", action="store_true")
    a = ap.parse_args(argv)

    s = settings or get_settings()
    inject = settings is not None  # tests inject paths; a real invocation applies the demo file isolation itself
    if a.demo and not inject:
        s = demo_settings(s)
    setup_logging(s.log_dir, s.log_level)

    if a.cmd == "status":
        st = AppStore(s.db_path)
        runs = st.list_runs(limit=10_000)
        by: dict[str, int] = {}
        for r in runs:
            by[r["status"]] = by.get(r["status"], 0) + 1
        ob = Outbox(st)
        print(f"runs: {by or 'none'}\npending reviews: {len(st.list_reviews('pending'))}\nevent queue: {ob.counts() or 'empty'}\n"
              f"gmail cursor: {(ob.get_cursor(s.gmail_account) or {}).get('history_id', 'not started')}\npaused: {st.is_paused()}")
        return 0
    if a.cmd == "export-feedback":
        rows = export_feedback(AppStore(s.db_path))
        Path(a.out).parent.mkdir(parents=True, exist_ok=True)
        Path(a.out).write_text("".join(json.dumps(r, ensure_ascii=False) + "\n" for r in rows), encoding="utf-8")
        print(f"wrote {len(rows)} labeled email(s) to {a.out}. They contain REAL email text: redact before sharing.")
        return 0

    try:
        service, runtime, _ = build_app(s, demo=a.demo, need_gmail=(a.cmd == "fetch"), apply_demo_paths=not inject)
    except Exception as e:  # noqa: BLE001 - missing key / credentials: say so plainly
        print(f"error: {e}" + ("\n(tip: add --demo to try without keys)" if not a.demo else ""))
        return 2
    if a.cmd == "process-file":
        runs = [service.process_email(e, "manual_draft" if a.manual_draft else "new_email", "cli_file", f"file:{e.email_id}:{'m' if a.manual_draft else 'n'}")
                for e in load_email_file(a.path)]
    else:
        if runtime is None or runtime.gmail is None:
            print("error: Gmail is not available (use --demo, or run `python -m mailmind.gmail.auth` first)")
            return 2
        runs = fetch_recent(service, runtime.gmail, a.n)
        if not runs:
            print("No emails found.")
            return 0
    print(f"{'subject':<50} {'category':<16} {'status':<15}")
    for r in runs:
        print(_row(r))
    waiting = sum(1 for r in runs if r.get("open_review_id"))
    if waiting:
        print(f"\n{waiting} item(s) wait for you in the web UI (Reviews page): streamlit run mailmind/ui/streamlit_app.py")
    return 0


if __name__ == "__main__":
    sys.exit(main())

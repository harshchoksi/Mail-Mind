"""Smoke test: python -m mailmind.classify path/to/emails.json  (list of {sender, subject, body}, e.g. the old test_emails.json)."""
from __future__ import annotations

import json
import sys

from ..domain.models import EmailRecord
from ..llm.provider import GroqLLM
from ..settings import get_settings
from .cache import SqliteCache
from .classifier import ClassificationError, EmailClassifier


def main() -> int:
    if len(sys.argv) != 2:
        print(__doc__)
        return 2
    s = get_settings()
    clf = EmailClassifier(
        GroqLLM(s.groq_api_key, timeout_s=s.llm_timeout_s, max_retries=s.llm_max_retries, reasoning_effort=s.groq_reasoning_effort),
        s, cache=SqliteCache(s.cache_db_path),
    )
    for i, raw in enumerate(json.load(open(sys.argv[1], encoding="utf-8"))):
        email = EmailRecord(email_id=str(raw.get("email_id", i)), sender=raw.get("sender", ""), subject=raw.get("subject", ""),
                            body=raw.get("body", ""), received_at=raw.get("received_at", ""))
        try:
            c = clf.classify(email)
            flag = " [NEEDS HUMAN]" if c.needs_human else ""
            print(f"{email.subject[:50]:50} -> {c.category} / {c.urgency} / conf {c.confidence:.2f}{flag}\n    {c.rationale}")
        except ClassificationError as e:
            print(f"{email.subject[:50]:50} -> FAILED: {e}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

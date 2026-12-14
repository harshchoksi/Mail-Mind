"""python -m mailmind.api [--demo] [--host H] [--port P]"""
from __future__ import annotations

import argparse

import uvicorn

from ..bootstrap import build_app
from ..llm.provider import LLMError
from ..settings import get_settings
from ..logging_config import setup_logging
from .app import create_app


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--demo", action="store_true", help="no API key needed; keyword stand-ins instead of Groq (NOT a real model)")
    ap.add_argument("--host", default=None)
    ap.add_argument("--port", type=int, default=None)
    a = ap.parse_args()
    s = get_settings()
    setup_logging(s.log_dir, s.log_level)
    try:
        service, runtime, demo_gmail = build_app(s, demo=a.demo)
    except (LLMError, FileNotFoundError) as e:
        print(f"error: {e}\n(tip: add --demo to try the UI without a key)")
        return 2
    if a.demo:
        print("*** DEMO MODE: keyword heuristics, not an LLM; a fake in-memory mailbox is polled every 3s. Data goes to data/demo-*.sqlite ***")
    print("proactive layer:", "ON" if runtime else "off (set PROACTIVE_ENABLED=true to poll Gmail)")
    uvicorn.run(create_app(service, service.settings, runtime, demo_gmail), host=a.host or s.api_host, port=a.port or s.api_port)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

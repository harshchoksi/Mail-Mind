"""Logging that cannot crash at import (the original opened logs/app.log before the folder existed) and does not leak addresses."""
from __future__ import annotations

import logging
import re
from logging.handlers import RotatingFileHandler
from pathlib import Path

_ADDR = re.compile(r"([A-Za-z0-9._%+-])[A-Za-z0-9._%+-]*@([A-Za-z0-9-]+(?:\.[A-Za-z0-9-]+)*\.[A-Za-z]{2,})")
_TAG = "_mailmind_handler"


def redact(text: str) -> str:
    """priya.nair@northwind.io -> p***@northwind.io"""
    return _ADDR.sub(r"\1***@\2", text)


class RedactingFilter(logging.Filter):
    def filter(self, record: logging.LogRecord) -> bool:
        record.msg, record.args = redact(record.getMessage()), ()
        return True


def setup_logging(log_dir: str = "logs", level: str = "INFO") -> Path:
    """Idempotent. Creates the log directory if needed; file + console handlers, both redacting email addresses."""
    d = Path(log_dir)
    d.mkdir(parents=True, exist_ok=True)
    root = logging.getLogger()
    for h in [h for h in root.handlers if getattr(h, _TAG, False)]:
        root.removeHandler(h)  # calling twice must not duplicate every line
        h.close()
    fmt = logging.Formatter("%(asctime)s [%(levelname)s] %(name)s: %(message)s")
    for h in (RotatingFileHandler(d / "app.log", maxBytes=5_000_000, backupCount=3, encoding="utf-8"), logging.StreamHandler()):
        h.setFormatter(fmt)
        h.addFilter(RedactingFilter())
        setattr(h, _TAG, True)
        root.addHandler(h)
    root.setLevel(getattr(logging, level.upper(), logging.INFO))
    return d / "app.log"

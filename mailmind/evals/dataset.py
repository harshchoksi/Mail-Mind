from __future__ import annotations

import json
from pathlib import Path

from pydantic import BaseModel

from ..domain.flags import compute_flags
from ..domain.models import EmailFlags, EmailRecord

DEFAULT_DATASET = Path(__file__).parent / "dataset.jsonl"


class Gold(BaseModel):
    category: str
    urgency: str
    needs_reply: bool


class Example(BaseModel):
    id: str
    email: EmailRecord
    gold: Gold
    tags: list[str] = []


def load_dataset(path: Path | str = DEFAULT_DATASET) -> list[Example]:
    out: list[Example] = []
    for line in Path(path).read_text(encoding="utf-8").splitlines():
        if not line.strip():
            continue
        r = json.loads(line)
        flags = EmailFlags(**r["flags"]) if r.get("flags") else compute_flags(r["sender"], r.get("subject", ""), r.get("headers"))
        email = EmailRecord(
            email_id=r["id"], sender=r["sender"], subject=r.get("subject", ""), body=r.get("body", ""),
            received_at=r.get("received_at", ""), flags=flags,
        )
        out.append(Example(id=r["id"], email=email, gold=Gold(**r["gold"]), tags=r.get("tags", [])))
    return out

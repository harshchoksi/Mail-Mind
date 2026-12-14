"""Renders docs/parity.json to docs/FEATURE_PARITY.md.  Run:  python -m mailmind.parity"""
from __future__ import annotations

import json
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SRC, OUT = ROOT / "docs" / "parity.json", ROOT / "docs" / "FEATURE_PARITY.md"


def load() -> dict:
    return json.loads(SRC.read_text(encoding="utf-8"))


def render(data: dict) -> str:
    lines = ["# Feature parity: original Mail Mind vs MailMind-Agentic", "",
             "Generated from `docs/parity.json` (`python -m mailmind.parity`). A test fails if a file or test listed here does not exist.", "",
             "| # | Original feature | Original location | Status | New location | Tests |", "|---|---|---|---|---|---|"]
    for f in data["features"]:
        lines.append(f"| {f['id']} | {f['feature']} | `{f['original']}` | {f['status']} | " + "<br>".join(f"`{p}`" for p in f["new"]) +
                     " | " + "<br>".join(f"`{t}`" for t in f["tests"]) + " |")
    lines += ["", "## Notes per feature", ""] + [f"- **{f['id']}. {f['feature']}**: {f['notes']}" for f in data["features"]]
    lines += ["", "## Original defects fixed", ""] + [f"- {x}" for x in data["fixed_defects"]]
    lines += ["", "## Removed on purpose", ""] + [f"- {x}" for x in data["intentionally_removed"]]
    return "\n".join(lines) + "\n"


if __name__ == "__main__":
    OUT.write_text(render(load()), encoding="utf-8")
    print(f"wrote {OUT}")

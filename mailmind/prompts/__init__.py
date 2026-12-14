from __future__ import annotations

from pathlib import Path

_DIR = Path(__file__).parent


def load_prompt(version_id: str) -> str:
    """Load a versioned prompt, e.g. load_prompt('classify_v1') -> prompts/classify_v1.md."""
    path = _DIR / f"{version_id}.md"
    if not path.exists():
        raise FileNotFoundError(f"unknown prompt version: {version_id}")
    return path.read_text(encoding="utf-8").strip()

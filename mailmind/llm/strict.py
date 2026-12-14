"""Make a pydantic JSON schema acceptable to Groq strict structured outputs.

Strict mode requires every property in `required` and `additionalProperties: false` on every object.
Optional fields must be expressed as nullable (anyOf [X, null]), which pydantic already emits.
"""
from __future__ import annotations

from typing import Any


def _clean(node: Any) -> Any:
    if isinstance(node, list):
        return [_clean(x) for x in node]
    if not isinstance(node, dict):
        return node
    out: dict[str, Any] = {}
    for k, v in node.items():
        if k in ("title", "default"):  # schema keywords; property *names* are handled below
            continue
        if k in ("properties", "$defs", "definitions") and isinstance(v, dict):
            out[k] = {name: _clean(sub) for name, sub in v.items()}
        else:
            out[k] = _clean(v)
    if out.get("type") == "object" or "properties" in out:
        props = out.setdefault("properties", {})
        out["required"] = list(props.keys())
        out["additionalProperties"] = False
    return out


def strictify(schema: dict[str, Any]) -> dict[str, Any]:
    return _clean(schema)

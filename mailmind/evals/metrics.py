from __future__ import annotations

import math
from typing import Any

from ..domain.models import CATEGORIES

FAILED = "FAILED"


def confusion(rows: list[dict[str, Any]], labels: tuple[str, ...] = CATEGORIES) -> dict[str, dict[str, int]]:
    cm = {g: {p: 0 for p in (*labels, FAILED)} for g in labels}
    for r in rows:
        g = r["gold"]["category"]
        p = r["pred"]["category"] if r.get("pred") else FAILED
        cm[g][p if p in cm[g] else FAILED] += 1
    return cm


def per_class(cm: dict[str, dict[str, int]], labels: tuple[str, ...] = CATEGORIES) -> dict[str, dict[str, float]]:
    out = {}
    for c in labels:
        tp = cm[c][c]
        fn = sum(cm[c].values()) - tp
        fp = sum(cm[g][c] for g in labels if g != c)
        prec = tp / (tp + fp) if tp + fp else 0.0
        rec = tp / (tp + fn) if tp + fn else 0.0
        f1 = 2 * prec * rec / (prec + rec) if prec + rec else 0.0
        out[c] = {"precision": prec, "recall": rec, "f1": f1, "support": tp + fn}
    return out


def _p95(xs: list[float]) -> float:
    if not xs:
        return 0.0
    s = sorted(xs)
    return s[min(len(s) - 1, math.ceil(0.95 * len(s)) - 1)]


def _acc(pairs: list[tuple[Any, Any]]) -> float | None:
    return sum(a == b for a, b in pairs) / len(pairs) if pairs else None


def compute_report(rows: list[dict[str, Any]]) -> dict[str, Any]:
    n = len(rows)
    answered = [r for r in rows if r.get("pred")]
    cm = confusion(rows)
    pc = per_class(cm)
    correct = [r for r in answered if r["pred"]["category"] == r["gold"]["category"]]
    conf_rows = [r for r in answered if not r["pred"].get("needs_human", False)]
    flag_rows = [r for r in answered if r["pred"].get("needs_human", False)]

    def acc_of(rs: list[dict[str, Any]]) -> float | None:
        return sum(r["pred"]["category"] == r["gold"]["category"] for r in rs) / len(rs) if rs else None

    lat = [r["latency_s"] for r in answered if r.get("latency_s")]
    errors = [
        {"id": r["id"], "gold": r["gold"]["category"], "pred": r["pred"]["category"] if r.get("pred") else FAILED,
         "rationale": (r["pred"] or {}).get("rationale", r.get("error", "")), "tags": r.get("tags", [])}
        for r in rows
        if not r.get("pred") or r["pred"]["category"] != r["gold"]["category"]
    ]
    return {
        "n": n,
        "failures": n - len(answered),
        "fallbacks": sum(1 for r in rows if r.get("fallback")),
        "accuracy": len(correct) / n if n else 0.0,  # failures count as wrong
        "accuracy_on_answered": len(correct) / len(answered) if answered else 0.0,
        "macro_f1": sum(v["f1"] for v in pc.values()) / len(pc),
        "per_class": pc,
        "confusion": cm,
        "urgency_accuracy": _acc([(r["gold"]["urgency"], r["pred"]["urgency"]) for r in answered if r["pred"].get("urgency")]),
        "needs_reply_accuracy": _acc([(r["gold"]["needs_reply"], r["pred"]["needs_reply"]) for r in answered if "needs_reply" in r["pred"]]),
        "needs_human_rate": (len(flag_rows) / len(answered)) if answered and any("needs_human" in r["pred"] for r in answered) else None,
        "accuracy_when_not_flagged": acc_of(conf_rows),
        "accuracy_when_flagged": acc_of(flag_rows),
        "mean_latency_s": sum(lat) / len(lat) if lat else 0.0,
        "p95_latency_s": _p95(lat),
        "mean_attempts": sum(r.get("attempts", 1) for r in answered) / len(answered) if answered else 0.0,
        "tokens_in": sum(r.get("tokens_in", 0) for r in rows),
        "tokens_out": sum(r.get("tokens_out", 0) for r in rows),
        "errors": errors,
    }


def _pct(x: float | None) -> str:
    return "n/a" if x is None else f"{x * 100:.1f}%"


def render_markdown(reports: dict[str, dict[str, Any]], dataset_size: int) -> str:
    lines = [
        "# MailMind classifier evaluation",
        "",
        f"Dataset: {dataset_size} synthetic, author-labeled emails (indicative only, not production accuracy).",
        "",
        "## Comparison",
        "",
        "| Run | Accuracy | Macro-F1 | Failures | Legacy fallbacks | Urgency acc | needs_reply acc | Flagged for human | p95 latency |",
        "|---|---|---|---|---|---|---|---|---|",
    ]
    for name, r in reports.items():
        lines.append(
            f"| {name} | {_pct(r['accuracy'])} | {r['macro_f1']:.3f} | {r['failures']} | {r['fallbacks']} | "
            f"{_pct(r['urgency_accuracy'])} | {_pct(r['needs_reply_accuracy'])} | {_pct(r['needs_human_rate'])} | {r['p95_latency_s']:.2f}s |"
        )
    for name, r in reports.items():
        lines += ["", f"## {name}", "", "| Class | Precision | Recall | F1 | Support |", "|---|---|---|---|---|"]
        for c, v in r["per_class"].items():
            lines.append(f"| {c} | {v['precision']:.2f} | {v['recall']:.2f} | {v['f1']:.2f} | {v['support']} |")
        cols = list(next(iter(r["confusion"].values())).keys())
        lines += ["", "Confusion matrix (rows = gold, columns = predicted):", "", "| gold \\ pred | " + " | ".join(cols) + " |", "|---|" + "---|" * len(cols)]
        for g, row in r["confusion"].items():
            lines.append(f"| {g} | " + " | ".join(str(row[c]) for c in cols) + " |")
        lines.append("")
        lines.append(f"Accuracy when not flagged for human: {_pct(r['accuracy_when_not_flagged'])}; when flagged: {_pct(r['accuracy_when_flagged'])}. "
                     f"Tokens in/out: {r['tokens_in']}/{r['tokens_out']}.")
        if r["errors"]:
            lines += ["", "Misclassified:", ""]
            for e in r["errors"][:15]:
                lines.append(f"- `{e['id']}` gold={e['gold']} pred={e['pred']} {e['tags'] or ''} - {e['rationale'][:140]}")
    return "\n".join(lines) + "\n"

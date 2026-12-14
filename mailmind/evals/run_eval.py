"""Evaluate the classifier on the labeled dataset.

Examples:
  python -m mailmind.evals.run_eval --models openai/gpt-oss-20b openai/gpt-oss-120b
  python -m mailmind.evals.run_eval --models openai/gpt-oss-20b --legacy-models llama-3.1-8b-instant
"""
from __future__ import annotations

import argparse
import json
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
from pathlib import Path
from typing import Any

from ..classify.cache import NullCache
from ..classify.classifier import ClassificationError, EmailClassifier
from ..llm.provider import GroqLLM, LLMError, StructuredLLM
from ..settings import Settings, get_settings
from .dataset import DEFAULT_DATASET, Example, load_dataset
from .legacy import legacy_classify
from .metrics import compute_report, render_markdown


def run_new(llm: StructuredLLM, model: str, examples: list[Example], settings: Settings, workers: int = 4,
            prompt_version: str = "classify_v1") -> list[dict[str, Any]]:
    clf = EmailClassifier(llm, settings, cache=NullCache(), model=model, prompt_version=prompt_version)

    def one(ex: Example) -> dict[str, Any]:
        base = {"id": ex.id, "gold": ex.gold.model_dump(), "tags": ex.tags}
        try:
            c = clf.classify(ex.email)
            return {**base, "pred": c.model_dump(), "latency_s": c.latency_s, "attempts": c.attempts,
                    "tokens_in": c.tokens_in, "tokens_out": c.tokens_out}
        except ClassificationError as e:
            return {**base, "pred": None, "error": str(e)}

    with ThreadPoolExecutor(max_workers=workers) as pool:
        return list(pool.map(one, examples))


def run_legacy(llm: StructuredLLM, model: str, examples: list[Example], workers: int = 4) -> list[dict[str, Any]]:
    def one(ex: Example) -> dict[str, Any]:
        return {"id": ex.id, "gold": ex.gold.model_dump(), "tags": ex.tags, **legacy_classify(llm, model, ex.email)}

    with ThreadPoolExecutor(max_workers=workers) as pool:
        return list(pool.map(one, examples))


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--dataset", default=str(DEFAULT_DATASET))
    ap.add_argument("--models", nargs="*", default=[], help="models to run with the new classify_v1 prompt")
    ap.add_argument("--legacy-models", nargs="*", default=[], help="models to run with the ORIGINAL Mail Mind prompt")
    ap.add_argument("--limit", type=int, default=None)
    ap.add_argument("--workers", type=int, default=4)
    ap.add_argument("--out", default="evals/results")
    args = ap.parse_args(argv)
    if not args.models and not args.legacy_models:
        args.models = [get_settings().classify_model]

    settings = get_settings()
    try:
        llm = GroqLLM(settings.groq_api_key, timeout_s=settings.llm_timeout_s, max_retries=settings.llm_max_retries,
                      reasoning_effort=settings.groq_reasoning_effort)
    except LLMError as e:
        print(f"error: {e}")
        return 2
    examples = load_dataset(args.dataset)[: args.limit]

    reports, preds = {}, {}
    for m in args.models:
        name = f"{m} | classify_v1"
        print(f"running {name} on {len(examples)} emails...")
        preds[name] = run_new(llm, m, examples, settings, args.workers)
        reports[name] = compute_report(preds[name])
    for m in args.legacy_models:
        name = f"{m} | legacy_v0 (original Mail Mind prompt)"
        print(f"running {name} on {len(examples)} emails...")
        preds[name] = run_legacy(llm, m, examples, args.workers)
        reports[name] = compute_report(preds[name])

    out = Path(args.out) / datetime.now().strftime("%Y%m%d-%H%M%S")
    out.mkdir(parents=True, exist_ok=True)
    (out / "report.json").write_text(json.dumps(reports, indent=2), encoding="utf-8")
    md = render_markdown(reports, len(examples))
    (out / "report.md").write_text(md, encoding="utf-8")
    for name, rows in preds.items():
        safe = "".join(ch if ch.isalnum() else "_" for ch in name)[:80]
        (out / f"predictions_{safe}.jsonl").write_text("\n".join(json.dumps(r) for r in rows), encoding="utf-8")
    print(md)
    print(f"saved to {out}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

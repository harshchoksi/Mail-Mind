import json
from collections import Counter

from mailmind.domain.models import CATEGORIES
from mailmind.evals.dataset import load_dataset
from mailmind.evals.legacy import legacy_classify
from mailmind.evals.metrics import compute_report, confusion, per_class, render_markdown
from mailmind.evals.run_eval import run_legacy, run_new
from mailmind.llm.fake import FunctionLLM, ScriptedLLM

from .conftest import valid_payload


def test_dataset_integrity():
    ex = load_dataset()
    assert len(ex) == 48 and len({e.id for e in ex}) == 48
    assert Counter(e.gold.category for e in ex) == {c: 12 for c in CATEGORIES}
    assert all(e.gold.urgency in ("low", "medium", "high") for e in ex)
    assert sum("hard" in e.tags for e in ex) >= 10 and any("injection" in e.tags for e in ex)
    by_id = {e.id: e for e in ex}
    assert by_id["i09"].email.flags.is_auto_reply and by_id["p01"].email.flags.is_mailing_list


def oracle(examples):
    gold = {e.email.subject: e.gold for e in examples}

    def fn(messages):
        user = messages[-1]["content"]
        subj = user.split("Subject: ", 1)[1].split("\n", 1)[0]
        g = gold[subj]
        return valid_payload(category=g.category, urgency=g.urgency, needs_reply=g.needs_reply, deadline=None)

    return FunctionLLM(fn)


def test_harness_with_oracle_is_perfect(settings):
    ex = load_dataset()
    rows = run_new(oracle(ex), "openai/gpt-oss-20b", ex, settings, workers=2)
    rep = compute_report(rows)
    assert rep["accuracy"] == 1.0 and rep["macro_f1"] == 1.0 and rep["failures"] == 0
    assert rep["urgency_accuracy"] == 1.0 and rep["needs_reply_accuracy"] == 1.0
    assert "Comparison" in render_markdown({"oracle": rep}, len(ex))


def test_metrics_known_confusion():
    def row(g, p):
        return {"id": "x", "gold": {"category": g, "urgency": "low", "needs_reply": False}, "pred": None if p is None else {"category": p, "urgency": "low", "needs_reply": False}}

    rows = [row("spam", "spam"), row("spam", "promotional"), row("promotional", "promotional"), row("informational", None)]
    cm = confusion(rows)
    assert cm["spam"]["promotional"] == 1 and cm["informational"]["FAILED"] == 1
    pc = per_class(cm)
    assert pc["spam"]["recall"] == 0.5 and pc["spam"]["precision"] == 1.0
    assert pc["promotional"]["precision"] == 0.5 and pc["promotional"]["recall"] == 1.0
    rep = compute_report(rows)
    assert rep["accuracy"] == 0.5 and rep["failures"] == 1 and len(rep["errors"]) == 2


def test_failures_counted_not_hidden(settings):
    ex = load_dataset()[:3]
    llm = ScriptedLLM([valid_payload(category="x"), valid_payload(category="x")] + [valid_payload()] * 4)
    rows = run_new(llm, "openai/gpt-oss-20b", ex, settings, workers=1)
    rep = compute_report(rows)
    assert rep["failures"] == 1 and rep["n"] == 3


def test_legacy_reproduces_silent_fallback():
    ex = load_dataset()[0]
    bad = legacy_classify(ScriptedLLM(["totally not json"]), "m", ex.email)
    assert bad["pred"]["category"] == "informational" and bad["fallback"] is True
    good = legacy_classify(ScriptedLLM(['{"category": "spam", "reason": "r"}']), "m", ex.email)
    assert good["pred"]["category"] == "spam" and good["fallback"] is False
    rows = run_legacy(ScriptedLLM(["nope"] * 5), "m", load_dataset()[:5], workers=1)
    assert compute_report(rows)["fallbacks"] == 5


def test_dataset_file_is_valid_jsonl():
    from mailmind.evals.dataset import DEFAULT_DATASET

    for line in DEFAULT_DATASET.read_text(encoding="utf-8").splitlines():
        json.loads(line)

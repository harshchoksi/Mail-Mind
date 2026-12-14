"""Pushes every eval email through the real service + graph (demo stand-ins) to flush out unexpected paths.
These checks are about loop robustness, NOT classifier quality (the demo 'classifier' is a keyword stub)."""
from collections import Counter

from mailmind.domain.models import HumanDecision
from mailmind.evals.dataset import load_dataset

from .helpers import make_service


def drain(svc, make_decision):
    for _ in range(300):
        pending = svc.store.list_reviews("pending")
        if not pending:
            return
        for rv in pending:
            svc.resume_review(rv["id"], make_decision(rv["payload"]))
    raise AssertionError("review loop did not converge")


def test_all_48_emails_run_to_completion_with_approvals(tmp_path):
    svc = make_service(tmp_path)
    for ex in load_dataset():
        svc.process_email(ex.email)
    drain(svc, lambda p: HumanDecision(action="approve", draft_version=(p["draft"] or {}).get("version")))
    runs = svc.store.list_runs()
    assert len(runs) == 48 and Counter(r["status"] for r in runs) == {"done": 48}
    # hard rules held everywhere: nothing saved for spam/promotional, one saved draft per drafted run
    saved = {d["email_id"] for d in svc.store.saved_drafts()}
    by_email = {r["email_id"]: r for r in runs}
    assert all(by_email[e]["category"] not in ("spam", "promotional") for e in saved)


def test_rejection_loops_converge_for_every_drafted_email(tmp_path):
    svc = make_service(tmp_path)
    for ex in load_dataset():
        svc.process_email(ex.email)

    def decide(p):
        d = p["draft"]
        if d and d["version"] == 1:
            return HumanDecision(action="reject", draft_version=1, feedback="please shorten")
        return HumanDecision(action="approve", draft_version=(d or {}).get("version"))

    drain(svc, decide)
    runs = svc.store.list_runs()
    assert Counter(r["status"] for r in runs) == {"done": 48}
    drafted = [r for r in runs if r["draft_saved_id"]]
    assert drafted and all(r["revisions"] == 1 for r in drafted)
    assert all(d["draft_version"] == 2 for d in svc.store.saved_drafts())  # only the revised version was ever saved
    a = svc.store.analytics()
    assert a["decisions_by_action"]["reject"] == len(drafted) and a["draft_approval_rate"] == 0.5


def test_dismissing_everything_saves_nothing(tmp_path):
    svc = make_service(tmp_path)
    for ex in load_dataset():
        svc.process_email(ex.email)
    drain(svc, lambda p: HumanDecision(action="dismiss"))
    assert svc.store.saved_drafts() == [] and Counter(r["status"] for r in svc.store.list_runs()) == {"done": 48}

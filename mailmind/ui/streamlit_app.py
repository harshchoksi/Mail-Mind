"""MailMind approval inbox. Run:  streamlit run mailmind/ui/streamlit_app.py   (API must be running)."""
from __future__ import annotations

from datetime import date, timedelta

import pandas as pd
import streamlit as st

from mailmind.ui import api_client
from mailmind.ui.api_client import ApiError

CATEGORIES = ["action-required", "informational", "promotional", "spam"]
st.set_page_config(page_title="MailMind", page_icon="✉️", layout="wide")


def client():
    if "api" not in st.session_state:
        st.session_state["api"] = api_client.make_client()
    return st.session_state["api"]


def flash(kind: str, msg: str) -> None:
    st.session_state["flash"] = (kind, msg)


def show_flash() -> None:
    f = st.session_state.pop("flash", None)
    if f:
        getattr(st, f[0])(f[1])


def decide(review_id: int, decision: dict, ok_msg: str) -> None:
    try:
        res = client().resume(review_id, decision)
    except ApiError as e:
        st.error(f"Could not apply your decision: {e.detail}")
        return
    run = res["run"]
    extra = " A new review is waiting for you." if res.get("next_review_id") else ""
    flash("success", f"{ok_msg} Run status: {run['status']}.{extra}")
    st.rerun()


# --------------------------------------------------------------------------- pages
def page_reviews() -> None:
    api = client()
    show_flash()
    reviews = api.reviews()
    if not reviews:
        st.info("No pending reviews. New emails will appear here when the agent needs you.")
        return
    ids = [r["id"] for r in reviews]
    by_id = {r["id"]: r for r in reviews}

    def label(i: int) -> str:
        p = by_id[i]["payload"]
        flag = "⚠ " if p["classification"].get("needs_human") else ""
        return f"#{i} {flag}{p['classification']['category']} · {p['email']['subject'][:45]}"

    rid = st.selectbox("Pending reviews", ids, format_func=label, key="review_select")
    rev = by_id[rid]
    p = rev["payload"]
    c, draft = p["classification"], p.get("draft")

    left, right = st.columns(2)
    with left:
        st.subheader("Email")
        st.markdown(f"**From:** {p['email']['sender']}  \n**Subject:** {p['email']['subject']}  \n**Received:** {p['email'].get('received_at', '')}")
        st.text_area("Body", p["email"]["body"], height=260, disabled=True, key=f"body-{rid}")
        st.markdown(f"**Classified as** `{c['category']}` · urgency `{c['urgency']}` · confidence `{c['confidence']:.2f}`"
                    + (" · **human override**" if c.get("human_override") else ""))
        st.caption(f"Model rationale: {c['rationale']}")
        if p.get("summary"):
            st.markdown(f"**Summary:** {p['summary']}")
        for f in p["risk_flags"]:
            st.warning(f)
        st.caption(f"Planner note: {p['planner_rationale']}")
    with right:
        edited = None
        if draft:
            st.subheader(f"Draft reply (v{draft['version']}, {draft['source']})")
            edited = st.text_area("Edit the draft if needed", draft["body"], height=260, key=f"draft-{rid}-{draft['version']}")
        else:
            st.subheader("Confirm the classification")
            st.caption("No draft yet: the classifier flagged this email for your confirmation.")
        feedback = st.text_area("Feedback for a rewrite (used by Reject)", key=f"fb-{rid}", height=70) if draft else ""

        ver = {"draft_version": draft["version"]} if draft else {}
        changed = bool(draft and edited is not None and edited.strip() != draft["body"].strip())
        approve_label = ("Approve my edited version" if changed else "Approve draft") if draft else "Confirm classification"
        if st.button(approve_label, type="primary", key="approve"):
            if changed:
                decide(rid, {"action": "edit_approve", "edited_body": edited, **ver}, "Saved your edited draft.")
            else:
                decide(rid, {"action": "approve", **ver}, "Approved." if draft else "Classification confirmed.")
        if draft and st.button("Reject and rewrite", key="reject"):
            if not feedback.strip():
                st.error("Please write feedback so the rewrite knows what to change.")
            else:
                decide(rid, {"action": "reject", "feedback": feedback, **ver}, "Sent back for a rewrite.")

        st.divider()
        a, b = st.columns(2)
        with a:
            new_cat = st.selectbox("Correct the category", [x for x in CATEGORIES if x != c["category"]], key="reassign_cat")
            if st.button("Reassign category", key="reassign"):
                decide(rid, {"action": "reassign_category", "new_category": new_cat, **ver}, f"Category changed to {new_cat}.")
        with b:
            until = st.date_input("Snooze until", date.today() + timedelta(days=1), key="snooze_until")
            if st.button("Snooze", key="snooze"):
                decide(rid, {"action": "snooze", "snooze_until": str(until)}, "Snoozed.")
        if st.button("Dismiss (no reply needed)", key="dismiss"):
            decide(rid, {"action": "dismiss"}, "Dismissed.")


def page_runs() -> None:
    api = client()
    show_flash()
    status = st.selectbox("Filter by status", ["all", "awaiting_human", "done", "escalated", "failed", "superseded"], key="run_filter")
    runs = api.runs(None if status == "all" else status)
    if not runs:
        st.info("No runs yet.")
        return
    df = pd.DataFrame(runs)[["thread_id", "status", "category", "urgency", "sender", "subject", "status_reason", "updated_at"]]
    st.dataframe(df, use_container_width=True, hide_index=True)
    tid = st.selectbox("Inspect a run", [r["thread_id"] for r in runs], key="inspect_run")
    view = api.thread(tid)
    run, state = view["run"], view["state"]
    st.markdown(f"**{run['subject']}** · status `{run['status']}`" + (f" · reason `{run['status_reason']}`" if run["status_reason"] else ""))
    if run["status"] in ("escalated", "failed"):
        st.error("The agent stopped and needs your attention. Review the trace below, then reprocess if appropriate.")
    st.markdown("**Decision trace** (what the agent did and why)")
    if state["trace"]:
        st.dataframe(pd.DataFrame(state["trace"])[["step", "tool", "outcome", "rationale", "message"]], use_container_width=True, hide_index=True)
    c1, c2 = st.columns(2)
    with c1:
        if st.button("Reprocess", key="reprocess"):
            _reprocess(run["email_id"], "new_email")
    with c2:
        if st.button("Draft a reply anyway", key="manual_draft"):
            _reprocess(run["email_id"], "manual_draft")


def _reprocess(email_id: str, trigger: str) -> None:
    try:
        res = client().reprocess(email_id, trigger)
    except ApiError as e:
        st.error(e.detail)
        return
    if trigger == "manual_draft" and res.get("category") in ("spam", "promotional"):
        # same rule as the original Mail Mind: "That email is spam: no reply needed"
        flash("warning", f"That email is {res['category']}: no reply needed, so no draft was created.")
    else:
        flash("success", f"Started a new run: {res['thread_id']} ({res['status']}).")
    st.rerun()


def page_history() -> None:
    rows = client().decisions()
    if not rows:
        st.info("No decisions recorded yet.")
        return
    st.caption("Every decision is stored as labeled feedback for the learning step.")
    st.dataframe(pd.DataFrame(rows)[["created_at", "action", "predicted_category", "new_category", "feedback", "edit_ratio", "email_id"]],
                 use_container_width=True, hide_index=True)


def pct(x) -> str:
    return "n/a" if x is None else f"{x * 100:.0f}%"


def page_analytics() -> None:
    a = client().analytics()
    c1, c2, c3, c4 = st.columns(4)
    c1.metric("Runs", a["runs_total"])
    c2.metric("Draft approval rate", pct(a["draft_approval_rate"]))
    c3.metric("Edited before approval", pct(a["draft_edit_rate"]))
    c4.metric("Flagged for human", pct(a["needs_human_rate"]))
    st.caption("Approval and correction rates reflect your decisions, a proxy for quality, not a labeled accuracy score.")
    for title, key in (("Runs by status", "runs_by_status"), ("Runs by category", "runs_by_category"), ("Decisions by action", "decisions_by_action")):
        if a[key]:
            st.markdown(f"**{title}**")
            st.bar_chart(pd.Series(a[key]))
    if a["classifier_corrections"]:
        st.markdown("**How often you corrected the classifier, by predicted category**")
        st.dataframe(pd.DataFrame(a["classifier_corrections"]).T, use_container_width=True)


def page_drafts() -> None:
    api = client()
    show_flash()
    rows = api.drafts()
    st.caption("Approved replies are saved as DRAFTS (MailMind never sends). Your text is stored locally first, then pushed to Gmail.")
    if not rows:
        st.info("No saved drafts yet.")
        return
    icon = {"synced": "✅ in Gmail Drafts", "pending_sync": "⏳ waiting to sync", "sync_failed": "⚠ not in Gmail", "local": "💾 local only"}
    for d in rows:
        status = d.get("sync_status", "local")
        with st.expander(f"{icon.get(status, status)} · {d['subject']}  →  {d['to_addr']}"):
            st.text(d["body"])
            if d.get("sync_error"):
                st.error(d["sync_error"])
            if status in ("pending_sync", "sync_failed"):
                if st.button("Retry sync", key=f"sync-{d['draft_id']}"):
                    try:
                        res = api.sync_draft(d["draft_id"])
                        flash("success" if res["sync_status"] == "synced" else "error", f"Sync status: {res['sync_status']}. {res.get('sync_error') or ''}")
                    except ApiError as e:
                        flash("error", e.detail)
                    st.rerun()


def page_learning() -> None:
    api = client()
    show_flash()
    L = api.learning()
    if not L["configured"]:
        st.info("Learning is switched off in the configuration (LEARNING_ENABLED=false).")
    st.caption("The agent uses your past corrections and edits as short examples when classifying and drafting. "
               "Nothing is ever shared with the planner. You can pause it or forget anything below.")
    if L["paused"]:
        st.warning("Learning is PAUSED: your history is kept but not used.")
        if st.button("Resume learning", key="learn_resume"):
            api.learning_resume()
            st.rerun()
    elif L["configured"] and st.button("Pause learning", key="learn_pause"):
        api.learning_pause()
        st.rerun()
    items = L["corrections"] + L["edits"] + L["notes"]
    if not items:
        st.info("Nothing learned yet. Corrections (Reassign category), edits and rewrite requests will show up here.")
        return
    for title, key in (("Category corrections", "corrections"), ("Edits you made to drafts", "edits"), ("Rewrite requests", "notes")):
        if L[key]:
            st.markdown(f"**{title}**")
            st.dataframe(pd.DataFrame(L[key])[["decision_id", "created_at", "sender", "subject", "predicted", "corrected_to", "feedback"]],
                         use_container_width=True, hide_index=True)
    pick = st.selectbox("Forget one item (by decision id)", [i["decision_id"] for i in items], key="forget_pick")
    if st.button("Forget this", key="forget_one"):
        try:
            api.forget(pick)
            flash("success", f"Forgot decision {pick}.")
        except ApiError as e:
            flash("error", e.detail)
        st.rerun()
    sure = st.checkbox("I understand this removes everything the agent has learned", key="forget_confirm")
    if st.button("Forget everything", key="forget_all", disabled=not sure):
        flash("success", f"Forgot {api.learning_forget_all()['forgotten']} item(s).")
        st.rerun()


def page_submit() -> None:
    api = client()
    show_flash()
    st.caption("Feed an email to the agent manually (testing). In production, new mail triggers the agent by itself (Phase 5).")
    samples = api.samples()
    pick = st.selectbox("Sample emails", range(len(samples)), format_func=lambda i: f"{samples[i]['email_id']} · {samples[i]['subject'][:60]}", key="sample_pick")
    if st.button("Process this email", key="process_sample"):
        try:
            res = api.process(samples[pick])
        except ApiError as e:
            st.error(e.detail)
            return
        flash("success", f"{'Already processed: ' if res.get('duplicate') else ''}run {res['thread_id']} → {res['status']}")
        st.rerun()


def page_activity() -> None:
    api = client()
    show_flash()
    p = api.poller()
    if not p.get("enabled"):
        st.info("Proactive mode is off, so nothing is watching your mailbox. Set PROACTIVE_ENABLED=true (or run with --demo).")
    else:
        cur = p.get("cursor") or {}
        c1, c2, c3 = st.columns(3)
        c1.metric("Gmail historyId cursor", cur.get("history_id") or "not bootstrapped")
        c2.metric("Last poll", (cur.get("last_poll_at") or "never")[:19])
        c3.metric("New events (last poll)", cur.get("last_new_events", 0))
        if cur.get("last_error"):
            st.error(f"Last poll failed: {cur['last_error']} (the cursor did not advance, so nothing is lost; it retries on the next tick)")
        if cur.get("last_resync_at"):
            st.warning(f"Gmail expired the cursor; a bounded resync ran at {cur['last_resync_at'][:19]}.")
        st.caption(f"Event worker running: {p.get('worker_running')}")
        if p.get("jobs"):
            st.dataframe(pd.DataFrame(p["jobs"]), use_container_width=True, hide_index=True)
        if st.button("Poll now", key="poll_now"):
            try:
                r = api.poll_now()
                flash("success", f"Polled: {r.get('new_events', 0)} new event(s).")
            except ApiError as e:
                flash("error", e.detail)
            st.rerun()
    if p.get("events"):
        st.markdown("**Event queue**  " + "  ".join(f"`{k}`: {v}" for k, v in sorted(p["events"].items())))
    status = st.selectbox("Show events", ["all", "pending", "processing", "done", "skipped", "failed"], key="event_filter")
    evs = api.events(None if status == "all" else status)
    if evs:
        st.dataframe(pd.DataFrame(evs)[["id", "type", "status", "attempts", "skip_reason", "last_error", "created_at", "key"]],
                     use_container_width=True, hide_index=True)
        retryable = [e["id"] for e in evs if e["status"] in ("failed", "skipped")]
        if retryable:
            rid = st.selectbox("Retry an event", retryable, key="retry_pick")
            if st.button("Retry", key="retry_event"):
                try:
                    api.retry_event(rid)
                    flash("success", f"Event {rid} re-queued.")
                except ApiError as e:
                    flash("error", e.detail)
                st.rerun()
    st.markdown("**Notifications**")
    notes = api.notifications()
    st.dataframe(pd.DataFrame(notes)[["created_at", "kind", "title", "sent_at"]], use_container_width=True, hide_index=True) if notes else st.caption("None yet.")
    for d in api.digests()[:3]:
        with st.expander(f"Digest {d['date']}"):
            st.text(d["text"])


def page_demo_inbox() -> None:
    api = client()
    show_flash()
    st.caption("Demo mailbox: mail you deliver here is found by the background poller within a few seconds, exactly like real Gmail mail.")
    sender = st.text_input("From", "Priya Nair <priya@northwind.io>", key="demo_from")
    subject = st.text_input("Subject", "Need the report", key="demo_subject")
    body = st.text_area("Body", "Can you send the Q3 report by tomorrow? Please confirm.", key="demo_body")
    if st.button("Deliver to demo inbox", key="demo_deliver"):
        try:
            api.demo_deliver(sender, subject, body)
            flash("success", "Delivered. Watch the Activity page, then Reviews.")
        except ApiError as e:
            flash("error", e.detail)
        st.rerun()
    st.markdown("**Drafts now in the demo Gmail (Drafts folder)**")
    try:
        drafts = api.demo_drafts()
    except ApiError:
        drafts = []
    for d in drafts:
        with st.expander(f"{d['subject']}  →  {d['to']}  (thread {d['thread_id']})"):
            st.text(d["body"])
    if not drafts:
        st.caption("None yet: approve a review and the draft appears here, exactly as it would in real Gmail.")


PAGES = {"Reviews": page_reviews, "Activity": page_activity, "Runs & trace": page_runs, "History": page_history,
         "Learning": page_learning, "Analytics": page_analytics, "Saved drafts": page_drafts, "Submit email": page_submit}


def main() -> None:
    api = client()
    try:
        h = api.health()
    except ApiError as e:
        st.error(f"Cannot reach the MailMind API. Start it with `python -m mailmind.api`. ({e.detail})")
        return
    st.sidebar.title("✉️ MailMind")
    if h["demo"]:
        st.sidebar.warning("DEMO MODE: keyword stand-ins, not a real model.")
    pages = list(PAGES) + (["Demo inbox"] if h["demo"] else [])
    page = st.sidebar.radio("Page", pages, key="page")
    st.sidebar.divider()
    if h["paused"]:
        st.sidebar.error("Agent is PAUSED")
        if st.sidebar.button("Resume agent", key="unpause"):
            api.unpause()
            st.rerun()
    elif st.sidebar.button("Pause agent (kill switch)", key="pause"):
        api.pause()
        st.rerun()
    st.header(page)
    (page_demo_inbox if page == "Demo inbox" else PAGES[page])()


main()

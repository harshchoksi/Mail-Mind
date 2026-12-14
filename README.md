# MailMind-Agentic

An email agent that watches your Gmail, triages every new message with an LLM, drafts replies for the ones that need them, and
**waits for your approval** before saving anything. It never sends mail. It learns from your corrections and edits, and you can see,
pause or erase what it learned.

## Start here
```
pip install -r requirements.txt
python -m pytest                                  # 212 tests, no network, no keys needed

# 1) Try everything with NO keys (keyword stand-ins, a fake mailbox, clearly bannered):
python -m mailmind.api --demo                     # terminal 1
streamlit run mailmind/ui/streamlit_app.py        # terminal 2 -> http://localhost:8501  (use the "Demo inbox" page)

# 2) Real use:
cp .env.example .env                              # add GROQ_API_KEY, USER_NAME, TIMEZONE
python -m mailmind.classify mailmind/evals/legacy_test_emails.json     # live smoke test of the classifier
python -m mailmind.evals.run_eval --models openai/gpt-oss-20b openai/gpt-oss-120b   # real accuracy numbers on 48 emails
python -m mailmind.gmail.auth                     # one-time Gmail consent (browser)
# set PROACTIVE_ENABLED=true in .env, then run the two commands from step 1 without --demo
```
Documents: `docs/FEATURE_PARITY.md` (all 14 original features, each tied to a test), `docs/MIGRATION.md`, `docs/graph.mmd` (the loop).

## How it fits together
```
Gmail History API -> parse -> durable outbox -> worker -> MailMindService -> LangGraph decision loop (planner LLM + guards)
 scheduler (follow-ups, stale reviews, digest) ---^                              |  classify -> summarize -> draft -> HUMAN REVIEW
 FastAPI  <--  Streamlit UI (Reviews, Activity, Learning, Analytics, Saved drafts)   -> save as Gmail DRAFT (never send)
```
* **The planner never sees email text** (quarantined LLM); tools read the email in isolated calls; safety rules run in code.
* **Local first**: your approved text is stored in SQLite before Gmail is touched, so an outage can never lose it.
* **Everything is idempotent and restart-safe**: durable queue, unique keys, leases, atomic claims.

## Not verified yet (needs YOUR keys / accounts; everything else is tested)
1. Live Groq calls: classifier structured output, planner tool-calling with `openai/gpt-oss-120b`, `reasoning_effort`.
2. Live Gmail: OAuth, History API responses, `drafts.create` threading, `drafts.list q=rfc822msgid:` (used only for crash recovery).
3. The Docker files (`docker compose up --build`) were written but never run.
4. Real classifier accuracy: the 48-email set is synthetic and author-labeled; add your own (`cli export-feedback` helps).

---
## Details by phase

Provider: Groq. Default classifier model: `openai/gpt-oss-20b` (strict JSON-schema output).

## Setup
    pip install -r requirements.txt
    cp .env.example .env        # add GROQ_API_KEY
    python -m pytest -q         # 212 tests, fully mocked, no network

## Try it on the old sample emails
    python -m mailmind.classify path/to/test_emails.json

## Evaluate (needs your key; this is where real accuracy numbers come from)
    python -m mailmind.evals.run_eval --models openai/gpt-oss-20b openai/gpt-oss-120b
    # before/after vs the ORIGINAL Mail Mind prompt (swap in any model id listed at console.groq.com/docs/models):
    python -m mailmind.evals.run_eval --models openai/gpt-oss-20b --legacy-models <model-id>

Reports land in `evals/results/<timestamp>/` (`report.md`, `report.json`, per-email predictions).
The 48-email dataset is synthetic and author-labeled: add your own redacted emails to
`mailmind/evals/dataset.jsonl` before trusting the numbers for your mailbox.

## Design notes
- No silent fallback: invalid output after one repair retry raises `ClassificationError`.
- `needs_human = LLM flag OR confidence < CONFIDENCE_THRESHOLD`; cache stores raw LLM output so thresholds re-apply.
- Email text is wrapped in `<untrusted_email>` tags, delimiter-stripped and truncated.
- Groq limitation: structured outputs and tool use cannot be combined in one request, so the Phase 3 planner
  (tools) and this classifier (schema) stay separate calls.


## Phase 3: the decision loop (`mailmind/graph/`)
    seed -> agent -> policy_guard -> tools -> agent ... -> finish_guard -> END      (diagram: docs/graph.mmd)
                          \-> escalate -> END

- **agent**: LLM planner (`openai/gpt-oss-120b` via langchain-groq) picks ONE tool per step; replying with no tool call means "finished".
- **policy_guard** (code, not prompt): step cap, token budget, repeat/no-progress detection, violation and tool-failure caps,
  and per-tool preconditions (e.g. `save_draft` is refused without explicit human approval of the current draft version).
- **finish_guard**: the planner may only stop in a legal end state; otherwise it is nudged, then escalated.
- **Human-in-the-loop**: `request_human_review` calls `interrupt()`; resume with `AgentRunner.resume(thread_id, decision)`.
  Decisions: approve, edit_approve, reject(+feedback), reassign_category, snooze, dismiss. Stale approvals are rejected.
- **Quarantined planner**: it sees only structured facts (flags, category, counts), never email text, rationale or human feedback,
  so prompt injection in an email cannot steer it. Tools read the email in isolated LLM calls.
- **Persistence**: `make_sqlite_checkpointer(path)`; a pending review survives a process restart (tested).
- **Draft-only**: there is no send tool. `DraftStore` is a port; the in-memory adapter is used until the Gmail adapter lands (Phase 6).


Untested against live services: the real ChatGroq tool-calling round trip with gpt-oss-120b.


## Phase 4: API + approval UI
Try it with no key (keyword stand-ins, clearly bannered, data in `data/demo-*.sqlite`):

    python -m mailmind.api --demo                       # terminal 1
    streamlit run mailmind/ui/streamlit_app.py          # terminal 2 -> http://localhost:8501  (Submit email -> Reviews)

Real mode: put `GROQ_API_KEY` in `.env`, then run the same commands without `--demo`.
Docker: `docker compose up --build` (written, not executed in the build sandbox).

**API** (`mailmind/api/app.py`; optional `X-API-Token` guard; binds to localhost by default)
`GET /reviews` | `POST /reviews/{id}/resume` | `GET /runs` | `GET /threads/{thread_id}` | `POST /emails/process` |
`POST /emails/{email_id}/reprocess` | `POST /control/pause|resume` | `GET /decisions` | `GET /analytics` | `GET /drafts` | `GET /health`

**Guarantees** (all tested): at most one open review per thread; resume uses an atomic claim, so double-clicks and double-resumes
get 409; stale approvals (wrong `draft_version`) are refused before the agent runs; a newer run supersedes a waiting one;
a failed resume releases the review for retry; pending reviews survive restarts; duplicate events are deduplicated;
the kill switch blocks new runs but never blocks human decisions. Every decision is stored as labeled feedback
(`decisions` table: action, predicted category, edit ratio, feedback, time-to-decide).

**UI**: Reviews (email + editable draft side by side; approve / edit-and-approve / reject-with-feedback / reassign / snooze / dismiss),
Runs & trace (escalated and failed runs with the full decision trace, reprocess, "Draft a reply anyway"), History, Analytics,
Saved drafts, Submit email. Drafts stay LOCAL until the Gmail adapter (Phase 6).


## Phase 5: the agent starts itself
```
Gmail History API --poll--> [parse + filter] --> DURABLE OUTBOX (sqlite, unique key) --> worker --> MailMindService.process_email
   (cursor = last historyId)        ^ cursor advances only AFTER events are stored          |            -> review/notification events
Scheduler: follow-ups, stale reviews, daily digest ------enqueue (idempotent keys)---------+
```
**Try it with no Gmail**: `python -m mailmind.api --demo` and open the *Demo inbox* page: mail you deliver is found by the
background poller within ~3s and triaged on its own, then appears in *Reviews* with a notification on *Activity*.

**Real Gmail** (read-only scope for now):
1. Google Cloud Console: enable the Gmail API, create an OAuth *Desktop app* client, save it as `credentials/credentials.json`.
2. `python -m mailmind.gmail.auth` once (opens a browser; writes `credentials/token.json`).
3. Set `PROACTIVE_ENABLED=true` (and `TIMEZONE=...`) in `.env`, then `python -m mailmind.api`.

**How the History API is used**: the first run records the mailbox's current `historyId` (no backfill unless `BACKFILL_MAX>0`).
Every poll asks only for `messageAdded` changes in INBOX since the cursor, pages through them, fetches just those messages,
enqueues one event each (`gmail:<message_id>`), and only then advances the cursor. If Gmail answers 404 (cursor too old; history
is typically kept about a week but sometimes much less) a bounded resync triages the recent inbox again, taking the new cursor
BEFORE listing so nothing arriving mid-resync is missed; already-seen messages dedupe by key.

**Guarantees (all tested against a fake Gmail with the same cursor semantics)**: no mail lost if the process dies at any point
(durable outbox, cursor-after-enqueue); no duplicate runs on replay (unique keys at two layers); transient Gmail errors never
advance the cursor; failed events retry with exponential backoff and then park as `failed` for a manual Retry in the UI;
a worker that dies mid-event is recovered after its lease; parallel workers never process an event twice; the kill switch holds
new mail but not notifications; your own mail is never processed; a noisy sender is capped; an hourly run budget defers (never drops)
excess mail; notifications are held during quiet hours (triage still runs); follow-ups are cancelled if you already replied and are
retried, not guessed, if Gmail is unreachable.

**Known limits (be aware)**: it polls (no Pub/Sub push yet); `messageAdded` + INBOX only catches mail that is in INBOX when it
arrives, so mail a Gmail filter moves into INBOX later is not seen; task due dates are the free text found in the email (not parsed);
Slack gets plain-text webhook messages, not interactive buttons; Gmail drafts are still local until Phase 6.
**Not verified live**: everything Gmail-facing was tested against a fake and a stubbed googleapiclient, never a real account.


## Phase 6: real Gmail drafts, learning, parity
**Drafts**: approved replies become real Gmail drafts with `threadId`, `In-Reply-To`, `References` and a matching Subject (Gmail's
threading rules). LOCAL FIRST: the text is saved in SQLite, then pushed. Gmail down -> status `pending_sync` + a retry event with
backoff; permission problem -> `sync_failed` + a notification + a **Retry sync** button (Saved drafts page). Each draft carries a
deterministic Message-ID and is looked up before creating, so a crash cannot produce duplicates. Unsent drafts are never mistaken
for new mail, thread context, or "you already replied". Header injection from email content is neutralized. A test guarantees the
code has no send path.

**Learning** (`/learning`, Learning page): your category corrections, draft edits and rewrite requests become short, sanitized
examples in the classifier and drafter prompts (user message only; never the system prompt, never the planner). Same-sender
corrections come first; a "this sender -> X, N times" line appears only when the data is consistent. Pause it, forget one item, or
forget everything; forgotten items are also excluded from `cli export-feedback`, which turns your decisions into eval rows.
Forgetting does not rewrite history: the Decisions list and Analytics still count past decisions.
The eval harness never uses learning, so accuracy numbers stay comparable over time.

**CLI** (`python -m mailmind.cli ...`): `process-file`, `fetch --n`, `export-feedback`, `status`. No prompts.
**Logging**: auto-creates `logs/`, rotates, redacts email addresses (`p***@domain`).

# Migrating from the original Mail Mind

There is no data to migrate: the original kept nothing between runs. Install fresh; the full feature-by-feature comparison is in
`FEATURE_PARITY.md`.

## Files
| Original | Now |
|---|---|
| `main.py` (prompts for your name, `--test`, `--fetch N`) | `python -m mailmind.api` + `streamlit run mailmind/ui/streamlit_app.py`; batch use: `python -m mailmind.cli process-file / fetch` |
| `config.py` | `mailmind/settings.py` (+ `.env`), `mailmind/logging_config.py` |
| `graph/graph.py`, `graph/state.py` | `mailmind/graph/` (planner loop, policy guard, finish guard, tools, state) |
| `agents/filter_agent.py` | `mailmind/classify/classifier.py` + `prompts/classify_v1.md` |
| `agents/summarize_agent.py`, `agents/response_agent.py` | tools in `mailmind/graph/tools.py` + `prompts/summarize_v1.md`, `draft_v1.md` |
| `interaction/select_node.py`, `review_node.py` | the Streamlit **Reviews** page + `request_human_review` (LangGraph `interrupt()`) |
| `tools/gmail_reader.py` | `mailmind/gmail/` (auth, API wrapper, parser, History-API poller) |
| `tools/gmail_sender.py` | `mailmind/gmail/drafts.py` (drafts only) |
| `test_emails.json` | `mailmind/evals/legacy_test_emails.json` (+ a labeled 48-email eval set) |

## Configuration
| Original `.env` | Now |
|---|---|
| `OPENROUTER_API_KEY` | `GROQ_API_KEY` |
| `DEFAULT_FILTER_MODEL` | `CLASSIFY_MODEL` (and `SUMMARIZE_MODEL`, optional) |
| `DEFAULT_RESPONSE_MODEL` | `DRAFT_MODEL` (planner: `PLANNER_MODEL`) |
| `GMAIL_MAX_FETCH` | `python -m mailmind.cli fetch --n N`, or `BACKFILL_MAX` for the first proactive run |
| signature typed at startup | `USER_NAME` |

## Commands
| Original | Now |
|---|---|
| `python main.py --test` | `python -m mailmind.cli process-file mailmind/evals/legacy_test_emails.json [--demo]` |
| `python main.py --fetch 10` | `python -m mailmind.cli fetch --n 10` (or just run the API with `PROACTIVE_ENABLED=true`) |
| answering prompts in the terminal | the web UI (Reviews page) or `POST /reviews/{id}/resume` |

## Behavior changes you will notice
* Mail is triaged **automatically when it arrives** (opt in with `PROACTIVE_ENABLED=true`); nothing is sent, ever.
* A failed classification is shown as a failed run, never silently labelled "informational".
* Drafts land in Gmail's Drafts folder **in the original thread**.
* OAuth now asks for `gmail.readonly` + `gmail.compose`. Google describes compose as "create drafts and send"; MailMind has no send path
  (a test enforces it). Delete `credentials/token.json` or just re-run `python -m mailmind.gmail.auth`; an old read-only token triggers re-consent by itself.
* Databases created by an earlier phase upgrade in place (new columns are added automatically).

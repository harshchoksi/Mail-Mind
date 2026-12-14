# Feature parity: original Mail Mind vs MailMind-Agentic

Generated from `docs/parity.json` (`python -m mailmind.parity`). A test fails if a file or test listed here does not exist.

| # | Original feature | Original location | Status | New location | Tests |
|---|---|---|---|---|---|
| 1 | Gmail OAuth (desktop flow, cached token) | `tools/gmail_reader.py:18-29` | adapted | `mailmind/gmail/auth.py` | `tests/test_drafts.py::test_scope_check_forces_reconsent_for_old_read_only_tokens` |
| 2 | Fetch inbox emails and decode the body | `tools/gmail_reader.py:44-62` | adapted | `mailmind/gmail/parser.py`<br>`mailmind/gmail/poller.py`<br>`mailmind/cli.py` | `tests/test_gmail_layer.py::test_nested_multipart_prefers_plain_and_collects_attachments`<br>`tests/test_gmail_layer.py::test_html_only_body_is_converted_to_text`<br>`tests/test_parity.py::test_fetch_n_processes_the_last_n_once_and_never_duplicates_with_the_poller` |
| 3 | Four-way classification (action-required / informational / promotional / spam) | `agents/filter_agent.py` | replaced | `mailmind/classify/classifier.py`<br>`mailmind/prompts/classify_v1.md` | `tests/test_classifier.py::test_happy_path`<br>`tests/test_classifier.py::test_failure_raises_never_defaults` |
| 4 | 1-2 sentence summaries, skipped for spam/promotional | `agents/summarize_agent.py` | kept | `mailmind/graph/tools.py`<br>`mailmind/graph/policy.py`<br>`mailmind/prompts/summarize_v1.md` | `tests/test_parity.py::test_summaries_are_skipped_for_spam_and_promotional` |
| 5 | Email list with category, summary and sender | `interaction/select_node.py` | replaced | `mailmind/ui/streamlit_app.py` | `tests/test_ui.py::test_review_is_shown_with_flags_and_draft`<br>`tests/test_ui.py::test_other_pages_render_and_escalated_runs_can_be_reprocessed` |
| 6 | Choose an email to reply to; spam/promotional are refused | `interaction/select_node.py:24-36` | adapted | `mailmind/graph/policy.py`<br>`mailmind/ui/streamlit_app.py` | `tests/test_graph_flow.py::test_manual_draft_trigger_forces_a_draft_even_when_no_reply_expected`<br>`tests/test_ui.py::test_manual_draft_on_spam_explains_no_reply_needed` |
| 7 | Reply drafting with recipient first name and signature | `agents/response_agent.py` | kept | `mailmind/graph/tools.py`<br>`mailmind/prompts/draft_v1.md` | `tests/test_parity.py::test_recipient_first_name_matches_original_regex_behavior`<br>`tests/test_parity.py::test_signature_name_comes_from_settings_not_a_prompt` |
| 8 | Approve / edit / reject-and-regenerate loop | `interaction/review_node.py` | replaced | `mailmind/graph/tools.py`<br>`mailmind/ui/streamlit_app.py`<br>`mailmind/service.py` | `tests/test_graph_flow.py::test_reject_revise_then_approve_and_feedback_stays_out_of_planner`<br>`tests/test_graph_flow.py::test_edit_approve_saves_human_text_as_new_version` |
| 9 | Draft-only: save to Gmail Drafts, never send | `tools/gmail_sender.py` | kept | `mailmind/gmail/drafts.py`<br>`mailmind/graph/tools.py` | `tests/test_drafts.py::test_no_code_path_can_send_mail`<br>`tests/test_drafts.py::test_draft_is_saved_to_gmail_with_threading_headers` |
| 10 | History of handled emails | `tools/gmail_sender.py:30 (in-memory list)` | adapted | `mailmind/store/db.py`<br>`mailmind/service.py` | `tests/test_service.py::test_pending_review_survives_service_restart`<br>`tests/test_service.py::test_process_then_approve_persists_everything` |
| 11 | Swappable models through configuration | `config.py` | adapted | `mailmind/settings.py`<br>`mailmind/llm/provider.py` | `tests/test_flags_settings.py::test_settings_defaults_and_overrides`<br>`tests/test_llm_provider.py::test_non_strict_model_falls_back_to_json_object_with_schema_in_prompt` |
| 12 | Test mode with local emails (no Gmail) | `main.py --test` | adapted | `mailmind/cli.py`<br>`mailmind/evals/legacy_test_emails.json` | `tests/test_parity.py::test_original_test_emails_run_through_the_cli_without_any_prompt` |
| 13 | File and console logging | `config.py:17-24` | adapted | `mailmind/logging_config.py` | `tests/test_parity.py::test_logging_creates_missing_directory_and_redacts_addresses` |
| 14 | Signature name used when drafting | `main.py:16 (startup prompt)` | adapted | `mailmind/settings.py`<br>`mailmind/graph/tools.py` | `tests/test_parity.py::test_signature_name_comes_from_settings_not_a_prompt` |

## Notes per feature

- **1. Gmail OAuth (desktop flow, cached token)**: Scopes are now gmail.readonly + gmail.compose (drafts). The unused gmail.send scope is gone; old read-only tokens trigger a fresh consent instead of a 403.
- **2. Fetch inbox emails and decode the body**: Fixes: nested multipart, HTML-only bodies, charsets, attachments metadata, threading headers. `--fetch N` became `cli fetch --n N`; GMAIL_MAX_FETCH became BACKFILL_MAX / --n.
- **3. Four-way classification (action-required / informational / promotional / spam)**: Still an LLM prompt (there was never a dedicated model). Now structured output, urgency, confidence, needs_human, repair retry, and NO silent fallback to 'informational'.
- **4. 1-2 sentence summaries, skipped for spam/promotional**: The skip rule is now enforced in code, not left to the caller.
- **5. Email list with category, summary and sender**: Reviews and Runs pages replace the printed table.
- **6. Choose an email to reply to; spam/promotional are refused**: 'Draft a reply anyway' starts a manual_draft run. Spam/promotional stay refused, now by a hard rule in code with the same message to the user.
- **7. Reply drafting with recipient first name and signature**: Also: uses the email body and thread context (the original saw only the summary), never invents commitments, learns from your edits.
- **8. Approve / edit / reject-and-regenerate loop**: LangGraph interrupt() + web UI. Rejection now carries your feedback, is capped, and stale approvals are refused.
- **9. Draft-only: save to Gmail Drafts, never send**: Now properly threaded (threadId, In-Reply-To, References), local-first, idempotent, and a test guarantees no send path exists.
- **10. History of handled emails**: Persistent runs, reviews and decisions replace the per-session list.
- **11. Swappable models through configuration**: Groq instead of OpenRouter. DEFAULT_FILTER_MODEL -> CLASSIFY_MODEL/SUMMARIZE_MODEL, DEFAULT_RESPONSE_MODEL -> DRAFT_MODEL.
- **12. Test mode with local emails (no Gmail)**: `python -m mailmind.cli process-file <json>`; also --demo for a no-key run, and the Submit email page in the UI.
- **13. File and console logging**: Fixes the import-time crash when logs/ did not exist; rotating file; email addresses redacted.
- **14. Signature name used when drafting**: USER_NAME in .env. There are no interactive prompts anywhere in the code (enforced by a test).

## Original defects fixed

- Silent fallback to 'informational' on any classifier error (now a visible failure)
- Crash at import when logs/ did not exist
- Nested multipart and HTML-only emails were read as empty
- Drafts were not threaded (no threadId / In-Reply-To / References)
- Over-broad OAuth scope (gmail.send was requested but never used)
- Rejecting a draft regenerated it with no feedback and no limit
- Every run re-classified and re-summarized everything; nothing was remembered between runs
- Email text went into prompts with no prompt-injection defense

## Removed on purpose

- Interactive input() prompts (replaced by the approval UI and the API)
- The strictly linear graph (replaced by the planner decision loop)
- OpenRouter / OPENROUTER_API_KEY (replaced by Groq / GROQ_API_KEY)

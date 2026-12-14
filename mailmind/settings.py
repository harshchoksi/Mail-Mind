"""Central configuration (env / .env). Replaces the old config.py."""
from __future__ import annotations

from functools import lru_cache

from pydantic import Field
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", env_file_encoding="utf-8", extra="ignore")

    groq_api_key: str | None = None
    classify_model: str = "openai/gpt-oss-20b"
    groq_reasoning_effort: str | None = "low"  # only sent for openai/gpt-oss-* models
    llm_timeout_s: float = 30.0
    llm_max_retries: int = 2  # transport-level retries (429/5xx) inside the Groq SDK

    confidence_threshold: float = Field(0.7, ge=0.0, le=1.0)  # below this -> needs_human
    max_body_chars: int = Field(6000, gt=0)
    cache_db_path: str = "data/cache.sqlite"

    log_dir: str = "logs"
    log_level: str = "INFO"

    # --- Phase 3: decision loop ---
    planner_model: str = "openai/gpt-oss-120b"
    planner_reasoning_effort: str | None = "medium"
    draft_model: str = "openai/gpt-oss-120b"
    summarize_model: str | None = None  # falls back to classify_model
    user_name: str = "Me"  # signature name (replaces the old startup prompt)
    max_steps: int = Field(12, gt=0)
    token_budget: int = Field(60000, gt=0)
    max_revisions: int = Field(3, ge=0)
    auto_draft_categories: str = "action-required"  # comma-separated; used for new_email triggers
    checkpoint_db_path: str = "data/checkpoints.sqlite"

    # --- Phase 4: API / UI ---
    db_path: str = "data/mailmind.sqlite"
    api_host: str = "127.0.0.1"  # keep local: the API can act on your mailbox
    api_port: int = 8000
    api_token: str | None = None  # if set, every request except /health needs header X-API-Token
    mailmind_api_url: str = "http://127.0.0.1:8000"  # used by the Streamlit client

    # --- Phase 5: proactive events ---
    proactive_enabled: bool = False  # start poller/scheduler/worker with the API (always on in --demo)
    gmail_account: str = "me"
    gmail_credentials_path: str = "credentials/credentials.json"
    gmail_token_path: str = "credentials/token.json"
    poll_interval_s: float = Field(60.0, gt=0)
    backfill_max: int = Field(0, ge=0)  # on first run, also triage this many recent inbox messages (0 = only new mail)
    backfill_query: str = "in:inbox newer_than:2d"
    resync_query: str = "in:inbox newer_than:7d"  # used only if Gmail expires our historyId (HTTP 404)
    resync_limit: int = Field(50, ge=1)
    sender_rate_limit_per_hour: int = Field(10, ge=1)  # flood protection per sender
    max_runs_per_hour: int = Field(60, ge=1)  # LLM cost guard; excess events are deferred, not dropped
    quiet_hours: str = "22:00-07:00"  # notifications are held until it ends; "" disables
    timezone: str = "UTC"  # IANA name, e.g. Asia/Kolkata (used for quiet hours and the digest)
    digest_hour: int = Field(8, ge=0, le=23)
    followup_scan_interval_s: float = 900.0
    stale_review_hours: float = 24.0
    worker_concurrency: int = Field(1, ge=1)
    max_event_attempts: int = Field(5, ge=1)
    event_lease_s: float = 600.0
    learning_enabled: bool = True  # use your past corrections/edits as examples (never in the planner, never in the eval harness)
    learning_max_corrections: int = Field(5, ge=0)
    learning_max_edits: int = Field(2, ge=0)
    learning_max_notes: int = Field(5, ge=0)
    gmail_drafts_enabled: bool = True  # save approved replies into Gmail Drafts (needs the gmail.compose scope)
    slack_webhook_url: str | None = None
    ui_base_url: str = "http://localhost:8501"

    @property
    def auto_draft_set(self) -> set[str]:
        return {c.strip() for c in self.auto_draft_categories.split(",") if c.strip()}

    @property
    def summarize_model_name(self) -> str:
        return self.summarize_model or self.classify_model


@lru_cache
def get_settings() -> Settings:
    return Settings()

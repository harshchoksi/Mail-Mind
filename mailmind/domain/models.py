from __future__ import annotations

from typing import Literal

from pydantic import BaseModel, Field, field_validator, model_validator

Category = Literal["action-required", "informational", "promotional", "spam"]
Urgency = Literal["low", "medium", "high"]
CATEGORIES: tuple[str, ...] = ("action-required", "informational", "promotional", "spam")


class EmailFlags(BaseModel):
    """Deterministic, header-derived signals (computed in code, never by the LLM)."""

    is_auto_reply: bool = False
    is_mailing_list: bool = False
    no_reply_sender: bool = False
    is_own_mail: bool = False
    is_draft: bool = False  # an unsent draft (ours or the user's): never counts as a sent reply


class AttachmentMeta(BaseModel):
    filename: str
    mime: str = ""
    size: int = 0


class EmailRecord(BaseModel):
    email_id: str
    gmail_thread_id: str | None = None
    message_id: str | None = None
    in_reply_to: str | None = None
    references: str | None = None
    sender: str
    reply_to: str | None = None
    subject: str = ""
    body: str = ""
    received_at: str = ""
    attachments: list[AttachmentMeta] = Field(default_factory=list)
    flags: EmailFlags = Field(default_factory=EmailFlags)


class LLMClassification(BaseModel):
    """Exactly what the LLM must return (this model's JSON schema is sent to Groq).

    Field order matters: rationale first so the model commits to evidence before the label.
    """

    rationale: str
    category: Category
    urgency: Urgency
    needs_reply: bool
    deadline: str | None
    confidence: float
    needs_human: bool

    @field_validator("confidence")
    @classmethod
    def _confidence_in_range(cls, v: float) -> float:
        if not 0.0 <= v <= 1.0:
            raise ValueError(f"confidence must be within [0, 1], got {v}")
        return v


class Classification(BaseModel):
    """Final classification stored in agent state (LLM output + code-derived fields)."""

    category: Category
    urgency: Urgency
    needs_reply: bool
    deadline: str | None
    confidence: float
    rationale: str
    low_confidence: bool
    needs_human: bool  # LLM said so OR confidence below threshold
    prompt_version: str
    model: str
    from_cache: bool = False
    attempts: int = 1
    latency_s: float = 0.0
    tokens_in: int = 0
    tokens_out: int = 0


class SummaryOut(BaseModel):
    summary: str


class DraftOut(BaseModel):
    body: str


class Draft(BaseModel):
    version: int
    body: str
    model: str
    source: Literal["llm", "human_edit"] = "llm"


HumanAction = Literal["approve", "edit_approve", "reject", "reassign_category", "snooze", "dismiss"]


class HumanDecision(BaseModel):
    """What the human sends back through interrupt()/resume. Validated before it touches state."""

    action: HumanAction
    draft_version: int | None = None  # must match the draft being decided on (stale-approval guard)
    edited_body: str | None = None
    feedback: str | None = None
    new_category: Category | None = None
    snooze_until: str | None = None

    @model_validator(mode="after")
    def _check_required_fields(self) -> "HumanDecision":
        if self.action == "edit_approve" and not (self.edited_body or "").strip():
            raise ValueError("edit_approve requires edited_body")
        if self.action == "reject" and not (self.feedback or "").strip():
            raise ValueError("reject requires feedback")
        if self.action == "reassign_category" and not self.new_category:
            raise ValueError("reassign_category requires new_category")
        if self.action == "snooze" and not (self.snooze_until or "").strip():
            raise ValueError("snooze requires snooze_until")
        return self

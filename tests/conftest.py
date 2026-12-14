import pytest

from mailmind.domain.models import EmailRecord
from mailmind.settings import Settings


def valid_payload(**over):
    p = {
        "rationale": "Manager waiting on a deliverable.",
        "category": "action-required",
        "urgency": "high",
        "needs_reply": True,
        "deadline": "1pm tomorrow",
        "confidence": 0.95,
        "needs_human": False,
    }
    p.update(over)
    return p


@pytest.fixture
def email():
    return EmailRecord(email_id="e1", sender="Boss <boss@corp.com>", subject="Need report", body="Send the report by 1pm tomorrow.")


@pytest.fixture
def settings():
    return Settings(groq_api_key="test", _env_file=None)

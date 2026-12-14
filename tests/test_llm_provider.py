from types import SimpleNamespace

import pytest

from mailmind.domain.models import LLMClassification
from mailmind.llm.provider import GroqLLM, LLMError, LLMOutputError
from mailmind.llm.strict import strictify


class FakeCompletions:
    def __init__(self, resp=None, exc=None):
        self.resp, self.exc, self.kwargs = resp, exc, None

    def create(self, **kw):
        self.kwargs = kw
        if self.exc:
            raise self.exc
        return self.resp


def client(resp=None, exc=None):
    comp = FakeCompletions(resp, exc)
    return SimpleNamespace(chat=SimpleNamespace(completions=comp)), comp


def ok_resp(text='{"a":1}'):
    return SimpleNamespace(choices=[SimpleNamespace(message=SimpleNamespace(content=text), finish_reason="stop")],
                           usage=SimpleNamespace(prompt_tokens=5, completion_tokens=7))


def test_strictify_requires_all_and_closes_objects():
    s = strictify(LLMClassification.model_json_schema())
    assert s["additionalProperties"] is False
    assert set(s["required"]) == set(s["properties"])  # includes nullable 'deadline'
    assert "title" not in s and all("default" not in p for p in s["properties"].values())
    assert "anyOf" in s["properties"]["deadline"]


def test_strictify_keeps_property_named_title():
    s = strictify({"type": "object", "title": "X", "properties": {"title": {"type": "string", "default": ""}}})
    assert "title" in s["properties"] and s["required"] == ["title"]


def test_strict_model_uses_json_schema_strict():
    cl, comp = client(ok_resp())
    llm = GroqLLM(client=cl, reasoning_effort="low")
    r = llm.complete(model="openai/gpt-oss-20b", messages=[{"role": "system", "content": "s"}], schema=LLMClassification, schema_name="c")
    rf = comp.kwargs["response_format"]
    assert rf["type"] == "json_schema" and rf["json_schema"]["strict"] is True and rf["json_schema"]["name"] == "c"
    assert comp.kwargs["reasoning_effort"] == "low"
    assert (r.tokens_in, r.tokens_out) == (5, 7)


def test_non_strict_model_falls_back_to_json_object_with_schema_in_prompt():
    cl, comp = client(ok_resp())
    GroqLLM(client=cl).complete(model="llama-3.1-8b-instant", messages=[{"role": "system", "content": "s"}, {"role": "user", "content": "u"}], schema=LLMClassification)
    assert comp.kwargs["response_format"] == {"type": "json_object"}
    assert "JSON schema" in comp.kwargs["messages"][0]["content"]
    assert "reasoning_effort" not in comp.kwargs


def test_schema_none_is_json_object_and_does_not_mutate_input_messages():
    cl, comp = client(ok_resp())
    msgs = [{"role": "user", "content": "Respond in JSON"}]
    GroqLLM(client=cl).complete(model="x", messages=msgs, schema=None)
    assert comp.kwargs["response_format"] == {"type": "json_object"} and msgs == [{"role": "user", "content": "Respond in JSON"}]


def test_error_mapping():
    class E400(Exception):
        status_code = 400

    cl, _ = client(exc=E400("Generated JSON does not match the expected schema"))
    with pytest.raises(LLMOutputError):
        GroqLLM(client=cl).complete(model="x", messages=[], schema=LLMClassification)
    cl, _ = client(exc=RuntimeError("connection reset"))
    with pytest.raises(LLMError):
        GroqLLM(client=cl).complete(model="x", messages=[], schema=LLMClassification)
    cl, _ = client(ok_resp(""))
    with pytest.raises(LLMOutputError):
        GroqLLM(client=cl).complete(model="x", messages=[], schema=LLMClassification)


def test_missing_api_key():
    with pytest.raises(LLMError, match="GROQ_API_KEY"):
        GroqLLM(api_key=None)

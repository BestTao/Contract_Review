from __future__ import annotations

import json

from contract_review_app.config import LLMSettings
from contract_review_app.llm import OpenAICompatibleLLM


class FakeResponse:
    def __init__(self, status_code: int, payload: dict | None = None, text: str = ""):
        self.status_code = status_code
        self._payload = payload or {}
        self.text = text

    def json(self) -> dict:
        return self._payload


class FakeSession:
    def __init__(self, responses: list[FakeResponse]):
        self.headers: dict[str, str] = {}
        self.responses = list(responses)
        self.requests: list[dict] = []

    def post(self, endpoint: str, *, json: dict, timeout: float) -> FakeResponse:
        self.requests.append({"endpoint": endpoint, "json": json, "timeout": timeout})
        return self.responses.pop(0)


def _response(content: dict) -> FakeResponse:
    return FakeResponse(
        200,
        {"choices": [{"message": {"content": json.dumps(content)}}]},
    )


def test_http_client_uses_tier_model_and_auth_header() -> None:
    session = FakeSession([_response({"task_id": "t1", "domain": "d"})])
    client = OpenAICompatibleLLM(
        LLMSettings(
            base_url="https://model.example/v1/",
            api_key="not-a-real-key",
            model="base-model",
            complex_model="complex-model",
            max_retries=0,
        ),
        session=session,
    )
    result = client.complete_json('{"task_id":"t1"}', tier="complex")
    assert result == {"task_id": "t1", "domain": "d"}
    request = session.requests[0]
    assert request["endpoint"] == "https://model.example/v1/chat/completions"
    assert request["json"]["model"] == "complex-model"
    assert request["json"]["response_format"] == {"type": "json_object"}
    assert session.headers["Authorization"] == "Bearer not-a-real-key"


def test_http_client_falls_back_without_json_mode_on_400() -> None:
    session = FakeSession(
        [
            FakeResponse(400, text="response_format unsupported"),
            _response({"ok": True}),
        ]
    )
    client = OpenAICompatibleLLM(
        LLMSettings(
            base_url="https://model.example/v1",
            api_key="",
            model="base-model",
            max_retries=0,
            json_mode=True,
        ),
        session=session,
    )
    assert client.complete_json("prompt") == {"ok": True}
    assert "response_format" in session.requests[0]["json"]
    assert "response_format" not in session.requests[1]["json"]
    assert "Authorization" not in session.headers


def test_http_client_complete_text_keeps_system_prompt() -> None:
    session = FakeSession(
        [
            FakeResponse(
                200,
                {"choices": [{"message": {"content": "只根据审查结果回答"}}]},
            )
        ]
    )
    client = OpenAICompatibleLLM(
        LLMSettings(
            base_url="https://model.example/v1",
            api_key="test-key",
            model="agent-model",
            max_retries=0,
        ),
        session=session,
    )
    answer = client.complete_text("为什么待补审？", system="你是合同审查助理")
    assert answer == "只根据审查结果回答"
    messages = session.requests[0]["json"]["messages"]
    assert messages[0] == {"role": "system", "content": "你是合同审查助理"}
    assert messages[1] == {"role": "user", "content": "为什么待补审？"}
    assert "response_format" not in session.requests[0]["json"]


def test_http_client_complete_messages_sends_full_history() -> None:
    session = FakeSession(
        [
            FakeResponse(
                200,
                {"choices": [{"message": {"content": "还记得"}}]},
            )
        ]
    )
    client = OpenAICompatibleLLM(
        LLMSettings(
            base_url="https://model.example/v1",
            api_key="test-key",
            model="agent-model",
            max_retries=0,
        ),
        session=session,
    )
    messages = [
        {"role": "system", "content": "system"},
        {"role": "user", "content": "你好"},
        {"role": "assistant", "content": "你好！"},
        {"role": "user", "content": "你是谁？"},
    ]
    assert client.complete_messages(messages) == "还记得"
    assert session.requests[0]["json"]["messages"] == messages

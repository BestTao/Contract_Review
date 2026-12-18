import json

import pytest

from contract_review_app.config import LLMSettings
from contract_review_app.llm import (
    LLMResponseError,
    extract_json_object,
)
from contract_review_app.mock_llm import MockLLMClient


def test_extract_json_object_accepts_fenced_json() -> None:
    assert extract_json_object('```json\n{"ok": true}\n```') == {"ok": True}


def test_extract_json_object_rejects_array() -> None:
    with pytest.raises(LLMResponseError):
        extract_json_object("[1, 2, 3]")


def test_settings_read_contract_and_can_fallback_to_one_model(monkeypatch) -> None:
    monkeypatch.delenv("CONTRACT_REVIEW_LLM_MODEL_SIMPLE", raising=False)
    monkeypatch.delenv("CONTRACT_REVIEW_LLM_MODEL_COMPLEX", raising=False)
    settings = LLMSettings.from_env(
        {
            "CONTRACT_REVIEW_LLM_BASE_URL": "https://model.example/v1",
            "CONTRACT_REVIEW_LLM_API_KEY": "test-key",
            "CONTRACT_REVIEW_LLM_MODEL": "one-model",
            "CONTRACT_REVIEW_LLM_MAX_RETRIES": "0",
        }
    )
    settings.validate()
    assert settings.model == "one-model"
    assert settings.simple_model is None
    assert settings.complex_model is None


def test_mock_model_returns_two_job_shapes() -> None:
    client = MockLLMClient()
    metadata = client.complete_json(
        json.dumps(
            {"job": "extract_contract_metadata", "document_id": "doc-1"}
        )
    )
    assert metadata["document_id"] == "doc-1"
    assert isinstance(metadata["parties"], list)

    extraction = client.complete_json(
        json.dumps(
            {
                "job": "extract_review_facts",
                "task_id": "task-1",
                "domain": "basic_information",
            }
        )
    )
    assert extraction["task_id"] == "task-1"
    assert extraction["facts"] == {}

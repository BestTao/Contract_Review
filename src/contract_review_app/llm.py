from __future__ import annotations

import time
from typing import Any, Protocol

import requests

from contract_mcp.json_output import parse_json_output, unwrap_llm_result_item

from .config import LLMSettings


class LLMError(RuntimeError):
    """Base error for external model calls."""


class LLMRequestError(LLMError):
    """HTTP/network failure while calling the model endpoint."""


class LLMResponseError(LLMError):
    """The model returned something that is not a JSON object."""


class LLMClient(Protocol):
    def complete_json(self, prompt: str, tier: str = "default") -> dict[str, Any]:
        ...


def extract_json_object(content: str, name: str = "LLM output") -> dict[str, Any]:
    if not isinstance(content, str) or not content.strip():
        raise LLMResponseError(f"{name} is empty")
    try:
        parsed = parse_json_output(content, name)
        if isinstance(parsed, dict):
            parsed = unwrap_llm_result_item(parsed, name)
    except Exception as exc:
        raise LLMResponseError(f"{name} is not valid JSON: {exc}") from exc
    if not isinstance(parsed, dict):
        raise LLMResponseError(f"{name} must be a JSON object")
    return parsed


class OpenAICompatibleLLM:
    """Minimal client for an OpenAI-compatible /chat/completions endpoint."""

    def __init__(self, settings: LLMSettings, session: requests.Session | None = None):
        settings.validate()
        self.settings = settings
        self._endpoint = settings.base_url.rstrip("/") + "/chat/completions"
        self._session = session or requests.Session()
        if settings.api_key:
            self._session.headers.update(
                {"Authorization": f"Bearer {settings.api_key}"}
            )
        self._session.headers.update({"Content-Type": "application/json"})

    def _model_for_tier(self, tier: str) -> str:
        if tier == "simple" and self.settings.simple_model:
            return self.settings.simple_model
        if tier == "complex" and self.settings.complex_model:
            return self.settings.complex_model
        return self.settings.model

    def _complete_once(self, prompt: str, tier: str) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "model": self._model_for_tier(tier),
            "temperature": self.settings.temperature,
            "messages": [
                {
                    "role": "system",
                    "content": (
                        "You are a contract data extraction engine. "
                        "Follow the supplied instruction exactly and return one JSON object only. "
                        "Do not output markdown fences or commentary."
                    ),
                },
                {"role": "user", "content": prompt},
            ],
        }
        use_json_mode = self.settings.json_mode
        while True:
            request_payload = dict(payload)
            if use_json_mode:
                request_payload["response_format"] = {"type": "json_object"}
            try:
                response = self._session.post(
                    self._endpoint,
                    json=request_payload,
                    timeout=self.settings.timeout_seconds,
                )
            except requests.RequestException as exc:
                raise LLMRequestError(f"model request failed: {exc}") from exc
            if response.status_code in {400, 422} and use_json_mode:
                # Some compatible servers do not implement response_format.
                use_json_mode = False
                continue
            break
        if response.status_code >= 400:
            body = response.text[:500].replace("\n", " ")
            raise LLMRequestError(f"model returned HTTP {response.status_code}: {body}")
        try:
            data = response.json()
            content = data["choices"][0]["message"]["content"]
        except (ValueError, KeyError, IndexError, TypeError) as exc:
            raise LLMResponseError("response is not OpenAI chat-completions shaped") from exc
        return extract_json_object(content)

    def complete_json(self, prompt: str, tier: str = "default") -> dict[str, Any]:
        last_error: Exception | None = None
        for attempt in range(self.settings.max_retries + 1):
            try:
                return self._complete_once(prompt, tier)
            except (LLMRequestError, LLMResponseError) as exc:
                last_error = exc
                if attempt < self.settings.max_retries:
                    time.sleep(min(2**attempt, 5))
                    continue
                raise
        raise LLMError(str(last_error) if last_error else "model call failed")

    def complete_messages(
        self, messages: list[dict[str, str]], *, model: str | None = None
    ) -> str:
        payload: dict[str, Any] = {
            "model": model or self.settings.model,
            "temperature": self.settings.temperature,
            "messages": messages,
        }
        last_error: Exception | None = None
        for attempt in range(self.settings.max_retries + 1):
            try:
                try:
                    response = self._session.post(
                        self._endpoint,
                        json=payload,
                        timeout=self.settings.timeout_seconds,
                    )
                except requests.RequestException as exc:
                    raise LLMRequestError(f"model request failed: {exc}") from exc
                if response.status_code >= 400:
                    raise LLMRequestError(
                        f"model returned HTTP {response.status_code}: {response.text[:500]}"
                    )
                try:
                    data = response.json()
                    content = data["choices"][0]["message"]["content"]
                except (ValueError, KeyError, IndexError, TypeError) as exc:
                    raise LLMResponseError("response is not OpenAI chat-completions shaped") from exc
                if not isinstance(content, str) or not content.strip():
                    raise LLMResponseError("model returned empty text")
                return content.strip()
            except (LLMRequestError, LLMResponseError) as exc:
                last_error = exc
                if attempt < self.settings.max_retries:
                    time.sleep(min(2**attempt, 5))
                    continue
                raise
        raise LLMError(str(last_error) if last_error else "model call failed")

    def complete_text(self, prompt: str, *, system: str | None = None) -> str:
        messages = [
            *(
                [{"role": "system", "content": system}]
                if system
                else []
            ),
            {"role": "user", "content": prompt},
        ]
        return self.complete_messages(messages)

from __future__ import annotations

import mimetypes
import os
from pathlib import Path
from typing import Any, Protocol

import requests


class ProviderError(RuntimeError):
    pass


class OCRProvider(Protocol):
    def recognize(self, file_name: str, data: bytes) -> dict[str, Any]:
        ...


class HttpMultipartOCRProvider:
    """HTTP OCR adapter for the configured file-parse service.

    Request: multipart POST with files=<file>, return_md=true,
    return_content_list=false.
    Response: either {"markdown": "..."} or the configured service shape
    {"results": {<file name>: {"md_content": "..."}}}.
    """

    def __init__(
        self,
        url: str,
        *,
        api_key: str = "",
        timeout_seconds: float = 120.0,
        session: requests.Session | None = None,
    ) -> None:
        if not url.lower().startswith(("http://", "https://")):
            raise ProviderError("CONTRACT_REVIEW_OCR_URL must be http:// or https://")
        self.url = url
        self.timeout_seconds = timeout_seconds
        self._session = session or requests.Session()
        if api_key:
            self._session.headers.update({"Authorization": f"Bearer {api_key}"})

    @classmethod
    def from_env(cls) -> "HttpMultipartOCRProvider | None":
        url = (os.getenv("CONTRACT_REVIEW_OCR_URL") or "").strip()
        if not url:
            return None
        timeout = float(os.getenv("CONTRACT_REVIEW_OCR_TIMEOUT_SECONDS", "120"))
        return cls(
            url,
            api_key=(os.getenv("CONTRACT_REVIEW_OCR_API_KEY") or "").strip(),
            timeout_seconds=timeout,
        )

    def recognize(self, file_name: str, data: bytes) -> dict[str, Any]:
        mime_type = mimetypes.guess_type(file_name)[0] or "application/octet-stream"
        try:
            response = self._session.post(
                self.url,
                files={
                    "files": (Path(file_name).name, data, mime_type),
                },
                data={"return_md": "true", "return_content_list": "false"},
                timeout=self.timeout_seconds,
            )
        except requests.RequestException as exc:
            raise ProviderError(f"OCR request failed: {exc}") from exc
        if response.status_code >= 400:
            raise ProviderError(
                f"OCR provider returned HTTP {response.status_code}: {response.text[:300]}"
            )
        try:
            payload = response.json()
        except ValueError as exc:
            raise ProviderError("OCR provider response is not JSON") from exc
        if not isinstance(payload, dict):
            raise ProviderError("OCR provider response must be a JSON object")
        markdown = payload.get("markdown")
        if isinstance(markdown, str) and markdown.strip():
            return {"markdown": markdown, "raw_meta": {
                key: payload.get(key) for key in ("backend", "version") if key in payload
            }}
        results = payload.get("results")
        if isinstance(results, dict) and results:
            result = (
                results.get(Path(file_name).name)
                or results.get(file_name)
                or next(iter(results.values()))
            )
            if isinstance(result, dict):
                markdown = result.get("md_content") or result.get("markdown")
                if isinstance(markdown, str) and markdown.strip():
                    return {"markdown": markdown, "raw_meta": {
                        key: payload.get(key) for key in ("backend", "version") if key in payload
                    }}
        raise ProviderError(
            "OCR provider response has neither markdown nor results[file].md_content"
        )


class ExternalFactsProvider(Protocol):
    def fetch(self, contract_id: str, documents: list[dict[str, Any]]) -> dict[str, Any]:
        ...


class HttpJsonExternalFactsProvider:
    """Generic HTTP gateway for automatic external-fact lookup.

    Request: POST JSON {"contract_id": "...", "documents": [{file_name,title,
    parties,document_type,summary}]}
    Response: the external_facts JSON object documented in docs/data-sources.md.
    """

    def __init__(
        self,
        url: str,
        *,
        api_key: str = "",
        timeout_seconds: float = 60.0,
        session: requests.Session | None = None,
    ) -> None:
        if not url.lower().startswith(("http://", "https://")):
            raise ProviderError(
                "CONTRACT_REVIEW_EXTERNAL_FACTS_URL must be http:// or https://"
            )
        self.url = url
        self.timeout_seconds = timeout_seconds
        self._session = session or requests.Session()
        if api_key:
            self._session.headers.update({"Authorization": f"Bearer {api_key}"})
        self._session.headers.update({"Content-Type": "application/json"})

    @classmethod
    def from_env(cls) -> "HttpJsonExternalFactsProvider | None":
        url = (os.getenv("CONTRACT_REVIEW_EXTERNAL_FACTS_URL") or "").strip()
        if not url:
            return None
        timeout = float(os.getenv("CONTRACT_REVIEW_EXTERNAL_FACTS_TIMEOUT_SECONDS", "60"))
        return cls(
            url,
            api_key=(os.getenv("CONTRACT_REVIEW_EXTERNAL_FACTS_API_KEY") or "").strip(),
            timeout_seconds=timeout,
        )

    def fetch(self, contract_id: str, documents: list[dict[str, Any]]) -> dict[str, Any]:
        try:
            response = self._session.post(
                self.url,
                json={"contract_id": contract_id, "documents": documents},
                timeout=self.timeout_seconds,
            )
        except requests.RequestException as exc:
            raise ProviderError(f"external-facts request failed: {exc}") from exc
        if response.status_code >= 400:
            raise ProviderError(
                f"external-facts provider returned HTTP {response.status_code}: {response.text[:300]}"
            )
        try:
            payload = response.json()
        except ValueError as exc:
            raise ProviderError("external-facts provider response is not JSON") from exc
        if not isinstance(payload, dict):
            raise ProviderError("external-facts provider response must be an object")
        return payload

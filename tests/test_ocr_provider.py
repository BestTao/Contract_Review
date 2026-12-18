from __future__ import annotations

import base64
from pathlib import Path

from contract_review_app.auth import Identity
from contract_review_app.config import DEFAULT_RULES_DIR, DEFAULT_SPEC_NAME
from contract_review_app.mock_llm import MockLLMClient
from contract_review_app.providers import HttpMultipartOCRProvider
from contract_review_app.review_service import ReviewJobService
from contract_review_app.worker import LocalWorker


class _FakeOCR:
    def recognize(self, file_name: str, data: bytes) -> dict:
        return {"markdown": "# 销售合同\n\n第一条 合同标的：设备。\n\n第二条 金额：100,000元。"}


def test_image_upload_uses_configured_ocr_provider(tmp_path: Path) -> None:
    image = tmp_path / "scan.png"
    image.write_bytes(
        base64.b64decode(
            "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8/x8AAusB9Wl2nZkAAAAASUVORK5CYII="
        )
    )
    service = ReviewJobService(
        workspace=tmp_path / "workspace",
        rules_dir=DEFAULT_RULES_DIR,
        ocr_provider=_FakeOCR(),
    )
    identity = Identity("tenant-a", "alice")
    started = service.start(DEFAULT_SPEC_NAME, identity=identity, file_paths=[image])
    final = LocalWorker(service, MockLLMClient()).run_job(
        started["job_id"], identity=identity
    )
    assert final["decision"] == "needs_review"
    job = service.store.get_job(started["job_id"])
    assert job["state"]["ocr_applied"] == ["scan.png"]


class _Session:
    def __init__(self, payload):
        self.headers = {}
        self.payload = payload
        self.requests = []

    def post(self, url, **kwargs):
        self.requests.append((url, kwargs))
        return _Response(self.payload)


class _Response:
    status_code = 200
    text = ""

    def __init__(self, payload):
        self.payload = payload

    def json(self):
        return self.payload


def test_multipart_ocr_adapter_sends_file_and_parses_results_envelope() -> None:
    session = _Session({"results": {"scan.png": {"md_content": "# 合同\n\n正文"}}})
    provider = HttpMultipartOCRProvider(
        "http://ocr.example/parse", session=session
    )
    result = provider.recognize("scan.png", b"fake-image")
    assert result["markdown"].startswith("# 合同")
    url, kwargs = session.requests[0]
    assert url == "http://ocr.example/parse"
    assert kwargs["files"]["files"] == ("scan.png", b"fake-image", "image/png")
    assert kwargs["data"] == {"return_md": "true", "return_content_list": "false"}

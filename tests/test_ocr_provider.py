from __future__ import annotations

import base64
from pathlib import Path

from contract_review_app.auth import Identity
from contract_review_app.config import DEFAULT_RULES_DIR, DEFAULT_SPEC_NAME
from contract_review_app.mock_llm import MockLLMClient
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

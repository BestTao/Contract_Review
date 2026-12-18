from __future__ import annotations

import json
from pathlib import Path

from docx import Document

from contract_review_app.auth import Identity
from contract_review_app.config import DEFAULT_RULES_DIR, DEFAULT_SPEC_NAME
from contract_review_app.mock_llm import MockLLMClient
from contract_review_app.review_service import ReviewJobService
from contract_review_app.worker import LocalWorker


class _FakeFactsProvider:
    def fetch(self, contract_id: str, documents: list[dict]) -> dict:
        return {
            "business_registry": {
                "status": "verified",
                "source": "fake",
                "facts": {"registration_tier": "normal"},
                "data": None,
            }
        }


def test_external_facts_provider_is_called_after_manifest(tmp_path: Path) -> None:
    contract = tmp_path / "small.docx"
    d = Document()
    d.add_paragraph("销售合同")
    d.add_paragraph("第一条 合同标的：设备。")
    d.save(contract)
    service = ReviewJobService(
        workspace=tmp_path / "workspace",
        rules_dir=DEFAULT_RULES_DIR,
        external_facts_provider=_FakeFactsProvider(),
    )
    identity = Identity("tenant-a", "alice")
    started = service.start(DEFAULT_SPEC_NAME, identity=identity, file_paths=[contract])
    job_id = started["job_id"]
    manifest = service.next_task(job_id, identity=identity)
    answer = MockLLMClient().complete_json(json.dumps(manifest["payload"]["task"]))
    service.submit(
        job_id, manifest["task_id"], {"metadata_results": [answer]}, identity=identity
    )
    extraction = service.next_task(job_id, identity=identity)
    assert extraction["type"] == "extraction"
    job = service.store.get_job(job_id)
    assert "business_registry" in job["state"]["external_facts"]
    assert "EXTERNAL_FACTS_PROVIDER_INJECTED" in job["state"]["warnings"]

    final = LocalWorker(service, MockLLMClient()).run_job(job_id, identity=identity)
    assert final["decision"] == "needs_review"

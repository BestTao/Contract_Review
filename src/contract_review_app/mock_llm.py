from __future__ import annotations

import json
from typing import Any


class MockLLMClient:
    """Offline stand-in used by tests and --mock-llm.

    It proves the plumbing end to end, but deliberately provides no extraction
    facts. The resulting gaps must keep the review in NEEDS_REVIEW state.
    """

    def complete_json(self, prompt: str, tier: str = "default") -> dict[str, Any]:
        payload = json.loads(prompt)
        job = payload.get("job")
        if job == "extract_contract_metadata":
            return {
                "document_id": payload["document_id"],
                "document_type": "销售合同",
                "title": "离线 Mock 测试合同",
                "summary": "用于验证本地流程的离线模拟合同。",
                "topics": ["合同审查流程测试"],
                "parties": ["模拟甲方", "模拟乙方"],
            }
        if job == "extract_review_facts":
            return {
                "task_id": payload["task_id"],
                "domain": payload["domain"],
                "facts": {},
                "signals": {},
                "extracted_fields": {},
                "evidence": [],
            }
        raise ValueError(f"MockLLMClient does not know job type: {job!r}")

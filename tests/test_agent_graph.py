from __future__ import annotations

import pytest

pytest.importorskip("langgraph")

from contract_review_agent.graph import ContractReviewAgent


class _FakeGateway:
    def __init__(self) -> None:
        self.calls = 0

    def review(self, **kwargs):
        self.calls += 1
        return {
            "ok": True,
            "job_id": "job_test",
            "summary": {
                "decision": "needs_review",
                "decision_label": "待补审/人工复核，不出通过结论",
                "fact_gap_count": 2,
                "uncertain_count": 1,
            },
            "risk_findings": [],
        }


class _FakeModel:
    def explain(self, question, summary, risk_findings):
        return f"{summary['decision_label']} | {question}"


def test_langgraph_agent_reviews_and_keeps_followup_context() -> None:
    gateway = _FakeGateway()
    agent = ContractReviewAgent(gateway, _FakeModel())
    state = agent.review(
        ["contract.docx"],
        "sales_v6_28_1020",
        question="请审查",
        thread_id="t1",
    )
    assert state["answer"].startswith("待补审/人工复核")
    assert gateway.calls == 1

    followup = agent.ask("为什么还不能签？", thread_id="t1")
    assert "为什么还不能签？" in followup["answer"]
    assert gateway.calls == 1


def test_langgraph_agent_asks_for_files_when_none() -> None:
    agent = ContractReviewAgent(_FakeGateway(), _FakeModel())
    state = agent.ask("能审合同吗？", thread_id="t2")
    assert "请先提供合同文件" in state["answer"]

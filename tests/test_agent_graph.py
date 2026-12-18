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
    def __init__(self) -> None:
        self.calls = []

    def chat(self, question, *, history=None, summary=None, risk_findings=None):
        self.calls.append(
            {"question": question, "history": list(history or []), "has_summary": summary is not None}
        )
        if summary is None:
            return f"普通对话：{question}"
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
    assert len(agent.model.calls[-1]["history"]) >= 2
    assert agent.model.calls[-1]["has_summary"] is True


def test_langgraph_agent_handles_general_chat_without_files() -> None:
    model = _FakeModel()
    agent = ContractReviewAgent(_FakeGateway(), model)
    state = agent.ask("你好", thread_id="t2")
    assert state["answer"] == "普通对话：你好"
    assert state.get("summary") is None
    second = agent.ask("你是谁？", thread_id="t2")
    assert second["answer"] == "普通对话：你是谁？"
    assert model.calls[-1]["history"] == [
        {"role": "user", "content": "你好"},
        {"role": "assistant", "content": "普通对话：你好"},
    ]

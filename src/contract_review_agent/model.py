from __future__ import annotations

import json
from typing import Any, Protocol

from contract_review_app.llm import OpenAICompatibleLLM


class AgentModel(Protocol):
    def explain(
        self,
        question: str,
        summary: dict[str, Any],
        risk_findings: list[dict[str, Any]],
    ) -> str:
        ...


class OpenAIAgentModel:
    """Use the same OpenAI-compatible endpoint for the conversational layer."""

    SYSTEM = (
        "你是合同审查助理。只能根据提供的 review_summary 和 risk_findings 回答。"
        "不要重新计算分数，不要编造隐含条款、事实、法条或外部核查结果。"
        "decision 才是结论：rejected_by_rules 表示命中否决项；needs_review 表示待补审/"
        "人工复核、不是通过；rule_check_cleared 只表示规则层面未发现阻断项，仍需法务终审。"
        "如果候选分不是最终分，必须明确说明不能当作通过。用中文简洁回答。"
    )

    def __init__(self, llm: OpenAICompatibleLLM) -> None:
        self.llm = llm

    def explain(
        self,
        question: str,
        summary: dict[str, Any],
        risk_findings: list[dict[str, Any]],
    ) -> str:
        payload = {
            "question": question,
            "review_summary": summary,
            "risk_findings": risk_findings[:20],
        }
        return self.llm.complete_text(
            json.dumps(payload, ensure_ascii=False),
            system=self.SYSTEM,
        )


class MockAgentModel:
    """Offline response used by agent tests and --mock-llm."""

    def explain(
        self,
        question: str,
        summary: dict[str, Any],
        risk_findings: list[dict[str, Any]],
    ) -> str:
        label = summary.get("decision_label", "未知结论")
        gaps = summary.get("fact_gap_count", 0)
        uncertain = summary.get("uncertain_count", 0)
        answer = f"{label}。事实缺口 {gaps} 项，未判定 {uncertain} 项。"
        if summary.get("decision") == "needs_review":
            answer += "当前结果不能当作审查通过。"
        if summary.get("report_path"):
            answer += f" 报告：{summary['report_path']}"
        return answer

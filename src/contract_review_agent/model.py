from __future__ import annotations

import json
from typing import Any, Protocol

from contract_review_app.llm import OpenAICompatibleLLM


class AgentModel(Protocol):
    def chat(
        self,
        question: str,
        *,
        history: list[dict[str, str]] | None = None,
        summary: dict[str, Any] | None = None,
        risk_findings: list[dict[str, Any]] | None = None,
    ) -> str:
        ...


class OpenAIAgentModel:
    """Use the same OpenAI-compatible endpoint for the conversational layer."""

    SYSTEM = (
        "你是“契察智能体”，一个可以正常聊天、也能帮助理解合同审查结果的中文 AI 助手。"
        "对于问候、常识、自我介绍、合同审查流程或系统能力等一般问题，自然、友好、简洁地回答，"
        "不要要求用户先上传合同。"
        "当提供了 review_summary / risk_findings 时，涉及本次具体审查结论、分数、条款事实、"
        "风险原因或下一步建议的问题，只能依据这些上下文回答；没有提供审查上下文时，"
        "不要编造具体合同的结论、分数或条款事实，可以说明需要上传合同后才能审查。"
        "不要重新计算分数，不要编造隐含条款、事实、法条或外部核查结果。"
        "decision 才是结论：rejected_by_rules 表示命中否决项；needs_review 表示待补审/"
        "人工复核、不是通过；rule_check_cleared 只表示规则层面未发现阻断项，仍需法务终审。"
        "如果候选分不是最终分，必须明确说明不能当作通过。不要提供法律终审意见。"
        "用中文回答，内容清晰、简洁。"
    )

    def __init__(self, llm: OpenAICompatibleLLM) -> None:
        self.llm = llm

    def chat(
        self,
        question: str,
        *,
        history: list[dict[str, str]] | None = None,
        summary: dict[str, Any] | None = None,
        risk_findings: list[dict[str, Any]] | None = None,
    ) -> str:
        messages: list[dict[str, str]] = [{"role": "system", "content": self.SYSTEM}]
        messages.extend(
            (
                {
                    "role": "user" if item.get("role") == "user" else "assistant",
                    "content": str(item.get("content", "")),
                }
                for item in (history or [])
                if item.get("content")
            )
        )
        user_content = question
        if summary is not None:
            payload = {
                "question": question,
                "review_summary": summary,
                "risk_findings": (risk_findings or [])[:20],
            }
            user_content = (
                "以下是本次审查的上下文，请结合对话历史回答用户的问题：\n"
                + json.dumps(payload, ensure_ascii=False)
            )
        messages.append({"role": "user", "content": user_content})
        return self.llm.complete_messages(messages)

    def explain(
        self,
        question: str,
        summary: dict[str, Any],
        risk_findings: list[dict[str, Any]],
    ) -> str:
        """Backward-compatible single-turn helper."""
        return self.chat(question, summary=summary, risk_findings=risk_findings)


class MockAgentModel:
    """Offline response used by agent tests and --mock-llm."""

    def chat(
        self,
        question: str,
        *,
        history: list[dict[str, str]] | None = None,
        summary: dict[str, Any] | None = None,
        risk_findings: list[dict[str, Any]] | None = None,
    ) -> str:
        if not summary:
            return (
                f"你好，我是契察智能体。已收到你的消息：{question}。"
                "当前为离线 Mock 模式，仅用于验证对话流程，不产生真实审查结论。"
            )
        label = summary.get("decision_label", "未知结论")
        gaps = summary.get("fact_gap_count", 0)
        uncertain = summary.get("uncertain_count", 0)
        answer = f"{label}。事实缺口 {gaps} 项，未判定 {uncertain} 项。"
        if summary.get("decision") == "needs_review":
            answer += "当前结果不能当作审查通过。"
        if summary.get("report_path"):
            answer += f" 报告：{summary['report_path']}"
        return answer

    def explain(
        self,
        question: str,
        summary: dict[str, Any],
        risk_findings: list[dict[str, Any]],
    ) -> str:
        return self.chat(question, summary=summary, risk_findings=risk_findings)

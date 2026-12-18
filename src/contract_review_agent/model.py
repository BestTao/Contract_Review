from __future__ import annotations

import json
from typing import Any, Protocol

from contract_review_app.llm import OpenAICompatibleLLM


class ChatModel(Protocol):
    def complete_chat(
        self,
        messages: list[dict[str, Any]],
        *,
        tools: list[dict[str, Any]] | None = None,
        tool_choice: str | None = "auto",
        model: str | None = None,
        max_tokens: int | None = None,
    ) -> dict[str, Any]:
        ...


class AgentModel(Protocol):
    """Backward-compatible simple text model protocol (non-tool agents)."""

    def chat(
        self,
        question: str,
        *,
        history: list[dict[str, str]] | None = None,
        summary: dict[str, Any] | None = None,
        risk_findings: list[dict[str, Any]] | None = None,
    ) -> str:
        ...


SYSTEM_PROMPT = """你是“契察智能体”，一个能够自主使用合同审查工具的中文 AI 助手。

你可以直接回答问候、常识、系统能力、审查流程等一般问题；不需要每次先让用户上传合同。
当用户的问题需要合同审查能力时，你应当根据可用工具自行判断并调用合适的工具，而不是
依赖固定规则。可用工具来自本服务的 MCP 工具列表（7 个 review_* 工具），包括查询规则、
创建审查、读取结果等。请按需选择工具，不要在不必要的时候调用工具。

合同审查规则：
- 模型只负责抽取事实；分数、风险等级和结论由服务端规则计算。不要自行计算或修改分数。
- decision 才是结论：rejected_by_rules 表示命中否决项；needs_review 表示待补审/人工复核，
  不是通过；rule_check_cleared 只表示规则层面未发现阻断项，仍需法务终审。
- score_is_final=false 时，候选分不能当作通过依据。
- 没有审查结果时，不要编造具体合同的条款事实、风险、分数或结论；可以说明需要上传合同。
- 不要编造隐含条款、法条、外部核查结果或未提供的事实。不要给出法律终审意见。

已上传的文件列表（如有）在会话状态中；如需审查，选择对应规则并调用审查工具。
用中文清晰、简洁地回答。"""


class OpenAIAgentModel:
    """Tool-capable conversational model using the configured OpenAI-compatible endpoint."""

    def __init__(self, llm: OpenAICompatibleLLM) -> None:
        self.llm = llm

    def complete_chat(
        self,
        messages: list[dict[str, Any]],
        *,
        tools: list[dict[str, Any]] | None = None,
        tool_choice: str | None = "auto",
        model: str | None = None,
        max_tokens: int | None = None,
    ) -> dict[str, Any]:
        return self.llm.complete_chat(
            messages,
            tools=tools,
            tool_choice=tool_choice,
            model=model,
            max_tokens=max_tokens,
        )

    # --- backward compatible simple interface ---------------------------------
    def chat(
        self,
        question: str,
        *,
        history: list[dict[str, str]] | None = None,
        summary: dict[str, Any] | None = None,
        risk_findings: list[dict[str, Any]] | None = None,
    ) -> str:
        messages: list[dict[str, Any]] = [{"role": "system", "content": SYSTEM_PROMPT}]
        messages.extend(
            {
                "role": "user" if item.get("role") == "user" else "assistant",
                "content": str(item.get("content", "")),
            }
            for item in (history or [])
            if item.get("content")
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
        return self.chat(question, summary=summary, risk_findings=risk_findings)


class MockAgentModel:
    """Deterministic stand-in for offline tests and --mock-llm."""

    def complete_chat(
        self,
        messages: list[dict[str, Any]],
        *,
        tools: list[dict[str, Any]] | None = None,
        tool_choice: str | None = "auto",
        model: str | None = None,
        max_tokens: int | None = None,
    ) -> dict[str, Any]:
        # Offline mode never makes routing decisions; it replies with a
        # deterministic text response so the graph can still complete.
        last_user = ""
        for item in reversed(messages):
            if item.get("role") == "user":
                last_user = str(item.get("content") or "")
                break
        if "请审查" in last_user and any("审查结果" in str(m.get("content", "")) for m in messages):
            return {
                "role": "assistant",
                "content": "这是离线 Mock 模式生成的审查说明，不产生真实审查结论。",
                "tool_calls": [],
            }
        return {
            "role": "assistant",
            "content": f"这是离线 Mock 模式回复：已收到“{last_user[:60]}”。本模式不调用真实模型。",
            "tool_calls": [],
        }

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
                f"这是离线 Mock 模式回复：已收到“{question[:60]}”。"
                "本模式不调用真实模型，不产生真实审查结论。"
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

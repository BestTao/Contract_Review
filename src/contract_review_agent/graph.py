from __future__ import annotations

from typing import Any, TypedDict

from langgraph.checkpoint.memory import MemorySaver
from langgraph.graph import END, START, StateGraph

from .gateway import ReviewGateway
from .model import AgentModel


class AgentState(TypedDict, total=False):
    question: str
    files: list[str]
    spec_name: str
    external_facts: dict[str, Any] | None
    contract_id: str | None
    summary: dict[str, Any] | None
    risk_findings: list[dict[str, Any]]
    history: list[dict[str, str]]
    answer: str
    error: str
    job_id: str


MAX_HISTORY_MESSAGES = 20


def _append_history(
    state: AgentState, question: str, answer: str
) -> list[dict[str, str]]:
    history = list(state.get("history") or [])
    if question:
        history.append({"role": "user", "content": question})
    if answer:
        history.append({"role": "assistant", "content": answer})
    return history[-MAX_HISTORY_MESSAGES:]


def build_graph(
    gateway: ReviewGateway,
    model: AgentModel,
    *,
    checkpointer: Any | None = None,
):
    def route(state: AgentState) -> str:
        if state.get("files"):
            return "review" if state.get("spec_name") else "ask"
        if state.get("summary"):
            return "answer"
        return "chat"

    def review(state: AgentState) -> dict[str, Any]:
        try:
            result = gateway.review(
                files=list(state.get("files", [])),
                spec_name=str(state.get("spec_name") or ""),
                external_facts=state.get("external_facts"),
                contract_id=state.get("contract_id"),
                question=state.get("question"),
            )
            if result.get("ok") is False:
                return {
                    "error": str(result.get("message") or result.get("error") or "review failed"),
                    "files": [],
                    "summary": None,
                }
            return {
                "summary": result.get("summary") or {},
                "risk_findings": result.get("risk_findings") or [],
                "job_id": result.get("job_id"),
                "files": [],
                "error": "",
            }
        except Exception as exc:
            return {
                "error": f"{type(exc).__name__}: {exc}",
                "files": [],
                "summary": None,
            }

    def ask(state: AgentState) -> dict[str, Any]:
        question = state.get("question") or ""
        if state.get("files") and not state.get("spec_name"):
            answer = "请先提供规则名（spec_name）：销售合同用 sales_v6_28_1020，采购合同用 purchase_v6_26。"
        else:
            answer = "请先提供合同文件。支持 .docx、文字层 .pdf，或由外部 OCR 转成 Markdown 的 documents。"
        return {"answer": answer, "history": _append_history(state, question, answer)}

    def answer(state: AgentState) -> dict[str, Any]:
        question = state.get("question") or "请解释审查结论、主要风险和下一步建议。"
        if state.get("error"):
            text = "合同审查失败：" + str(state["error"])
            return {
                "answer": text,
                "history": _append_history(state, question, text),
            }
        summary = state.get("summary")
        if not summary:
            text = "目前没有可回答的审查结果，请先运行一次合同审查。"
            return {
                "answer": text,
                "history": _append_history(state, question, text),
            }
        try:
            text = model.chat(
                question,
                history=state.get("history") or [],
                summary=summary,
                risk_findings=state.get("risk_findings") or [],
            )
        except Exception as exc:
            text = f"模型暂时无法回答：{type(exc).__name__}: {exc}"
        return {"answer": text, "history": _append_history(state, question, text)}

    def chat(state: AgentState) -> dict[str, Any]:
        question = state.get("question") or "你好"
        try:
            text = model.chat(question, history=state.get("history") or [])
        except Exception as exc:
            text = f"模型暂时无法回答：{type(exc).__name__}: {exc}"
        return {"answer": text, "history": _append_history(state, question, text)}

    graph = StateGraph(AgentState)
    graph.add_node("route", lambda state: {})
    graph.add_node("review", review)
    graph.add_node("ask", ask)
    graph.add_node("answer", answer)
    graph.add_node("chat", chat)
    graph.add_edge(START, "route")
    graph.add_conditional_edges(
        "route",
        route,
        {"review": "review", "ask": "ask", "answer": "answer", "chat": "chat"},
    )
    graph.add_edge("review", "answer")
    graph.add_edge("ask", END)
    graph.add_edge("answer", END)
    graph.add_edge("chat", END)
    return graph.compile(checkpointer=checkpointer or MemorySaver())


class ContractReviewAgent:
    """Small LangGraph-backed conversational wrapper around ReviewGateway."""

    def __init__(
        self,
        gateway: ReviewGateway,
        model: AgentModel,
        *,
        checkpointer: Any | None = None,
    ) -> None:
        self.gateway = gateway
        self.model = model
        self.graph = build_graph(gateway, model, checkpointer=checkpointer)

    @staticmethod
    def _config(thread_id: str) -> dict[str, Any]:
        return {"configurable": {"thread_id": thread_id}}

    def review(
        self,
        files: list[str],
        spec_name: str,
        *,
        question: str | None = None,
        external_facts: dict[str, Any] | None = None,
        contract_id: str | None = None,
        thread_id: str = "default",
    ) -> AgentState:
        return self.graph.invoke(
            {
                "question": question or "请解释审查结论、主要风险和下一步建议。",
                "files": files,
                "spec_name": spec_name,
                "external_facts": external_facts,
                "contract_id": contract_id,
            },
            self._config(thread_id),
        )

    def ask(self, question: str, *, thread_id: str = "default") -> AgentState:
        return self.graph.invoke(
            {"question": question},
            self._config(thread_id),
        )

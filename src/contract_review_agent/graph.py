from __future__ import annotations

import json
import uuid
from typing import Any, TypedDict

from langgraph.checkpoint.memory import MemorySaver
from langgraph.graph import END, START, StateGraph

from contract_review_app.auth import Identity
from contract_review_app.review_service import ReviewJobService
from contract_review_app.worker import LocalWorker

from .model import SYSTEM_PROMPT, AgentModel, ChatModel
from .tools import AgentToolbox


MAX_HISTORY_MESSAGES = 24
MAX_TOOL_STEPS = 8


class AgentState(TypedDict, total=False):
    # input
    question: str
    files: list[str]
    spec_name: str
    external_facts: dict[str, Any] | None
    contract_id: str | None
    # persisted conversation state
    messages: list[dict[str, Any]]
    session_files: list[dict[str, str]]
    active_files: list[dict[str, str]]
    # results / output
    answer: str
    error: str
    job_id: str
    summary: dict[str, Any] | None
    risk_findings: list[dict[str, Any]]
    tool_trace: list[dict[str, Any]]
    tool_steps: int
    pending_tool_calls: list[dict[str, Any]]


def _json_for_model(value: Any, limit: int = 12000) -> str:
    try:
        text = json.dumps(value, ensure_ascii=False, default=str)
    except Exception:
        text = str(value)
    if len(text) > limit:
        text = text[:limit] + "…(truncated)"
    return text


def _prepare_user_message(state: AgentState) -> str:
    parts: list[str] = []
    question = state.get("question") or ""
    if question:
        parts.append(question)
    active = state.get("active_files") or []
    if active:
        listing = "\n".join(
            f"- {item.get('name')} (file_id={item.get('id')})" for item in active
        )
        parts.append(f"\n[本轮新上传的文件，尚未审查]\n{listing}")
    else:
        prior = state.get("session_files") or []
        if prior:
            listing = "\n".join(
                f"- {item.get('name')} (file_id={item.get('id')})" for item in prior
            )
            parts.append(f"\n[本会话已上传但当前未用于审查的文件]\n{listing}")
    if state.get("spec_name"):
        parts.append(f"\n[用户选择的规则: {state['spec_name']}]")
    return "\n".join(parts) if parts else "你好"


def _compact_review_context(job_id: str, summary: dict[str, Any], findings: list[dict[str, Any]]) -> str:
    keys = (
        "decision", "decision_label", "reasons", "score", "max_score", "score_is_final",
        "risk_level", "status", "veto_count", "uncertain_count", "fact_gap_count",
        "risk_finding_summary", "report_path", "pdf_report_path", "docx_report_path",
    )
    compact = {key: summary.get(key) for key in keys if key in summary}
    compact["job_id"] = job_id
    compact["risk_findings"] = findings[:10]
    return json.dumps(compact, ensure_ascii=False, default=str)


def build_graph(
    service: ReviewJobService,
    model: ChatModel,
    *,
    identity: Identity,
    checkpointer: Any | None = None,
    max_steps: int = MAX_TOOL_STEPS,
):
    """Build a real LLM-driven tool-calling agent loop.

    There is no keyword router here. The model receives the actual MCP tool
    definitions and decides, turn by turn, whether to call a tool or answer.
    """
    toolbox = AgentToolbox(service, getattr(model, "llm", model), identity=identity)
    worker = LocalWorker(service, getattr(model, "llm", model))

    def begin(state: AgentState) -> dict[str, Any]:
        messages = list(state.get("messages") or [])
        if not messages or messages[0].get("role") != "system":
            messages.insert(0, {"role": "system", "content": SYSTEM_PROMPT})
        messages.append({"role": "user", "content": _prepare_user_message(state)})
        has_new_files = bool(state.get("active_files"))
        return {
            "messages": messages,
            "answer": "",
            "error": "",
            "job_id": "" if has_new_files else (state.get("job_id") or ""),
            "summary": None if has_new_files else state.get("summary"),
            "risk_findings": [] if has_new_files else list(state.get("risk_findings") or []),
            "tool_trace": [],
            "tool_steps": 0,
            "pending_tool_calls": [],
        }

    def agent(state: AgentState) -> dict[str, Any]:
        messages = list(state.get("messages") or [])
        steps = int(state.get("tool_steps") or 0)
        try:
            response = model.complete_chat(
                messages,
                tools=toolbox.schemas,
                tool_choice="auto",
            )
        except Exception as exc:
            return {
                "error": f"{type(exc).__name__}: {exc}",
                "pending_tool_calls": [],
            }
        tool_calls = response.get("tool_calls") or []
        if not tool_calls and not (response.get("content") or "").strip():
            return {
                "messages": messages,
                "pending_tool_calls": [],
                "answer": "",
                "error": "模型未返回内容或工具调用",
            }
        if not tool_calls:
            return {
                "messages": messages,
                "pending_tool_calls": [],
                "answer": response.get("content") or "",
                "tool_steps": steps + 1,
            }
        assistant_message = {
            "role": "assistant",
            "content": response.get("content") or "",
        }
        if tool_calls:
            assistant_message["tool_calls"] = tool_calls
        messages.append(assistant_message)
        if tool_calls and steps >= max_steps:
            # Stop runaway tool loops; keep the model's final text if any.
            return {
                "messages": messages,
                "pending_tool_calls": [],
                "answer": response.get("content") or "工具调用次数已达上限，已停止继续调用。",
            }
        return {
            "messages": messages,
            "pending_tool_calls": tool_calls,
            "answer": response.get("content") or "",
        }

    def execute_tools(state: AgentState) -> dict[str, Any]:
        messages = list(state.get("messages") or [])
        trace = list(state.get("tool_trace") or [])
        steps = int(state.get("tool_steps") or 0)
        summary = state.get("summary")
        risk_findings = list(state.get("risk_findings") or [])
        job_id = state.get("job_id") or ""
        active = list(state.get("active_files") or [])
        session_files = list(state.get("session_files") or [])
        error = ""
        for call in state.get("pending_tool_calls") or []:
            function = call.get("function") or {}
            name = str(function.get("name") or "")
            raw_arguments = function.get("arguments") or "{}"
            try:
                arguments = (
                    json.loads(raw_arguments)
                    if isinstance(raw_arguments, str)
                    else raw_arguments
                )
                if not isinstance(arguments, dict):
                    raise ValueError("tool arguments must be a JSON object")
            except Exception as exc:
                arguments = {}
                tool_result = {"ok": False, "message": f"invalid tool arguments: {exc}"}
            else:
                if name == "review_contract" and not arguments.get("spec_name"):
                    arguments["spec_name"] = state.get("spec_name") or "sales_v6_28_1020"
                tool_result = _execute_agent_tool(
                    toolbox,
                    worker,
                    name,
                    arguments,
                    active_files=active,
                    session_files=session_files,
                    default_spec=state.get("spec_name") or "sales_v6_28_1020",
                    external_facts=state.get("external_facts"),
                    contract_id=state.get("contract_id"),
                    job_id=job_id,
                )
            # Pull structured result state out of the tool result envelope.
            if isinstance(tool_result, dict):
                inner = tool_result.get("result")
                if isinstance(inner, dict):
                    if inner.get("summary") and isinstance(inner["summary"], dict):
                        summary = inner["summary"]
                    if isinstance(inner.get("risk_findings"), list):
                        risk_findings = inner["risk_findings"]
                    if inner.get("job_id"):
                        job_id = str(inner["job_id"])
                    if inner.get("ok") is False:
                        error = str(inner.get("message") or "tool failed")
                if tool_result.get("summary") and isinstance(tool_result["summary"], dict):
                    summary = tool_result["summary"]
                if isinstance(tool_result.get("risk_findings"), list):
                    risk_findings = tool_result["risk_findings"]
                if tool_result.get("job_id"):
                    job_id = str(tool_result["job_id"])
                if tool_result.get("ok") is False:
                    error = str(tool_result.get("message") or "tool failed")
                if name == "review_contract" and tool_result.get("ok") is True:
                    summary = tool_result.get("summary") or summary
                    risk_findings = tool_result.get("risk_findings") or risk_findings
                    job_id = str(tool_result.get("job_id") or job_id)
                if name in {"review_result", "review_finalize", "review_contract"} and not error:
                    # review_result returns summary nested under "summary".
                    if isinstance(tool_result.get("summary"), dict):
                        summary = tool_result["summary"]
            trace.append(
                {
                    "name": name,
                    "arguments": arguments,
                    "ok": bool(tool_result.get("ok", True)) if isinstance(tool_result, dict) else True,
                }
            )
            messages.append(
                {
                    "role": "tool",
                    "tool_call_id": call.get("id") or f"call_{uuid.uuid4().hex[:8]}",
                    "name": name,
                    "content": _json_for_model(tool_result),
                }
            )
        steps += 1
        return {
            "messages": messages,
            "pending_tool_calls": [],
            "tool_trace": trace,
            "tool_steps": steps,
            "summary": summary,
            "risk_findings": risk_findings,
            "job_id": job_id,
            "error": error,
        }

    def finish(state: AgentState) -> dict[str, Any]:
        messages = list(state.get("messages") or [])
        answer = state.get("answer") or ""
        if state.get("error") and not answer:
            answer = f"处理失败：{state['error']}"
        if not answer:
            answer = "已完成。"
        # Trim history for storage; keep system message and recent messages.
        system = messages[:1]
        tail = messages[1:][-MAX_HISTORY_MESSAGES:]
        # Drop dangling tool messages without an assistant tool call (should not happen).
        cleaned: list[dict[str, Any]] = []
        for item in tail:
            if item.get("role") == "tool":
                continue
            cleaned.append(item)
        # Keep only final assistant text as history? Tool calls are not needed
        # for later turns; preserving plain user/assistant text is sufficient.
        compact: list[dict[str, Any]] = [system[0]] if system else []
        for item in cleaned:
            if item.get("role") == "user":
                compact.append({"role": "user", "content": item.get("content") or ""})
            elif item.get("role") == "assistant" and (item.get("content") or "").strip():
                compact.append({"role": "assistant", "content": item.get("content") or ""})
        if not compact or compact[-1].get("role") != "assistant" or compact[-1].get("content") != answer:
            compact.append({"role": "assistant", "content": answer})
        compact = compact[:1] + compact[1:][-MAX_HISTORY_MESSAGES:]
        # Carry a compact review summary forward so follow-up questions do not
        # require the model to re-run the review; include a short review context
        # as a system-level note for the next turn.
        summary = state.get("summary")
        if isinstance(summary, dict) and summary:
            review_context = _compact_review_context(state.get("job_id") or "", summary, state.get("risk_findings") or [])
            compact.append({"role": "user", "content": "[会话审查上下文] " + review_context})
            compact.append({"role": "assistant", "content": "已记录本次审查结果，后续可据此回答追问。"})
        return {
            "messages": compact,
            "answer": answer,
            "active_files": [],
            "pending_tool_calls": [],
        }

    graph = StateGraph(AgentState)
    graph.add_node("begin", begin)
    graph.add_node("agent", agent)
    graph.add_node("tools", execute_tools)
    graph.add_node("finish", finish)
    graph.add_edge(START, "begin")
    graph.add_edge("begin", "agent")
    graph.add_conditional_edges(
        "agent",
        lambda state: "tools" if state.get("pending_tool_calls") else "finish",
        {"tools": "tools", "finish": "finish"},
    )
    graph.add_edge("tools", "agent")
    graph.add_edge("finish", END)
    return graph.compile(checkpointer=checkpointer or MemorySaver())


def _execute_agent_tool(
    toolbox: AgentToolbox,
    worker: LocalWorker,
    name: str,
    arguments: dict[str, Any],
    *,
    active_files: list[dict[str, str]],
    session_files: list[dict[str, str]],
    default_spec: str,
    external_facts: dict[str, Any] | None,
    contract_id: str | None,
    job_id: str | None = None,
) -> dict[str, Any]:
    """Execute a model-chosen tool with session file references resolved safely."""
    args = dict(arguments)
    if name in {"review_result", "review_finalize", "review_next_task", "review_submit"}:
        requested = args.get("job_id")
        if (not requested or str(requested).lower() in {"latest", "current", "last"}) and job_id:
            args["job_id"] = job_id
        if not args.get("job_id"):
            return {"ok": False, "message": "本会话还没有已完成的审查任务"}
    # The model never receives raw host paths. It references uploaded files by
    # file_id/name; resolve those to this session's copied files only.
    if name == "review_start" and not args.get("file_paths"):
        refs = args.get("file_ids") or args.get("file_names")
        if isinstance(refs, list) and refs:
            mapping = {item["id"]: item["path"] for item in session_files}
            by_name = {item["name"]: item["path"] for item in session_files}
            paths = []
            for ref in refs:
                if ref in mapping:
                    paths.append(mapping[ref])
                elif ref in by_name:
                    paths.append(by_name[ref])
                else:
                    return {"ok": False, "message": f"unknown file reference: {ref}"}
            args["file_paths"] = paths
        elif active_files:
            args["file_paths"] = [item["path"] for item in active_files]
        args.pop("file_ids", None)
        args.pop("file_names", None)
    if name == "review_start":
        args.setdefault("spec_name", default_spec)
        if not args.get("spec_name"):
            args["spec_name"] = default_spec
        if external_facts and not args.get("external_facts"):
            args["external_facts"] = external_facts
        if contract_id and not args.get("contract_id"):
            args["contract_id"] = contract_id
    if name == "review_contract":
        if not args.get("file_path") and not args.get("file_url") and not args.get("file_base64"):
            candidates = active_files or session_files
            if candidates:
                args["file_path"] = candidates[-1]["path"]
        args.setdefault("spec_name", default_spec)
        if external_facts and not args.get("external_facts"):
            args["external_facts"] = external_facts
    if name in {"review_result", "review_finalize", "review_next_task", "review_submit"}:
        pass
    # Some models use file_paths for review_contract; map it.
    if name == "review_contract" and args.get("file_paths") and not args.get("file_path"):
        paths = args.pop("file_paths")
        if isinstance(paths, list) and paths:
            args["file_path"] = paths[0]
    result = toolbox.execute(name, args)
    if name == "review_result" and isinstance(result, dict):
        # Ensure the final structured summary is available to the loop.
        if isinstance(result.get("summary"), dict):
            return result
        if isinstance(result.get("result"), dict):
            return {"ok": result.get("ok", True), "summary": result["result"].get("summary"), "risk_findings": result["result"].get("risk_findings", []), "job_id": result.get("job_id")}
    return result


class ContractReviewAgent:
    """LangGraph-backed tool-calling agent over the existing review service."""

    def __init__(
        self,
        service: ReviewJobService,
        model: ChatModel,
        *,
        identity: Identity,
        checkpointer: Any | None = None,
        max_steps: int = MAX_TOOL_STEPS,
    ) -> None:
        self.service = service
        self.model = model
        self.identity = identity
        self.checkpointer = checkpointer or MemorySaver()
        self.graph = build_graph(
            service,
            model,
            identity=identity,
            checkpointer=self.checkpointer,
            max_steps=max_steps,
        )

    @staticmethod
    def _config(thread_id: str) -> dict[str, Any]:
        return {"configurable": {"thread_id": thread_id}}

    def chat(
        self,
        message: str,
        *,
        file_paths: list[str] | None = None,
        file_names: list[str] | None = None,
        spec_name: str | None = None,
        external_facts: dict[str, Any] | None = None,
        contract_id: str | None = None,
        thread_id: str = "default",
    ) -> AgentState:
        config = self._config(thread_id)
        previous = self.graph.get_state(config).values or {}
        session_files = list(previous.get("session_files") or [])
        active: list[dict[str, str]] = []
        if file_paths:
            existing_ids = {item["id"] for item in session_files}
            for index, path in enumerate(file_paths):
                name = (file_names or [None] * len(file_paths))[index] if file_names and index < len(file_names) else None
                if not name:
                    from pathlib import Path
                    original = Path(path).name
                    # Strip the uuid prefix added by upload handling when present.
                    parts = original.split("_", 1)
                    name = parts[1] if len(parts) == 2 and len(parts[0]) == 32 else original
                file_id = f"file_{uuid.uuid4().hex[:8]}"
                while file_id in existing_ids:
                    file_id = f"file_{uuid.uuid4().hex[:8]}"
                item = {"id": file_id, "name": name, "path": str(path)}
                session_files.append(item)
                active.append(item)
                existing_ids.add(file_id)
        return self.graph.invoke(
            {
                "question": message or "",
                "active_files": active,
                "session_files": session_files[-12:],
                "spec_name": spec_name or "sales_v6_28_1020",
                "external_facts": external_facts,
                "contract_id": contract_id,
                "answer": "",
            },
            config,
        )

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
        """Compatibility helper: sends an explicit review request to the same graph."""
        return self.chat(
            question or "请审查这份合同，解释审查结论、主要风险和下一步建议。",
            file_paths=files,
            spec_name=spec_name,
            external_facts=external_facts,
            contract_id=contract_id,
            thread_id=thread_id,
        )

    def ask(self, question: str, *, thread_id: str = "default") -> AgentState:
        return self.chat(question, thread_id=thread_id)

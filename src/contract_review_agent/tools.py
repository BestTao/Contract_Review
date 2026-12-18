from __future__ import annotations

import json
import time
from pathlib import Path
from typing import Any

from contract_review_app.auth import (
    current_identity,
    reset_current_identity,
    set_current_identity,
)
from contract_review_app.mcp_server import build_server
from contract_review_app.review_service import ReviewJobService
from contract_review_app.worker import LocalWorker


def _mcp_tool_definitions(server: Any) -> list[dict[str, Any]]:
    response = server.handle_message({"jsonrpc": "2.0", "id": "agent-tools", "method": "tools/list"})
    tools = (response or {}).get("result", {}).get("tools", [])
    return [
        {
            "type": "function",
            "function": {
                "name": tool["name"],
                "description": tool.get("description", ""),
                "parameters": tool.get("inputSchema") or {"type": "object", "properties": {}},
            },
        }
        for tool in tools
    ]


def _call_mcp_tool(server: Any, name: str, arguments: dict[str, Any]) -> dict[str, Any]:
    response = server.handle_message(
        {
            "jsonrpc": "2.0",
            "id": "agent-call",
            "method": "tools/call",
            "params": {"name": name, "arguments": arguments},
        }
    )
    if not response:
        return {"ok": False, "message": "empty MCP response"}
    if response.get("error"):
        return {"ok": False, "message": response["error"].get("message", "MCP error")}
    result = response.get("result") or {}
    structured = result.get("structuredContent")
    if isinstance(structured, dict) and structured.get("error"):
        return {"ok": False, "message": structured["error"].get("message", "tool error")}
    if result.get("isError"):
        text = ""
        for item in result.get("content") or []:
            if isinstance(item, dict) and item.get("type") == "text":
                text = item.get("text", "")
                break
        return {"ok": False, "message": text or "tool error"}
    if structured is not None:
        return structured if isinstance(structured, dict) else {"ok": True, "result": structured}
    for item in result.get("content") or []:
        if isinstance(item, dict) and item.get("type") == "text":
            try:
                parsed = json.loads(item.get("text", ""))
            except ValueError:
                return {"ok": True, "result": item.get("text", "")}
            if isinstance(parsed, dict):
                return parsed
    return {"ok": True, "result": result}


def _run_review_to_completion(
    service: ReviewJobService, worker: LocalWorker, job_id: str, identity: Any
) -> dict[str, Any]:
    """Execute the persisted review job and wait for its final summary."""
    worker.run_job(job_id, identity=identity)
    result = service.result(job_id, identity=identity, detail="summary")
    return result


class AgentToolbox:
    """Expose the real MCP tools to the LLM-driven LangGraph agent.

    The model receives the same tool names/schemas as external MCP clients.
    This class only executes tool calls chosen by the model; it contains no
    keyword routing and never invents facts or scores.
    """

    # Tools the chat model sees. Lower-level MCP tools remain available to
    # external MCP clients; for a conversational agent the high-level review
    # tool is safer and clearer than making the model drive every shard.
    EXPOSED_TOOLS = ("review_capabilities", "review_contract", "review_result")

    def __init__(
        self,
        service: ReviewJobService,
        llm: Any,
        *,
        identity: Any,
        max_steps: int = 8,
    ) -> None:
        self.service = service
        self.llm = llm
        self.identity = identity
        self.max_steps = max_steps
        self.server = build_server(service=service, llm_factory=lambda: llm)
        all_schemas = _mcp_tool_definitions(self.server)
        self.schemas = [
            schema
            for schema in all_schemas
            if schema.get("function", {}).get("name") in self.EXPOSED_TOOLS
        ]
        for schema in self.schemas:
            function = schema.get("function", {})
            if function.get("name") == "review_contract":
                function["description"] = (
                    "对当前会话已上传的合同执行完整规则审查并返回结论摘要。"
                    "用户要求审查合同时优先调用。不需要也不能传入本机文件路径；"
                    "服务会自动使用本会话上传的文件。"
                )
                function["parameters"] = {
                    "type": "object",
                    "properties": {
                        "spec_name": {
                            "type": "string",
                            "enum": ["sales_v6_28_1020", "purchase_v6_26"],
                            "description": "销售合同用 sales_v6_28_1020，采购合同用 purchase_v6_26。",
                        },
                        "contract_id": {"type": "string"},
                        "external_facts": {"type": "object"},
                    },
                    "required": ["spec_name"],
                    "additionalProperties": False,
                }

    def execute(self, name: str, arguments: dict[str, Any]) -> dict[str, Any]:
        token = set_current_identity(self.identity)
        try:
            if name == "review_contract":
                return self.run_full_review_from_args(arguments)
            if name in {"review_start", "review_next_task", "review_submit", "review_finalize", "review_result", "review_capabilities"}:
                result = _call_mcp_tool(self.server, name, arguments)
            else:
                return {"ok": False, "message": f"unknown tool: {name}"}
            return result
        finally:
            reset_current_identity(token)

    def run_full_review_from_args(self, arguments: dict[str, Any]) -> dict[str, Any]:
        files = arguments.get("file_paths") or arguments.get("file_path") or []
        if isinstance(files, str):
            files = [files]
        if not isinstance(files, list) or not files:
            return {"ok": False, "message": "本会话没有可用于审查的已上传合同文件"}
        return self.run_full_review(
            file_paths=[str(item) for item in files],
            spec_name=str(arguments.get("spec_name") or "sales_v6_28_1020"),
            external_facts=arguments.get("external_facts"),
            contract_id=arguments.get("contract_id"),
        )

    def run_full_review(
        self,
        *,
        file_paths: list[str],
        spec_name: str,
        external_facts: dict[str, Any] | None = None,
        contract_id: str | None = None,
    ) -> dict[str, Any]:
        """Run the persisted review workflow synchronously, reusing the service.

        This is a tool implementation for the explicit review action, not a
        routing decision. The model chooses when to call ``review_contract``
        or ``review_start``.
        """
        started = self.service.start(
            spec_name,
            identity=self.identity,
            file_paths=file_paths,
            external_facts=external_facts,
            contract_id=contract_id,
        )
        job_id = started["job_id"]
        LocalWorker(self.service, self.llm).run_job(job_id, identity=self.identity)
        deadline = time.time() + 600
        while True:
            result = self.service.result(job_id, identity=self.identity, detail="summary")
            if result.get("ok") is False:
                return {
                    "ok": False,
                    "job_id": job_id,
                    "message": str(result.get("message") or "review failed"),
                }
            if result.get("ready", True) is not False:
                break
            if time.time() >= deadline:
                return {
                    "ok": False,
                    "job_id": job_id,
                    "message": "review still running or finalizing after timeout",
                }
            time.sleep(0.2)
        summary = result.get("summary") or {}
        findings: list[dict[str, Any]] = []
        if summary:
            try:
                findings = self.service.result(
                    job_id,
                    identity=self.identity,
                    detail="section",
                    section="risk_findings",
                    limit=20,
                ).get("items", [])
            except Exception:
                findings = []
        return {
            "ok": bool(result.get("ok", True)),
            "job_id": job_id,
            "summary": summary,
            "risk_findings": findings,
        }

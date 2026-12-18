from __future__ import annotations

import base64
import threading
import time
import uuid
from pathlib import Path
from typing import Any, Callable

from contract_mcp.server_core import JsonRpcMcpServer, ToolDefinition

from .auth import AuthError, current_identity
from .config import DEFAULT_RULES_DIR, DEFAULT_SPEC_NAME, DEFAULT_WORKSPACE, LLMSettings
from .llm import LLMClient, OpenAICompatibleLLM
from .review_service import ReviewJobService, ServiceError
from .worker import LocalWorker


def _guard(fn: Callable[[], dict[str, Any]]) -> dict[str, Any]:
    try:
        return fn()
    except ServiceError as exc:
        return {
            "ok": False,
            "code": exc.code,
            "message": exc.message,
            "details": exc.details,
        }
    except AuthError as exc:
        return {"ok": False, "code": 40003, "message": str(exc)}
    except Exception as exc:
        return {"ok": False, "code": 50000, "message": f"{type(exc).__name__}: {exc}"}


def build_server(
    *,
    workspace: Path | None = None,
    rules_dir: Path | None = None,
    service: ReviewJobService | None = None,
    llm_factory: Callable[[], LLMClient] | None = None,
) -> JsonRpcMcpServer:
    service = service or ReviewJobService(
        workspace=(workspace or DEFAULT_WORKSPACE).resolve(),
        rules_dir=(rules_dir or DEFAULT_RULES_DIR).resolve(),
    )
    workspace = service.workspace
    rules_dir = service.rules_dir

    def review_start(args: dict[str, Any]) -> dict[str, Any]:
        identity = current_identity()
        return _guard(
            lambda: service.start(
                args["spec_name"],
                identity=identity,
                file_paths=args.get("file_paths"),
                documents=args.get("documents"),
                file_url=args.get("file_url"),
                file_urls=args.get("file_urls"),
                file_names=args.get("file_names"),
                review_id=args.get("review_id"),
                customer_type=args.get("customer_type") or "未知",
                external_facts=args.get("external_facts"),
                contract_id=args.get("contract_id"),
            )
        )

    def review_next_task(args: dict[str, Any]) -> dict[str, Any]:
        identity = current_identity()
        return _guard(
            lambda: service.next_task(
                args["job_id"], identity=identity, task_type=args.get("task_type")
            )
        )

    def review_submit(args: dict[str, Any]) -> dict[str, Any]:
        identity = current_identity()
        return _guard(
            lambda: service.submit(
                args["job_id"], args["task_id"], args["result"], identity=identity
            )
        )

    def review_finalize(args: dict[str, Any]) -> dict[str, Any]:
        identity = current_identity()
        return _guard(
            lambda: service.finalize(
                args["job_id"],
                identity=identity,
                wait_seconds=args.get("wait_seconds") or 0,
            )
        )

    def review_result(args: dict[str, Any]) -> dict[str, Any]:
        identity = current_identity()
        return _guard(
            lambda: service.result(
                args["job_id"],
                identity=identity,
                detail=args.get("detail") or "summary",
                section=args.get("section"),
                offset=args.get("offset") or 0,
                limit=args.get("limit", 50),
            )
        )

    def review_capabilities(_: dict[str, Any]) -> dict[str, Any]:
        return service.capabilities()

    def review_contract(args: dict[str, Any]) -> dict[str, Any]:
        identity = current_identity()

        def run() -> dict[str, Any]:
            sources = [
                bool(args.get("file_url")),
                bool(args.get("file_base64")),
                bool(args.get("file_path")),
            ]
            if sum(sources) != 1:
                raise ServiceError(
                    40000, "provide exactly one of file_url / file_base64 / file_path"
                )
            common = {
                "identity": identity,
                "review_id": args.get("review_id"),
                "customer_type": args.get("customer_type") or "未知",
                "external_facts": args.get("external_facts"),
            }
            if args.get("file_url"):
                started = service.start(
                    args["spec_name"], file_url=args["file_url"], **common
                )
            elif args.get("file_path"):
                started = service.start(
                    args["spec_name"], file_paths=[args["file_path"]], **common
                )
            else:
                file_name = args.get("file_name")
                if not isinstance(file_name, str) or not file_name.strip():
                    raise ServiceError(40000, "file_name is required with file_base64")
                encoded = str(args["file_base64"]).strip()
                if encoded.startswith("data:") and "," in encoded:
                    encoded = encoded.split(",", 1)[1]
                try:
                    raw = base64.b64decode(encoded, validate=True)
                except Exception as exc:
                    raise ServiceError(40000, "file_base64 is not valid Base64") from exc
                if len(raw) > 5 * 1024 * 1024:
                    raise ServiceError(40000, "file_base64 exceeds the 5MB compatibility limit")
                upload_dir = service.workspace / "uploads"
                upload_dir.mkdir(parents=True, exist_ok=True)
                upload_path = upload_dir / f"{uuid.uuid4().hex}_{Path(file_name).name}"
                upload_path.write_bytes(raw)
                started = service.start(
                    args["spec_name"], file_paths=[str(upload_path)], **common
                )

            llm = llm_factory() if llm_factory else OpenAICompatibleLLM(LLMSettings.from_env())
            worker = LocalWorker(service, llm)
            job_id = started["job_id"]
            wait_seconds = args.get("wait_seconds") or 0
            if not isinstance(wait_seconds, int) or isinstance(wait_seconds, bool):
                raise ServiceError(40000, "wait_seconds must be an integer")
            wait_seconds = min(max(wait_seconds, 0), 500)
            if wait_seconds == 0:
                def background() -> None:
                    try:
                        worker.run_job(job_id, identity=identity)
                    except Exception as exc:
                        service._fail(job_id, exc)  # noqa: SLF001

                threading.Thread(target=background, daemon=True).start()
                result = {
                    "ok": True,
                    "job_id": job_id,
                    "status": "RUNNING",
                    "estimated_seconds": 120,
                    "next": f"review_result(job_id='{job_id}')",
                    "note": "Review submitted; poll review_result.",
                }
            else:
                def background_wait() -> None:
                    try:
                        worker.run_job(job_id, identity=identity)
                    except Exception as exc:
                        service._fail(job_id, exc)  # noqa: SLF001

                thread = threading.Thread(target=background_wait, daemon=True)
                thread.start()
                deadline = time.time() + wait_seconds
                result = {
                    "ok": True,
                    "job_id": job_id,
                    "status": "RUNNING",
                    "next": f"review_result(job_id='{job_id}')",
                }
                while time.time() < deadline:
                    summary = service.result(job_id, identity=identity, detail="summary")
                    if summary.get("ready", True) is not False:
                        result = summary
                        break
                    if summary.get("status") == "FAILED":
                        result = summary
                        break
                    time.sleep(0.2)
                else:
                    result["wait_seconds_used"] = wait_seconds
                    result["note"] = "Still running; poll review_result."
            if args.get("cust_contract_data"):
                result["warnings"] = [
                    "cust_contract_data is deprecated and ignored; use external_facts."
                ]
            return result

        return _guard(run)

    start_schema = {
        "type": "object",
        "properties": {
            "spec_name": {"type": "string", "description": "规则名；先调用 review_capabilities"},
            "file_paths": {
                "type": "array",
                "minItems": 1,
                "items": {"type": "string"},
                "description": "本机可读的 .docx 或文字层 .pdf 路径；与 documents/file_url(s) 互斥",
            },
            "documents": {
                "type": "array",
                "minItems": 1,
                "items": {
                    "type": "object",
                    "properties": {
                        "file_name": {"type": "string"},
                        "markdown": {"type": "string"},
                        "pages": {"type": "integer"},
                    },
                    "required": ["file_name", "markdown"],
                    "additionalProperties": False,
                },
                "description": "已解析好的 Markdown 文档；与 file_paths/file_url(s) 互斥",
            },
            "file_url": {"type": "string", "description": "公开 HTTP(S) 文件地址；与其它模式互斥"},
            "file_urls": {
                "type": "array",
                "minItems": 1,
                "items": {"type": "string"},
            },
            "file_names": {
                "type": "array",
                "items": {"type": "string"},
                "description": "仅用于 file_url(s)，按顺序覆盖下载文件名",
            },
            "review_id": {"type": "string"},
            "contract_id": {"type": "string"},
            "customer_type": {"type": "string"},
            "external_facts": {
                "type": "object",
                "description": "调用方提供的外部事实；没有就省略，不要编造",
            },
        },
        "required": ["spec_name"],
        "additionalProperties": False,
    }

    legacy_schema = {
        "type": "object",
        "properties": {
            "file_url": {"type": "string"},
            "file_base64": {"type": "string"},
            "file_path": {"type": "string"},
            "file_name": {"type": "string"},
            "spec_name": {"type": "string"},
            "review_id": {"type": "string"},
            "customer_type": {"type": "string"},
            "cust_contract_data": {"type": "object"},
            "external_facts": {"type": "object"},
            "wait_seconds": {"type": "integer", "minimum": 0, "maximum": 500},
        },
        "required": ["spec_name"],
        "additionalProperties": False,
    }

    tools = [
        ToolDefinition(
            name="review_capabilities",
            description="列出内置规则、7 工具流程、数据源配置接口和能力边界。",
            input_schema={"type": "object", "properties": {}, "additionalProperties": False},
            handler=review_capabilities,
        ),
        ToolDefinition(
            name="review_start",
            description=(
                "创建持久化审查任务，返回 job_id。支持 file_paths、documents 或 file_url(s) 三种互斥输入。"
                "随后循环 review_next_task -> 外部模型回答 -> review_submit，直到 type=done，再 review_finalize。"
            ),
            input_schema=start_schema,
            handler=review_start,
        ),
        ToolDefinition(
            name="review_next_task",
            description="领取下一个 manifest/extraction 任务；返回 type=waiting 时稍后重试，type=done 时调用 review_finalize。",
            input_schema={
                "type": "object",
                "properties": {
                    "job_id": {"type": "string"},
                    "task_type": {"type": "string", "enum": ["manifest", "extraction"]},
                },
                "required": ["job_id"],
                "additionalProperties": False,
            },
            handler=review_next_task,
        ),
        ToolDefinition(
            name="review_submit",
            description="提交一个任务结果。校验失败可重试，同一 task_id 同内容幂等、不同内容冲突。",
            input_schema={
                "type": "object",
                "properties": {
                    "job_id": {"type": "string"},
                    "task_id": {"type": "string"},
                    "result": {"type": "object"},
                },
                "required": ["job_id", "task_id", "result"],
                "additionalProperties": False,
            },
            handler=review_submit,
        ),
        ToolDefinition(
            name="review_finalize",
            description="所有任务完成后归并事实、确定性评分、敏感词扫描并生成 Markdown/HTML 报告。",
            input_schema={
                "type": "object",
                "properties": {
                    "job_id": {"type": "string"},
                    "wait_seconds": {"type": "integer", "minimum": 0, "maximum": 60},
                },
                "required": ["job_id"],
                "additionalProperties": False,
            },
            handler=review_finalize,
        ),
        ToolDefinition(
            name="review_result",
            description="读取任务结果：summary（默认）、full 或 section 分页。",
            input_schema={
                "type": "object",
                "properties": {
                    "job_id": {"type": "string"},
                    "detail": {"type": "string", "enum": ["summary", "full", "section"]},
                    "section": {
                        "type": "string",
                        "enum": [
                            "modules",
                            "vetoes",
                            "uncertain_subchecks",
                            "fact_gaps",
                            "risk_findings",
                            "risk_finding_summary",
                            "subcheck_appendix",
                            "report",
                            "diagnostics",
                            "degraded_documents",
                            "sensitive_hit",
                            "contract_metadata",
                            "cleanup_hint",
                        ],
                    },
                    "offset": {"type": "integer", "minimum": 0},
                    "limit": {"type": "integer", "minimum": 0},
                },
                "required": ["job_id"],
                "additionalProperties": False,
            },
            handler=review_result,
        ),
        ToolDefinition(
                name="review_contract",
                description=(
                    "[deprecated] 一步式兼容入口。支持 file_url/file_base64/file_path 等旧参数；"
                    "wait_seconds=0 时后台运行并立即返回 job_id，传入秒数时等待至该时限。"
                    "生产集成优先使用分步工具。"
                ),
            input_schema=legacy_schema,
            handler=review_contract,
        ),
    ]
    server = JsonRpcMcpServer(
        server_name="contract-review-service", version="0.5.1", tools=tools
    )
    server.review_service = service  # type: ignore[attr-defined]
    server.review_workspace = workspace  # type: ignore[attr-defined]
    server.review_rules_dir = rules_dir  # type: ignore[attr-defined]
    return server

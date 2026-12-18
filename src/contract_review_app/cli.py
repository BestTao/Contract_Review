from __future__ import annotations

import argparse
import json
import os
import sys
from pathlib import Path

from . import __version__
from .auth import Identity
from .config import (
    DEFAULT_RULES_DIR,
    DEFAULT_SPEC_NAME,
    DEFAULT_WORKSPACE,
    LLMSettings,
    PROJECT_ROOT,
    load_dotenv,
)
from .llm import OpenAICompatibleLLM
from .mock_llm import MockLLMClient
from .review_service import ReviewJobService, ServiceError
from .worker import LocalWorker


def _ensure_utf8_pipes() -> None:
    for stream in (sys.stdout, sys.stderr):
        try:
            if not stream.isatty():
                stream.reconfigure(encoding="utf-8", errors="replace")
        except (AttributeError, OSError, ValueError):
            pass


def _workspace(value: str | None) -> Path:
    if value:
        result = Path(value).expanduser().resolve()
    else:
        configured = os.environ.get("CONTRACT_REVIEW_WORKSPACE")
        result = (
            Path(configured).expanduser().resolve() if configured else DEFAULT_WORKSPACE
        )
    os.environ["CONTRACT_MCP_WORKSPACE"] = str(result)
    return result


def _identity() -> Identity:
    return Identity(
        os.environ.get("CONTRACT_REVIEW_CLI_TENANT", "local"),
        os.environ.get("CONTRACT_REVIEW_CLI_USER", "cli"),
    )


def _service(args: argparse.Namespace) -> ReviewJobService:
    return ReviewJobService(
        workspace=_workspace(args.workspace),
        rules_dir=DEFAULT_RULES_DIR,
        max_input_mb=int(os.environ.get("CONTRACT_REVIEW_MAX_INPUT_MB", "10")),
    )


def _print_progress(message: str) -> None:
    print(f"  - {message}", file=sys.stderr)


def _print_summary(summary: dict) -> None:
    print("")
    print(f"规则：{summary.get('spec_name')}")
    print(f"结论：{summary.get('decision_label')}")
    if summary.get("decision") == "rejected_by_rules":
        print(f"否决项：{summary.get('veto_count')} 条；不建议签署。")
    elif summary.get("score_is_final"):
        print(f"得分：{summary.get('score'):g} / {summary.get('max_score'):g}（最终）")
    else:
        print(
            f"候选分：{summary.get('score'):g} / {summary.get('max_score'):g}"
            "（非最终，不能当作通过）"
        )
    print(
        f"状态：{summary.get('status')}；未判定 {summary.get('uncertain_count')} 项；"
        f"事实缺口 {summary.get('fact_gap_count')} 项；否决 {summary.get('veto_count')} 项"
    )
    if summary.get("reasons"):
        print("阻断原因：" + ", ".join(summary["reasons"]))
    print(f"报告：{summary.get('report_path')}")
    print(f"HTML 报告：{summary.get('html_report_path')}")
    print(f"任务记录：{summary.get('job_id')}")
    print("规则引擎预筛结果，不替代法务终审。")


def _cmd_rules(args: argparse.Namespace) -> int:
    service = _service(args)
    rules = service.list_rules()
    if args.json:
        print(json.dumps(rules, ensure_ascii=False, indent=2))
        return 0
    for rule in rules:
        print(
            f"{rule['spec_name']} | {rule['display_name']} | {rule['status']} | {rule['max_score']} 分"
        )
    return 0


def _load_external_facts(path: str | None) -> dict | None:
    if not path:
        return None
    payload = json.loads(Path(path).read_text(encoding="utf-8-sig"))
    if not isinstance(payload, dict):
        raise ValueError("external facts must be a JSON object")
    return payload


def _llm_for(args: argparse.Namespace):
    return (
        MockLLMClient()
        if args.mock_llm
        else OpenAICompatibleLLM(LLMSettings.from_env())
    )


def _cmd_review(args: argparse.Namespace) -> int:
    service = _service(args)
    identity = _identity()
    spec_name = (
        args.spec or os.environ.get("CONTRACT_REVIEW_DEFAULT_SPEC") or DEFAULT_SPEC_NAME
    )
    started = service.start(
        spec_name,
        identity=identity,
        file_paths=args.files,
        external_facts=_load_external_facts(args.external_facts),
        contract_id=args.contract_id,
    )
    if not args.quiet:
        print(
            f"任务 {started['job_id']} 已创建；外部 LLM 只负责抽取，分数由本地规则计算。",
            file=sys.stderr,
        )
    final = LocalWorker(service, _llm_for(args)).run_job(
        started["job_id"],
        identity=identity,
        progress=None if args.quiet else _print_progress,
    )
    result = service.result(started["job_id"], identity=identity, detail="summary")
    if args.json:
        print(json.dumps(result, ensure_ascii=False, indent=2))
        return 0
    _print_summary(result["summary"])
    return 0


def _cmd_worker(args: argparse.Namespace) -> int:
    service = _service(args)
    identity = _identity()
    final = LocalWorker(service, _llm_for(args)).run_job(
        args.job_id,
        identity=identity,
        progress=None if args.quiet else _print_progress,
    )
    result = service.result(args.job_id, identity=identity, detail="summary")
    if args.json:
        print(json.dumps(result, ensure_ascii=False, indent=2))
        return 0
    _print_summary(result["summary"])
    return 0


def _cmd_serve(args: argparse.Namespace) -> int:
    from .web import serve

    serve(
        args.host,
        args.port,
        workspace=_workspace(args.workspace),
        rules_dir=DEFAULT_RULES_DIR,
    )
    return 0


def _cmd_cleanup(args: argparse.Namespace) -> int:
    service = _service(args)
    result = service.cleanup_expired()
    if args.json:
        print(json.dumps(result, ensure_ascii=False, indent=2))
    else:
        print(f"已清理过期任务 {result['removed_count']} 个。")
    return 0


def _cmd_retry(args: argparse.Namespace) -> int:
    service = _service(args)
    result = service.retry_tasks(
        args.job_id, args.task_id, identity=_identity()
    )
    if args.json:
        print(json.dumps(result, ensure_ascii=False, indent=2))
    else:
        print(f"已重置 {result['reset_count']} 个任务；请继续调用 review_next_task。")
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="contract-review",
        description="合同审查：外部 LLM + 本地确定性规则引擎 + 持久化任务服务",
    )
    parser.add_argument("--version", action="version", version=__version__)
    sub = parser.add_subparsers(dest="command", required=True)

    rules_parser = sub.add_parser("rules", help="列出内置规则")
    rules_parser.add_argument("--workspace", help="运行数据目录")
    rules_parser.add_argument("--json", action="store_true")
    rules_parser.set_defaults(func=_cmd_rules)

    review_parser = sub.add_parser("review", help="同步执行一次完整审查")
    review_parser.add_argument("files", nargs="+", help=".docx 或文字层 .pdf")
    review_parser.add_argument("--spec", default=None, help="规则名；必须与合同方向匹配")
    review_parser.add_argument("--contract-id", default=None)
    review_parser.add_argument("--external-facts", default=None, help="外部事实 JSON 文件")
    review_parser.add_argument("--workspace", default=None)
    review_parser.add_argument("--mock-llm", action="store_true", help="仅验证链路")
    review_parser.add_argument("--json", action="store_true")
    review_parser.add_argument("--quiet", action="store_true")
    review_parser.set_defaults(func=_cmd_review)

    worker_parser = sub.add_parser("worker", help="恢复一个已持久化任务并继续跑完")
    worker_parser.add_argument("--job-id", required=True)
    worker_parser.add_argument("--workspace", default=None)
    worker_parser.add_argument("--mock-llm", action="store_true")
    worker_parser.add_argument("--json", action="store_true")
    worker_parser.add_argument("--quiet", action="store_true")
    worker_parser.set_defaults(func=_cmd_worker)

    serve_parser = sub.add_parser("serve", help="启动本地 UI + MCP JSON-RPC 服务")
    serve_parser.add_argument("--host", default="127.0.0.1")
    serve_parser.add_argument("--port", type=int, default=8765)
    serve_parser.add_argument("--workspace", default=None)
    serve_parser.set_defaults(func=_cmd_serve)
    # Keep the old command name as a convenience alias.
    mcp_parser = sub.add_parser("mcp", help="serve 的别名")
    mcp_parser.add_argument("--host", default="127.0.0.1")
    mcp_parser.add_argument("--port", type=int, default=8765)
    mcp_parser.add_argument("--workspace", default=None)
    mcp_parser.set_defaults(func=_cmd_serve)

    cleanup_parser = sub.add_parser("cleanup", help="清理已过期任务和对应工作目录")
    cleanup_parser.add_argument("--workspace", default=None)
    cleanup_parser.add_argument("--json", action="store_true")
    cleanup_parser.set_defaults(func=_cmd_cleanup)

    retry_parser = sub.add_parser("retry", help="重置指定抽取任务，供失败/有误时重跑")
    retry_parser.add_argument("--job-id", required=True)
    retry_parser.add_argument("--task-id", action="append", required=True)
    retry_parser.add_argument("--workspace", default=None)
    retry_parser.add_argument("--json", action="store_true")
    retry_parser.set_defaults(func=_cmd_retry)
    return parser


def main(argv: list[str] | None = None) -> int:
    _ensure_utf8_pipes()
    load_dotenv(PROJECT_ROOT / ".env")
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        return int(args.func(args))
    except ServiceError as exc:
        print(f"错误 [{exc.code}]：{exc.message}", file=sys.stderr)
        return 1
    except Exception as exc:
        print(f"错误：{type(exc).__name__}: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())

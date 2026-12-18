from __future__ import annotations

import argparse
import json
import os
import sys
from pathlib import Path

from contract_review_app.auth import Identity
from contract_review_app.config import (
    DEFAULT_RULES_DIR,
    DEFAULT_SPEC_NAME,
    DEFAULT_WORKSPACE,
    LLMSettings,
    PROJECT_ROOT,
    load_dotenv,
)
from contract_review_app.llm import OpenAICompatibleLLM
from contract_review_app.mock_llm import MockLLMClient
from contract_review_app.review_service import ReviewJobService

from .gateway import LocalReviewGateway
from .graph import ContractReviewAgent
from .model import MockAgentModel, OpenAIAgentModel


def _workspace(value: str | None) -> Path:
    configured = value or os.environ.get("CONTRACT_REVIEW_WORKSPACE") or DEFAULT_WORKSPACE
    result = Path(configured).expanduser().resolve()
    os.environ["CONTRACT_MCP_WORKSPACE"] = str(result)
    return result


def _identity() -> Identity:
    return Identity(
        os.environ.get("CONTRACT_REVIEW_CLI_TENANT", "local"),
        os.environ.get("CONTRACT_REVIEW_CLI_USER", "agent"),
    )


def _build_agent(args: argparse.Namespace) -> ContractReviewAgent:
    service = ReviewJobService(
        workspace=_workspace(args.workspace),
        rules_dir=DEFAULT_RULES_DIR,
        async_prepare=True,
        async_finalize=True,
    )
    llm = MockLLMClient() if args.mock_llm else OpenAICompatibleLLM(
        LLMSettings.from_env()
    )
    model = MockAgentModel() if args.mock_llm else OpenAIAgentModel(llm)
    gateway = LocalReviewGateway(service, llm, identity=_identity())
    return ContractReviewAgent(gateway, model)


def _external_facts(path: str | None) -> dict | None:
    if not path:
        return None
    payload = json.loads(Path(path).read_text(encoding="utf-8-sig"))
    if not isinstance(payload, dict):
        raise ValueError("external facts must be a JSON object")
    return payload


def _cmd_review(args: argparse.Namespace) -> int:
    agent = _build_agent(args)
    spec = args.spec or os.environ.get("CONTRACT_REVIEW_DEFAULT_SPEC") or DEFAULT_SPEC_NAME
    state = agent.review(
        args.files,
        spec,
        question=args.question,
        external_facts=_external_facts(args.external_facts),
        contract_id=args.contract_id,
        thread_id=args.thread_id,
    )
    if args.json:
        print(json.dumps(state, ensure_ascii=False, indent=2))
    else:
        print(state.get("answer", ""))
        if state.get("job_id"):
            print(f"任务：{state['job_id']}")
    return 0


def _cmd_chat(args: argparse.Namespace) -> int:
    agent = _build_agent(args)
    print("合同审查 Agent（输入 exit 退出）。先填写合同后开始第一轮。")
    first = True
    while True:
        try:
            question = input("你> ").strip()
        except EOFError:
            break
        if not question:
            continue
        if question.lower() in {"exit", "quit"}:
            break
        if first and args.files:
            state = agent.review(
                args.files,
                args.spec or DEFAULT_SPEC_NAME,
                question=question,
                external_facts=_external_facts(args.external_facts),
                thread_id=args.thread_id,
            )
        else:
            state = agent.ask(question, thread_id=args.thread_id)
        first = False
        print("Agent> " + state.get("answer", ""))
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="contract-review-agent")
    parser.add_argument("--version", action="version", version="0.5.1")
    sub = parser.add_subparsers(dest="command", required=True)

    for name in ("review", "chat"):
        p = sub.add_parser(name)
        p.add_argument("--files", nargs="+", required=(name == "review"))
        p.add_argument("--spec", default=None)
        p.add_argument("--question", default=None) if name == "review" else None
        p.add_argument("--external-facts", default=None)
        p.add_argument("--contract-id", default=None) if name == "review" else None
        p.add_argument("--thread-id", default="default")
        p.add_argument("--workspace", default=None)
        p.add_argument("--mock-llm", action="store_true")
        p.add_argument("--json", action="store_true") if name == "review" else None
        p.set_defaults(func=_cmd_review if name == "review" else _cmd_chat)
    return parser


def main(argv: list[str] | None = None) -> int:
    sys.stdout.reconfigure(encoding="utf-8", errors="replace") if hasattr(sys.stdout, "reconfigure") else None
    load_dotenv(PROJECT_ROOT / ".env")
    args = build_parser().parse_args(argv)
    try:
        return int(args.func(args))
    except Exception as exc:
        print(f"错误：{type(exc).__name__}: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())

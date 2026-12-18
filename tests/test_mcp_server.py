from __future__ import annotations

import json
from pathlib import Path

from docx import Document

from contract_review_app.auth import Identity
from contract_review_app.config import DEFAULT_RULES_DIR, DEFAULT_SPEC_NAME
from contract_review_app.mcp_server import build_server
from contract_review_app.mock_llm import MockLLMClient
from contract_review_app.review_service import ReviewJobService


def _request(server, method: str, request_id: int, params=None) -> dict:
    message = {"jsonrpc": "2.0", "id": request_id, "method": method}
    if params is not None:
        message["params"] = params
    return server.handle_message(message)


def _make_docx(path: Path) -> None:
    d = Document()
    d.add_paragraph("销售合同")
    d.add_paragraph("第一条 合同标的：设备。")
    d.save(path)


def test_server_exposes_original_seven_tools(tmp_path: Path) -> None:
    service = ReviewJobService(
        workspace=tmp_path / "ws", rules_dir=DEFAULT_RULES_DIR
    )
    server = build_server(service=service, llm_factory=MockLLMClient)
    response = _request(server, "tools/list", 1, {})
    names = [tool["name"] for tool in response["result"]["tools"]]
    assert names == [
        "review_capabilities",
        "review_start",
        "review_next_task",
        "review_submit",
        "review_finalize",
        "review_result",
        "review_contract",
    ]

    caps = _request(
        server,
        "tools/call",
        2,
        {"name": "review_capabilities", "arguments": {}},
    )
    assert caps["result"]["isError"] is False
    content = caps["result"]["structuredContent"]
    assert {rule["spec_name"] for rule in content["rules"]} == {
        "sales_v6_28_1020",
        "purchase_v6_26",
    }


def test_mcp_start_next_and_deprecated_sync_tool(tmp_path: Path) -> None:
    contract = tmp_path / "sample.docx"
    _make_docx(contract)
    service = ReviewJobService(
        workspace=tmp_path / "ws", rules_dir=DEFAULT_RULES_DIR
    )
    server = build_server(service=service, llm_factory=MockLLMClient)
    started = _request(
        server,
        "tools/call",
        1,
        {
            "name": "review_start",
            "arguments": {
                "spec_name": DEFAULT_SPEC_NAME,
                "file_paths": [str(contract)],
            },
        },
    )
    content = started["result"]["structuredContent"]
    assert content["ok"] is True
    next_task = _request(
        server,
        "tools/call",
        2,
        {"name": "review_next_task", "arguments": {"job_id": content["job_id"]}},
    )
    task = next_task["result"]["structuredContent"]
    assert task["type"] == "manifest"

    sync = _request(
        server,
        "tools/call",
        3,
        {
            "name": "review_contract",
            "arguments": {
                "spec_name": DEFAULT_SPEC_NAME,
                "file_path": str(contract),
                "wait_seconds": 30,
            },
        },
    )
    sync_content = sync["result"]["structuredContent"]
    assert sync_content["ok"] is True
    assert sync_content["summary"]["decision"] == "needs_review"

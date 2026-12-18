from __future__ import annotations

import base64
import threading
from http.server import ThreadingHTTPServer
from pathlib import Path

import pytest
import requests
from docx import Document

pytest.importorskip("langgraph")

from contract_review_app.auth import TokenAuthenticator
from contract_review_app.config import DEFAULT_RULES_DIR
from contract_review_app.mcp_server import build_server
from contract_review_app.mock_llm import MockLLMClient
from contract_review_app.review_service import ReviewJobService
from contract_review_app.web import WebApp, build_handler
from contract_review_agent.runtime import AgentChatService


class _TextMockLLM(MockLLMClient):
    """Scripted tool-calling model for the web agent test."""

    def __init__(self) -> None:
        self.chat_calls = []

    def complete_chat(self, messages, *, tools=None, tool_choice=None, model=None, max_tokens=None):
        self.chat_calls.append(messages)
        has_tool_result = any(m.get("role") == "tool" for m in messages)
        if has_tool_result:
            return {"role": "assistant", "content": "这是基于审查结果的回答。", "tool_calls": []}
        last_user = next(
            (str(m.get("content") or "") for m in reversed(messages) if m.get("role") == "user"),
            "",
        )
        if not any(marker in last_user for marker in ("审查", "合同", "上传")):
            return {"role": "assistant", "content": "你好，我是契察智能体。", "tool_calls": []}
        return {
            "role": "assistant",
            "content": "",
            "tool_calls": [
                {
                    "id": "call_1",
                    "type": "function",
                    "function": {
                        "name": "review_contract",
                        "arguments": '{"spec_name": "sales_v6_28_1020"}',
                    },
                }
            ],
        }

    def complete_messages(self, messages, *, model=None):
        return self.complete_chat(messages).get("content", "")

    def complete_text(self, prompt: str, *, system: str | None = None) -> str:
        return self.complete_messages(prompt)


def _make_docx(path: Path) -> None:
    document = Document()
    document.add_paragraph("销售合同")
    document.add_paragraph("第一条 合同标的：设备。")
    document.save(path)


def test_agent_chat_endpoint_upload_followup_and_reports(tmp_path: Path) -> None:
    contract = tmp_path / "agent-upload.docx"
    _make_docx(contract)
    service = ReviewJobService(
        workspace=tmp_path / "ws",
        rules_dir=DEFAULT_RULES_DIR,
        async_prepare=True,
        async_finalize=True,
    )
    app = WebApp(
        service=service,
        mcp_server=build_server(service=service, llm_factory=_TextMockLLM),
        auth=TokenAuthenticator({}, allow_anonymous=True),
        static_dir=Path(__file__).resolve().parents[1] / "src" / "contract_review_app" / "static",
        llm_factory=_TextMockLLM,
        agent_service=AgentChatService(service, llm_factory=_TextMockLLM),
    )
    httpd = ThreadingHTTPServer(("127.0.0.1", 0), build_handler(app))
    thread = threading.Thread(target=httpd.serve_forever, daemon=True)
    thread.start()
    base = f"http://127.0.0.1:{httpd.server_address[1]}"
    try:
        # The model decides to call review_contract even for a general greeting;
        # this proves the agent follows LLM tool calls rather than keyword rules.
        general = requests.post(
            base + "/api/agent/chat",
            json={"message": "你好", "thread_id": "thread-1"},
            timeout=30,
        )
        assert general.status_code == 200, general.text
        assert general.json()["ok"] is True

        first = requests.post(
            base + "/api/agent/chat",
            json={
                "message": "请审查这份合同",
                "spec_name": "sales_v6_28_1020",
                "thread_id": "thread-1",
                "files": [
                    {
                        "file_name": contract.name,
                        "content_base64": base64.b64encode(contract.read_bytes()).decode("ascii"),
                    }
                ],
            },
            timeout=60,
        )
        assert first.status_code == 200, first.text
        first_data = first.json()
        assert first_data["ok"] is True, first_data
        assert first_data["summary"]["decision"] == "needs_review"
        job_id = first_data["job_id"]
        assert job_id
        import time
        for _ in range(20):
            if list((tmp_path / "ws" / "uploads").glob("*")) == []:
                break
            time.sleep(0.05)
        assert list((tmp_path / "ws" / "uploads").glob("*")) == []
        assert list((tmp_path / "ws" / "agent_sessions").rglob("*")) != []

        pdf = requests.get(base + f"/api/jobs/{job_id}/report.pdf", timeout=10)
        docx = requests.get(base + f"/api/jobs/{job_id}/report.docx", timeout=10)
        assert pdf.status_code == 200 and pdf.content.startswith(b"%PDF")
        assert docx.status_code == 200 and docx.content.startswith(b"PK")
    finally:
        httpd.shutdown()
        httpd.server_close()
        thread.join(timeout=5)

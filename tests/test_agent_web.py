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
    def __init__(self) -> None:
        self.text_calls = []

    def complete_text(self, prompt: str, *, system: str | None = None) -> str:
        return self.complete_messages(
            [*([{"role": "system", "content": system}] if system else []), {"role": "user", "content": prompt}]
        )

    def complete_messages(self, messages: list[dict[str, str]], *, model: str | None = None) -> str:
        self.text_calls.append(messages)
        return "这是基于审查结果的回答。"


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
        general = requests.post(
            base + "/api/agent/chat",
            json={"message": "你好", "thread_id": "thread-1"},
            timeout=30,
        )
        assert general.status_code == 200, general.text
        assert general.json()["ok"] is True
        assert general.json()["answer"] == "这是基于审查结果的回答。"
        assert general.json().get("summary") is None
        assert general.json().get("job_id") is None
        general_followup = requests.post(
            base + "/api/agent/chat",
            json={"message": "介绍一下你能做什么", "thread_id": "thread-1"},
            timeout=30,
        )
        assert general_followup.status_code == 200
        assert len(general_followup.json()["answer"]) > 0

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
            timeout=30,
        )
        assert first.status_code == 200, first.text
        first_data = first.json()
        assert first_data["ok"] is True
        assert first_data["answer"].startswith("这是基于")
        assert first_data["summary"]["decision"] == "needs_review"
        job_id = first_data["job_id"]
        assert job_id
        assert list((tmp_path / "ws" / "uploads").glob("*")) == []

        followup = requests.post(
            base + "/api/agent/chat",
            json={"message": "为什么不能通过？", "thread_id": "thread-1"},
            timeout=30,
        )
        assert followup.status_code == 200, followup.text
        assert followup.json()["ok"] is True
        assert followup.json()["job_id"] == job_id

        pdf = requests.get(base + f"/api/jobs/{job_id}/report.pdf", timeout=10)
        docx = requests.get(base + f"/api/jobs/{job_id}/report.docx", timeout=10)
        assert pdf.status_code == 200 and pdf.content.startswith(b"%PDF")
        assert docx.status_code == 200 and docx.content.startswith(b"PK")
    finally:
        httpd.shutdown()
        httpd.server_close()
        thread.join(timeout=5)

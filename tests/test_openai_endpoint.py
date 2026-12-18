from __future__ import annotations

import json
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

from docx import Document

from contract_review_app.auth import Identity
from contract_review_app.config import DEFAULT_RULES_DIR, DEFAULT_SPEC_NAME, LLMSettings
from contract_review_app.llm import OpenAICompatibleLLM
from contract_review_app.review_service import ReviewJobService
from contract_review_app.worker import LocalWorker


class _FakeOpenAIHandler(BaseHTTPRequestHandler):
    def log_message(self, format, *args):
        return

    def do_POST(self):
        length = int(self.headers.get("Content-Length", "0"))
        request = json.loads(self.rfile.read(length).decode("utf-8"))
        prompt = json.loads(request["messages"][-1]["content"])
        if prompt["job"] == "extract_contract_metadata":
            answer = {
                "document_id": prompt["document_id"],
                "document_type": "销售合同",
                "title": "HTTP 端到端测试合同",
                "summary": "测试",
                "topics": [],
                "parties": [],
            }
        elif prompt["job"] == "extract_review_facts":
            answer = {
                "task_id": prompt["task_id"],
                "domain": prompt["domain"],
                "facts": {},
                "signals": {},
                "extracted_fields": {},
                "evidence": [],
            }
        else:
            self.send_response(400)
            self.end_headers()
            return
        content = json.dumps(answer, ensure_ascii=False)
        body = json.dumps(
            {"choices": [{"message": {"content": content}}]}, ensure_ascii=False
        ).encode("utf-8")
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)


def test_real_loopback_openai_http_path(tmp_path: Path) -> None:
    docx_path = tmp_path / "small.docx"
    document = Document()
    document.add_paragraph("销售合同")
    document.add_paragraph("第一条 合同标的：设备。")
    document.save(docx_path)

    httpd = ThreadingHTTPServer(("127.0.0.1", 0), _FakeOpenAIHandler)
    thread = threading.Thread(target=httpd.serve_forever, daemon=True)
    thread.start()
    try:
        settings = LLMSettings(
            base_url=f"http://127.0.0.1:{httpd.server_address[1]}/v1",
            api_key="local-test-key",
            model="fake-model",
            max_retries=0,
        )
        service = ReviewJobService(
            workspace=tmp_path / "workspace", rules_dir=DEFAULT_RULES_DIR
        )
        identity = Identity("tenant-a", "alice")
        started = service.start(
            DEFAULT_SPEC_NAME, identity=identity, file_paths=[docx_path]
        )
        final = LocalWorker(service, OpenAICompatibleLLM(settings)).run_job(
            started["job_id"], identity=identity
        )
        assert final["decision"] == "needs_review"
        assert final["status"] == "PARTIAL_SUCCESS"
    finally:
        httpd.shutdown()
        httpd.server_close()
        thread.join(timeout=5)

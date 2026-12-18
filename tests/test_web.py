from __future__ import annotations

import base64
import json
import threading
import time
from pathlib import Path

import requests
from docx import Document
from http.server import ThreadingHTTPServer

from contract_review_app.auth import TokenAuthenticator
from contract_review_app.config import DEFAULT_RULES_DIR
from contract_review_app.mcp_server import build_server
from contract_review_app.mock_llm import MockLLMClient
from contract_review_app.review_service import ReviewJobService
from contract_review_app.web import WebApp, build_handler


def _make_docx(path: Path) -> None:
    d = Document()
    d.add_paragraph("销售合同")
    d.add_paragraph("第一条 合同标的：设备。")
    d.save(path)


def test_ui_and_api_auth(tmp_path: Path) -> None:
    service = ReviewJobService(workspace=tmp_path / "ws", rules_dir=DEFAULT_RULES_DIR)
    mcp_server = build_server(service=service, llm_factory=MockLLMClient)
    auth = TokenAuthenticator.from_env(
        {
            "CONTRACT_REVIEW_API_TOKENS": json.dumps(
                {"test-token": {"tenant": "t1", "user": "u1"}}
            )
        }
    )
    app = WebApp(
        service=service,
        mcp_server=mcp_server,
        auth=auth,
        static_dir=Path(__file__).resolve().parents[1] / "src" / "contract_review_app" / "static",
    )
    httpd = ThreadingHTTPServer(("127.0.0.1", 0), build_handler(app))
    thread = threading.Thread(target=httpd.serve_forever, daemon=True)
    thread.start()
    base = f"http://127.0.0.1:{httpd.server_address[1]}"
    try:
        health = requests.get(base + "/health", timeout=5)
        assert health.status_code == 200
        page = requests.get(base + "/", timeout=5)
        assert page.status_code == 200 and "契察智能体" in page.text
        avatar = requests.get(base + "/imgs/advisor-avatar.jpg", timeout=5)
        assert avatar.status_code == 200 and avatar.content.startswith(b"\xff\xd8")
        assert requests.get(base + "/api/capabilities", timeout=5).status_code == 401
        caps = requests.get(
            base + "/api/capabilities",
            headers={"Authorization": "Bearer test-token"},
            timeout=5,
        )
        assert caps.status_code == 200
        assert {r["spec_name"] for r in caps.json()["rules"]} == {
            "sales_v6_28_1020",
            "purchase_v6_26",
        }
        init = requests.post(
            base + "/mcp",
            headers={"Authorization": "Bearer test-token"},
            json={"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"protocolVersion": "2024-11-05", "capabilities": {}, "clientInfo": {"name": "test", "version": "1"}}},
            timeout=5,
        )
        assert init.status_code == 200
        assert init.json()["result"]["serverInfo"]["name"] == "contract-review-service"
    finally:
        httpd.shutdown()
        httpd.server_close()
        thread.join(timeout=5)


def test_ui_review_endpoint_with_async_service_and_mock_llm(tmp_path: Path) -> None:
    contract = tmp_path / "sample.docx"
    _make_docx(contract)
    service = ReviewJobService(
        workspace=tmp_path / "ws",
        rules_dir=DEFAULT_RULES_DIR,
        async_prepare=True,
        async_finalize=True,
    )
    mcp_server = build_server(service=service, llm_factory=MockLLMClient)
    auth = TokenAuthenticator({}, allow_anonymous=True)
    app = WebApp(
        service=service,
        mcp_server=mcp_server,
        auth=auth,
        static_dir=Path(__file__).resolve().parents[1] / "src" / "contract_review_app" / "static",
        llm_factory=MockLLMClient,
    )
    httpd = ThreadingHTTPServer(("127.0.0.1", 0), build_handler(app))
    thread = threading.Thread(target=httpd.serve_forever, daemon=True)
    thread.start()
    base = f"http://127.0.0.1:{httpd.server_address[1]}"
    try:
        response = requests.post(
            base + "/api/review",
            json={"spec_name": "sales_v6_28_1020", "file_paths": [str(contract)]},
            timeout=60,
        )
        assert response.status_code == 200, response.text
        payload = response.json()
        assert payload["ok"] is True
        assert payload["summary"]["decision"] == "needs_review"
    finally:
        httpd.shutdown()
        httpd.server_close()
        thread.join(timeout=5)


def test_browser_upload_async_review_and_poll(tmp_path: Path) -> None:
    contract = tmp_path / "upload.docx"
    _make_docx(contract)
    service = ReviewJobService(
        workspace=tmp_path / "ws",
        rules_dir=DEFAULT_RULES_DIR,
        async_prepare=True,
        async_finalize=True,
    )
    mcp_server = build_server(service=service, llm_factory=MockLLMClient)
    app = WebApp(
        service=service,
        mcp_server=mcp_server,
        auth=TokenAuthenticator({}, allow_anonymous=True),
        static_dir=Path(__file__).resolve().parents[1] / "src" / "contract_review_app" / "static",
        llm_factory=MockLLMClient,
    )
    httpd = ThreadingHTTPServer(("127.0.0.1", 0), build_handler(app))
    thread = threading.Thread(target=httpd.serve_forever, daemon=True)
    thread.start()
    base = f"http://127.0.0.1:{httpd.server_address[1]}"
    try:
        started = requests.post(
            base + "/api/review/start",
            json={
                "spec_name": "sales_v6_28_1020",
                "files": [
                    {
                        "file_name": "upload.docx",
                        "content_base64": base64.b64encode(contract.read_bytes()).decode("ascii"),
                    }
                ],
            },
            timeout=30,
        )
        assert started.status_code == 200, started.text
        job_id = started.json()["job_id"]
        final = None
        for _ in range(100):
            polled = requests.get(base + "/api/jobs/" + job_id, timeout=10)
            assert polled.status_code == 200
            final = polled.json()
            if final.get("ready", True) is not False:
                break
            time.sleep(0.05)
        assert final is not None
        assert final["summary"]["decision"] == "needs_review"
    finally:
        httpd.shutdown()
        httpd.server_close()
        thread.join(timeout=5)

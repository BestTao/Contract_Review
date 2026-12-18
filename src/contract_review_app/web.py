from __future__ import annotations

import base64
import json
import os
import ssl
import threading
import time
import uuid
from collections import deque
from dataclasses import dataclass
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Callable
from urllib.parse import parse_qs, urlparse

from .auth import (
    AuthError,
    Identity,
    TokenAuthenticator,
    current_identity,
    reset_current_identity,
    set_current_identity,
)
from .config import DEFAULT_RULES_DIR, DEFAULT_WORKSPACE, LLMSettings
from .llm import LLMClient, OpenAICompatibleLLM
from .mcp_server import build_server
from .review_service import ReviewJobService, ServiceError
from .worker import LocalWorker


MAX_BODY_BYTES = 20 * 1024 * 1024


@dataclass
class WebApp:
    service: ReviewJobService
    mcp_server: Any
    auth: TokenAuthenticator
    static_dir: Path
    llm_factory: Callable[[], LLMClient] | None = None


def _parse_json_body(handler: BaseHTTPRequestHandler) -> dict[str, Any]:
    raw_length = handler.headers.get("Content-Length")
    if raw_length is None:
        raise ValueError("Content-Length is required")
    try:
        length = int(raw_length)
    except ValueError as exc:
        raise ValueError("invalid Content-Length") from exc
    if length < 0 or length > MAX_BODY_BYTES:
        raise ValueError("request body is too large")
    body = handler.rfile.read(length)
    try:
        payload = json.loads(body.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise ValueError("request body must be valid JSON") from exc
    if not isinstance(payload, dict):
        raise ValueError("request body must be a JSON object")
    return payload


def build_handler(app: WebApp) -> type[BaseHTTPRequestHandler]:
    try:
        rate_limit = int(os.getenv("CONTRACT_REVIEW_RATE_LIMIT_PER_MINUTE", "0") or "0")
    except ValueError:
        rate_limit = 0
    rate_buckets: dict[str, deque[float]] = {}
    rate_lock = threading.Lock()

    def allow_request(identity: Identity) -> bool:
        if rate_limit <= 0:
            return True
        now = time.time()
        with rate_lock:
            bucket = rate_buckets.setdefault(identity.tenant_id, deque())
            while bucket and now - bucket[0] >= 60:
                bucket.popleft()
            if len(bucket) >= rate_limit:
                return False
            bucket.append(now)
            return True

    class Handler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, format: str, *args: Any) -> None:  # noqa: A003
            return

        def _send(self, status: int, content_type: str, body: bytes) -> None:
            self.send_response(status)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(body)

        def _json(self, status: int, payload: dict[str, Any]) -> None:
            self._send(
                status,
                "application/json; charset=utf-8",
                json.dumps(payload, ensure_ascii=False).encode("utf-8"),
            )

        def _authenticate(self) -> Identity | None:
            try:
                identity = app.auth.authenticate(self.headers.get("Authorization"))
            except AuthError as exc:
                self._json(HTTPStatus.UNAUTHORIZED, {"ok": False, "message": str(exc)})
                return None
            if not allow_request(identity):
                self._json(
                    HTTPStatus.TOO_MANY_REQUESTS,
                    {"ok": False, "code": 42900, "message": "rate limit exceeded"},
                )
                return None
            return identity

        def _identity_call(self, fn: Callable[[Identity], dict[str, Any]]) -> None:
            identity = self._authenticate()
            if identity is None:
                return
            token = set_current_identity(identity)
            try:
                self._json(HTTPStatus.OK, fn(identity))
            except ServiceError as exc:
                self._json(
                    HTTPStatus.BAD_REQUEST,
                    {
                        "ok": False,
                        "code": exc.code,
                        "message": exc.message,
                        "details": exc.details,
                    },
                )
            except Exception as exc:
                self._json(
                    HTTPStatus.INTERNAL_SERVER_ERROR,
                    {"ok": False, "code": 50000, "message": str(exc)},
                )
            finally:
                reset_current_identity(token)

        def do_GET(self) -> None:  # noqa: N802
            parsed = urlparse(self.path)
            path = parsed.path
            if path in {"/", "/index.html"}:
                index = app.static_dir / "index.html"
                if not index.is_file():
                    self._json(HTTPStatus.NOT_FOUND, {"ok": False, "message": "UI not installed"})
                    return
                self._send(HTTPStatus.OK, "text/html; charset=utf-8", index.read_bytes())
                return
            if path == "/health":
                self._json(
                    HTTPStatus.OK,
                    {"ok": True, "service": "contract-review-service", "version": "0.4.0"},
                )
                return
            if path == "/api/capabilities":
                self._identity_call(lambda _: app.service.capabilities())
                return
            if path == "/api/jobs":
                self._identity_call(lambda identity: app.service.list_jobs(identity=identity))
                return
            if path.startswith("/api/jobs/"):
                rest = path[len("/api/jobs/") :]
                if rest.endswith("/report") or rest.endswith("/report.md"):
                    job_id = rest.rsplit("/", 1)[0]
                    self._serve_report(job_id, html=rest.endswith("/report"))
                    return
                if "/" not in rest:
                    self._identity_call(
                        lambda identity: app.service.result(
                            rest, identity=identity, detail="summary"
                        )
                    )
                    return
            self._json(HTTPStatus.NOT_FOUND, {"ok": False, "message": "not found"})

        def _serve_report(self, job_id: str, *, html: bool) -> None:
            identity = self._authenticate()
            if identity is None:
                return
            token = set_current_identity(identity)
            try:
                job = app.service._require_job(job_id, identity)  # noqa: SLF001
                state = job["state"]
                path = Path(
                    state.get("html_report_path" if html else "report_path") or ""
                )
                if job["status"] != "DONE" or not path.is_file():
                    self._json(
                        HTTPStatus.NOT_FOUND,
                        {"ok": False, "message": "report not available yet"},
                    )
                    return
                content_type = (
                    "text/html; charset=utf-8" if html else "text/markdown; charset=utf-8"
                )
                self._send(HTTPStatus.OK, content_type, path.read_bytes())
            except ServiceError as exc:
                self._json(
                    HTTPStatus.BAD_REQUEST,
                    {"ok": False, "code": exc.code, "message": exc.message},
                )
            finally:
                reset_current_identity(token)

        def do_POST(self) -> None:  # noqa: N802
            parsed = urlparse(self.path)
            if parsed.path == "/mcp":
                self._handle_mcp()
                return
            if parsed.path == "/api/review":
                self._handle_sync_review()
                return
            if parsed.path == "/api/review/start":
                self._handle_async_review()
                return
            self._json(HTTPStatus.NOT_FOUND, {"ok": False, "message": "not found"})

        def _handle_mcp(self) -> None:
            identity = self._authenticate()
            if identity is None:
                return
            try:
                message = _parse_json_body(self)
            except ValueError as exc:
                self._json(HTTPStatus.BAD_REQUEST, {"ok": False, "message": str(exc)})
                return
            token = set_current_identity(identity)
            try:
                response = app.mcp_server.handle_message(message)
                if response is None:
                    self._send(HTTPStatus.ACCEPTED, "application/json", b"")
                else:
                    self._json(HTTPStatus.OK, response)
            except Exception as exc:
                self._json(
                    HTTPStatus.INTERNAL_SERVER_ERROR,
                    {"jsonrpc": "2.0", "id": message.get("id"), "error": {"code": -32603, "message": str(exc)}},
                )
            finally:
                reset_current_identity(token)

        def _handle_sync_review(self) -> None:
            identity = self._authenticate()
            if identity is None:
                return
            try:
                payload = _parse_json_body(self)
            except ValueError as exc:
                self._json(HTTPStatus.BAD_REQUEST, {"ok": False, "message": str(exc)})
                return
            token = set_current_identity(identity)
            try:
                llm = app.llm_factory() if app.llm_factory else OpenAICompatibleLLM(
                    LLMSettings.from_env()
                )
                started = app.service.start(
                    payload.get("spec_name"),
                    identity=identity,
                    file_paths=payload.get("file_paths"),
                    documents=payload.get("documents"),
                    file_url=payload.get("file_url"),
                    file_urls=payload.get("file_urls"),
                    file_names=payload.get("file_names"),
                    review_id=payload.get("review_id"),
                    customer_type=payload.get("customer_type") or "未知",
                    external_facts=payload.get("external_facts"),
                    contract_id=payload.get("contract_id"),
                )
                LocalWorker(app.service, llm).run_job(
                    started["job_id"], identity=identity
                )
                deadline = time.time() + 600
                while True:
                    result = app.service.result(
                        started["job_id"], identity=identity, detail="summary"
                    )
                    if result.get("ready", True) is not False:
                        break
                    if result.get("status") == "FAILED":
                        break
                    if time.time() >= deadline:
                        self._json(HTTPStatus.OK, result)
                        return
                    time.sleep(0.2)
                self._json(HTTPStatus.OK, result)
            except ServiceError as exc:
                self._json(
                    HTTPStatus.BAD_REQUEST,
                    {"ok": False, "code": exc.code, "message": exc.message},
                )
            except Exception as exc:
                self._json(
                    HTTPStatus.INTERNAL_SERVER_ERROR,
                    {"ok": False, "code": 50000, "message": str(exc)},
                )
            finally:
                reset_current_identity(token)

        def _handle_async_review(self) -> None:
            identity = self._authenticate()
            if identity is None:
                return
            try:
                payload = _parse_json_body(self)
            except ValueError as exc:
                self._json(HTTPStatus.BAD_REQUEST, {"ok": False, "message": str(exc)})
                return
            token = set_current_identity(identity)
            temp_paths: list[Path] = []
            try:
                file_paths = list(payload.get("file_paths") or [])
                uploads = payload.get("files") or []
                if not isinstance(uploads, list):
                    raise ServiceError(40000, "files must be an array")
                upload_dir = app.service.workspace / "uploads"
                upload_dir.mkdir(parents=True, exist_ok=True)
                for index, item in enumerate(uploads):
                    if not isinstance(item, dict):
                        raise ServiceError(40000, f"files[{index}] must be an object")
                    name = item.get("file_name")
                    encoded = item.get("content_base64")
                    if not isinstance(name, str) or not name.strip():
                        raise ServiceError(40000, f"files[{index}].file_name is required")
                    if not isinstance(encoded, str) or not encoded.strip():
                        raise ServiceError(40000, f"files[{index}].content_base64 is required")
                    if Path(name).suffix.lower() not in {".docx", ".pdf"}:
                        raise ServiceError(
                            40000,
                            "browser upload currently accepts .docx and text-layer .pdf only",
                        )
                    try:
                        raw = base64.b64decode(encoded, validate=True)
                    except Exception as exc:
                        raise ServiceError(40000, f"files[{index}] is not valid Base64") from exc
                    if len(raw) > app.service.max_input_mb * 1024 * 1024:
                        raise ServiceError(
                            40000, f"files[{index}] exceeds the input size limit"
                        )
                    path = upload_dir / f"{uuid.uuid4().hex}_{Path(name).name}"
                    path.write_bytes(raw)
                    temp_paths.append(path)
                    file_paths.append(str(path))
                if (
                    not file_paths
                    and not payload.get("documents")
                    and not payload.get("file_url")
                    and not payload.get("file_urls")
                ):
                    raise ServiceError(40000, "no files or file_paths were provided")
                llm = app.llm_factory() if app.llm_factory else OpenAICompatibleLLM(
                    LLMSettings.from_env()
                )
                started = app.service.start(
                    payload.get("spec_name"),
                    identity=identity,
                    file_paths=file_paths or None,
                    documents=payload.get("documents"),
                    file_url=payload.get("file_url"),
                    file_urls=payload.get("file_urls"),
                    file_names=payload.get("file_names"),
                    review_id=payload.get("review_id"),
                    customer_type=payload.get("customer_type") or "未知",
                    external_facts=payload.get("external_facts"),
                    contract_id=payload.get("contract_id"),
                )
                job_id = started["job_id"]

                def background() -> None:
                    try:
                        LocalWorker(app.service, llm).run_job(job_id, identity=identity)
                    except Exception as exc:
                        app.service._fail(job_id, exc)  # noqa: SLF001

                threading.Thread(target=background, daemon=True).start()
                self._json(
                    HTTPStatus.OK,
                    {
                        "ok": True,
                        "job_id": job_id,
                        "status": "PREPARING",
                        "stage": "PREPARE",
                        "next": f"GET /api/jobs/{job_id}",
                    },
                )
            except ServiceError as exc:
                self._json(
                    HTTPStatus.BAD_REQUEST,
                    {"ok": False, "code": exc.code, "message": exc.message},
                )
            except Exception as exc:
                self._json(
                    HTTPStatus.INTERNAL_SERVER_ERROR,
                    {"ok": False, "code": 50000, "message": str(exc)},
                )
            finally:
                for path in temp_paths:
                    try:
                        path.unlink(missing_ok=True)
                    except OSError:
                        pass
                reset_current_identity(token)

    return Handler


def serve(
    host: str,
    port: int,
    *,
    workspace: Path | None = None,
    rules_dir: Path | None = None,
    allow_anonymous: bool | None = None,
) -> None:
    workspace = (workspace or DEFAULT_WORKSPACE).resolve()
    rules_dir = (rules_dir or DEFAULT_RULES_DIR).resolve()
    os.environ.setdefault("CONTRACT_MCP_WORKSPACE", str(workspace))
    auth = TokenAuthenticator.from_env()
    loopback = host in {"127.0.0.1", "localhost", "::1"}
    if allow_anonymous is None:
        explicit = os.getenv("CONTRACT_REVIEW_ALLOW_ANONYMOUS")
        if explicit is not None and explicit.strip():
            allow_anonymous = auth.allow_anonymous
        else:
            allow_anonymous = loopback and not auth.has_tokens
    if allow_anonymous:
        auth = auth.with_anonymous()
    elif not auth.has_tokens:
        raise SystemExit(
            "No API tokens configured. Set CONTRACT_REVIEW_API_TOKENS or bind loopback for local use."
        )
    service = ReviewJobService(
        workspace=workspace,
        rules_dir=rules_dir,
        async_prepare=True,
        async_finalize=True,
    )
    mcp_server = build_server(service=service)
    def cleanup_loop() -> None:
        while True:
            time.sleep(600)
            try:
                service.cleanup_expired()
            except Exception:
                pass

    threading.Thread(target=cleanup_loop, daemon=True).start()
    app = WebApp(
        service=service,
        mcp_server=mcp_server,
        auth=auth,
        static_dir=Path(__file__).resolve().parent / "static",
    )
    httpd = ThreadingHTTPServer((host, port), build_handler(app))
    cert = (os.getenv("CONTRACT_REVIEW_TLS_CERT") or "").strip()
    key = (os.getenv("CONTRACT_REVIEW_TLS_KEY") or "").strip()
    scheme = "http"
    if cert or key:
        if not (cert and key):
            raise SystemExit("both CONTRACT_REVIEW_TLS_CERT and CONTRACT_REVIEW_TLS_KEY are required")
        context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        context.load_cert_chain(certfile=cert, keyfile=key)
        httpd.socket = context.wrap_socket(httpd.socket, server_side=True)
        scheme = "https"
    print(f"Contract review UI/API: {scheme}://{host}:{port}/")
    print(f"MCP JSON-RPC endpoint: POST {scheme}://{host}:{port}/mcp")
    httpd.serve_forever()

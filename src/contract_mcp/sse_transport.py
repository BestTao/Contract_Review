import json
import os
from dataclasses import dataclass, field
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from queue import Empty, Full, Queue
from threading import Lock
from typing import Callable
from urllib.parse import parse_qs, urlparse
from uuid import uuid4

from contract_mcp.server_core import JsonRpcMcpServer


KEEPALIVE_INTERVAL_SECONDS = 15
DEFAULT_MAX_REQUEST_BYTES = 5 * 1024 * 1024
DEFAULT_MAX_SESSIONS = 100
DEFAULT_MAX_QUEUE_MESSAGES = 100
SSE_LINE_BREAK = "\r\n"
SSE_HEADERS = {
    "Cache-Control": "no-cache",
    "Connection": "keep-alive",
    "Content-Type": "text/event-stream",
    "X-Accel-Buffering": "no",
}


@dataclass
class SseSession:
    session_id: str
    queue: Queue[str] = field(default_factory=Queue)


class SseSessionStore:
    def __init__(self, max_sessions: int, max_queue_messages: int) -> None:
        self._lock = Lock()
        self._sessions: dict[str, SseSession] = {}
        self._max_sessions = max_sessions
        self._max_queue_messages = max_queue_messages

    def create(self) -> SseSession:
        with self._lock:
            if len(self._sessions) >= self._max_sessions:
                raise RuntimeError("SSE session limit reached")
            session = SseSession(
                session_id=uuid4().hex,
                queue=Queue(maxsize=self._max_queue_messages),
            )
            self._sessions[session.session_id] = session
        return session

    def get(self, session_id: str) -> SseSession | None:
        with self._lock:
            return self._sessions.get(session_id)

    def delete(self, session_id: str) -> None:
        with self._lock:
            self._sessions.pop(session_id, None)


class SseApp:
    def __init__(
        self,
        server: JsonRpcMcpServer,
        max_request_bytes: int | None = None,
        max_sessions: int | None = None,
        max_queue_messages: int | None = None,
    ) -> None:
        self._server = server
        self.max_request_bytes = max_request_bytes or _positive_env(
            "CONTRACT_MCP_SSE_MAX_REQUEST_BYTES", DEFAULT_MAX_REQUEST_BYTES
        )
        self._sessions = SseSessionStore(
            max_sessions or _positive_env("CONTRACT_MCP_SSE_MAX_SESSIONS", DEFAULT_MAX_SESSIONS),
            max_queue_messages
            or _positive_env("CONTRACT_MCP_SSE_MAX_QUEUE_MESSAGES", DEFAULT_MAX_QUEUE_MESSAGES),
        )

    def open_stream(self, write_event: Callable[[str, str], None], endpoint_base: str) -> None:
        session = self._sessions.create()
        write_event("endpoint", f"{endpoint_base}?session_id={session.session_id}")
        try:
            while True:
                try:
                    payload = session.queue.get(timeout=KEEPALIVE_INTERVAL_SECONDS)
                except Empty:
                    write_event("", "")
                    continue
                write_event("message", payload)
        finally:
            self._sessions.delete(session.session_id)

    def handle_post(self, session_id: str, body: bytes) -> tuple[HTTPStatus, dict]:
        session = self._sessions.get(session_id)
        if session is None:
            return HTTPStatus.NOT_FOUND, {"error": "Unknown session"}
        try:
            message = json.loads(body.decode("utf-8"))
        except UnicodeDecodeError:
            return HTTPStatus.BAD_REQUEST, {"error": "Payload must be valid UTF-8"}
        except json.JSONDecodeError as exc:
            return HTTPStatus.BAD_REQUEST, {"error": f"Invalid JSON payload: {exc.msg}"}
        validation_error = _validate_json_rpc_message(message)
        if validation_error:
            return HTTPStatus.BAD_REQUEST, {"error": validation_error}
        try:
            response = self._server.handle_message(message)
        except Exception:
            return HTTPStatus.INTERNAL_SERVER_ERROR, {"error": "Message dispatch failed"}
        if response is not None:
            try:
                session.queue.put_nowait(json.dumps(response, ensure_ascii=False))
            except Full:
                self._sessions.delete(session_id)
                return HTTPStatus.SERVICE_UNAVAILABLE, {"error": "Session queue is full"}
        return HTTPStatus.ACCEPTED, {"ok": True}


def run_sse_server(server: JsonRpcMcpServer, host: str, port: int) -> None:
    httpd = ThreadingHTTPServer((host, port), build_handler(SseApp(server)))
    httpd.serve_forever()


def build_handler(app: SseApp) -> type[BaseHTTPRequestHandler]:
    class SseHandler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def do_GET(self) -> None:  # noqa: N802
            parsed = urlparse(self.path)
            if parsed.path == "/healthz":
                self._write_json(
                    HTTPStatus.OK, {"status": "ok", "service": "mcp-sse"}
                )
                return
            if parsed.path != "/sse":
                self.send_error(HTTPStatus.NOT_FOUND)
                return
            self.send_response(HTTPStatus.OK)
            for name, value in SSE_HEADERS.items():
                self.send_header(name, value)
            self.end_headers()
            try:
                app.open_stream(self._write_event, self._message_endpoint())
            except (BrokenPipeError, ConnectionResetError):
                return

        def do_POST(self) -> None:  # noqa: N802
            parsed = urlparse(self.path)
            if parsed.path != "/messages":
                self.send_error(HTTPStatus.NOT_FOUND)
                return
            session_id = parse_qs(parsed.query).get("session_id", [""])[0]
            if not session_id:
                self._write_json(HTTPStatus.BAD_REQUEST, {"error": "Missing session_id"})
                return
            raw_length = self.headers.get("Content-Length")
            if raw_length is None:
                self._write_json(HTTPStatus.LENGTH_REQUIRED, {"error": "Content-Length is required"})
                return
            try:
                length = int(raw_length)
            except ValueError:
                self._write_json(HTTPStatus.BAD_REQUEST, {"error": "Invalid Content-Length"})
                return
            if length < 0:
                self._write_json(HTTPStatus.BAD_REQUEST, {"error": "Invalid Content-Length"})
                return
            if length > app.max_request_bytes:
                self._write_json(HTTPStatus.REQUEST_ENTITY_TOO_LARGE, {"error": "Request body too large"})
                return
            status, payload = app.handle_post(session_id, self.rfile.read(length))
            self._write_json(status, payload)

        def log_message(self, format: str, *args) -> None:  # noqa: A003
            return

        def _message_endpoint(self) -> str:
            authority = self.headers.get("Host") or f"{self.server.server_address[0]}:{self.server.server_address[1]}"
            return f"http://{authority}/messages"

        def _write_event(self, event: str, data: str) -> None:
            if event:
                self.wfile.write(f"event: {event}{SSE_LINE_BREAK}".encode("utf-8"))
                self.wfile.write(f"data: {data}{SSE_LINE_BREAK}{SSE_LINE_BREAK}".encode("utf-8"))
            else:
                self.wfile.write(f": keepalive{SSE_LINE_BREAK}{SSE_LINE_BREAK}".encode("utf-8"))
            self.wfile.flush()

        def _write_json(self, status: HTTPStatus, payload: dict) -> None:
            body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

    return SseHandler


def _validate_json_rpc_message(message: object) -> str | None:
    if not isinstance(message, dict):
        return "JSON payload must be an object"
    if message.get("jsonrpc") != "2.0":
        return "jsonrpc must be '2.0'"
    if not isinstance(message.get("method"), str) or not message["method"]:
        return "method must be a non-empty string"
    if "params" in message and not isinstance(message["params"], dict):
        return "params must be an object"
    if "id" in message and (
        isinstance(message["id"], bool)
        or not isinstance(message["id"], (str, int, type(None)))
    ):
        return "id must be a string, integer, or null"
    return None


def _positive_env(name: str, default: int) -> int:
    raw = os.getenv(name)
    if raw is None:
        return default
    try:
        value = int(raw)
    except ValueError as exc:
        raise ValueError(f"{name} must be a positive integer") from exc
    if value <= 0:
        raise ValueError(f"{name} must be a positive integer")
    return value

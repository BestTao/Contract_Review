import json
import logging
import re
from dataclasses import dataclass
from typing import Any, Callable
from uuid import uuid4

from jsonschema import Draft202012Validator
from jsonschema.exceptions import SchemaError

from contract_mcp.errors import (
    ConfigurationError,
    ContractMcpError,
    DownloadError,
    ObjectStorageError,
    ValidationError,
)


DEFAULT_PROTOCOL_VERSION = "2024-11-05"
logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class ToolDefinition:
    name: str
    description: str
    input_schema: dict
    handler: Callable[[dict], Any]


class JsonRpcMcpServer:
    def __init__(
        self,
        server_name: str,
        tools: list[ToolDefinition],
        version: str = "0.1.0",
    ) -> None:
        self._server_name = server_name
        self._version = version
        self._tools = {tool.name: tool for tool in tools}
        self._validators: dict[str, Draft202012Validator] = {}
        for tool in tools:
            try:
                Draft202012Validator.check_schema(tool.input_schema)
            except SchemaError as exc:
                raise ValueError(f"invalid input schema for tool {tool.name}: {exc.message}") from exc
            self._validators[tool.name] = Draft202012Validator(tool.input_schema)

    def handle_message(self, message: object) -> dict | None:
        if not isinstance(message, dict):
            return self._error(None, -32600, "Invalid Request")
        method = message.get("method")
        request_id = message.get("id")
        if method == "initialize":
            return self._handle_initialize(message, request_id)
        if method == "notifications/initialized":
            return None
        if method == "ping":
            return self._success(request_id, {})
        if method == "tools/list":
            return self._success(request_id, {"tools": self._serialize_tools()})
        if method == "tools/call":
            return self._handle_tool_call(message, request_id)
        return self._error(request_id, -32601, f"Method not found: {method}")

    def _handle_initialize(self, message: dict, request_id: object) -> dict:
        params = message.get("params", {})
        if not isinstance(params, dict):
            return self._error(request_id, -32602, "params must be an object")
        protocol = params.get("protocolVersion")
        return self._success(
            request_id,
            {
                "protocolVersion": protocol or DEFAULT_PROTOCOL_VERSION,
                "capabilities": {"tools": {"listChanged": False}},
                "serverInfo": {"name": self._server_name, "version": self._version},
            },
        )

    def _serialize_tools(self) -> list[dict]:
        return [
            {
                "name": tool.name,
                "description": tool.description,
                "inputSchema": tool.input_schema,
            }
            for tool in self._tools.values()
        ]

    def _handle_tool_call(self, message: dict, request_id: object) -> dict:
        params = message.get("params", {})
        if not isinstance(params, dict):
            return self._error(request_id, -32602, "params must be an object")
        tool_name = params.get("name")
        arguments = params.get("arguments") or {}
        if tool_name not in self._tools:
            return self._error(request_id, -32602, f"Unknown tool: {tool_name}")
        if not isinstance(arguments, dict):
            return self._error(request_id, -32602, "tool arguments must be an object")
        try:
            validation_errors = sorted(
                self._validators[tool_name].iter_errors(arguments),
                key=lambda error: list(error.absolute_path),
            )
            if validation_errors:
                error = validation_errors[0]
                path = ".".join(str(part) for part in error.absolute_path)
                location = f"arguments.{path}" if path else "arguments"
                raise ValidationError(f"{location}: {error.message}")
            payload = self._tools[tool_name].handler(arguments)
        except Exception as exc:
            trace_id = uuid4().hex
            error = _classify_error(exc, tool_name, trace_id)
            if error["code"] == "INTERNAL_ERROR":
                logger.exception(
                    "tool call failed trace_id=%s tool=%s", trace_id, tool_name
                )
            else:
                logger.warning(
                    "tool call failed trace_id=%s tool=%s code=%s: %s",
                    trace_id,
                    tool_name,
                    error["code"],
                    error["message"],
                )
            return self._success(request_id, self._tool_error(error))
        return self._success(request_id, self._tool_success(payload))

    @staticmethod
    def _tool_success(payload: Any) -> dict:
        text = payload if isinstance(payload, str) else json.dumps(payload, ensure_ascii=False)
        result = {
            "content": [{"type": "text", "text": text}],
            "structuredContent": payload,
        }
        if not isinstance(payload, str):
            result["isError"] = False
        return result

    @staticmethod
    def _tool_error(error: dict[str, Any]) -> dict:
        return {
            "content": [{"type": "text", "text": error["message"]}],
            "structuredContent": {"error": error},
            "isError": True,
        }

    @staticmethod
    def _success(request_id: object, result: dict) -> dict:
        return {"jsonrpc": "2.0", "id": request_id, "result": result}

    @staticmethod
    def _error(request_id: object, code: int, message: str) -> dict:
        return {"jsonrpc": "2.0", "id": request_id, "error": {"code": code, "message": message}}


def _classify_error(exc: Exception, stage: str, trace_id: str) -> dict[str, Any]:
    if isinstance(exc, ValidationError):
        code, retryable, message = "VALIDATION_ERROR", False, _sanitize_message(str(exc))
    elif isinstance(exc, ConfigurationError):
        code, retryable, message = "CONFIGURATION_ERROR", False, _sanitize_message(str(exc))
    elif isinstance(exc, DownloadError):
        code, retryable, message = "DEPENDENCY_UNAVAILABLE", True, _sanitize_message(str(exc))
    elif isinstance(exc, ObjectStorageError):
        code, retryable, message = "DEPENDENCY_UNAVAILABLE", True, _sanitize_message(str(exc))
    elif isinstance(exc, ContractMcpError):
        code, retryable, message = "DOMAIN_ERROR", False, _sanitize_message(str(exc))
    else:
        code, retryable, message = "INTERNAL_ERROR", False, "Internal server error."
    return {
        "code": code,
        "message": message,
        "retryable": retryable,
        "stage": stage,
        "trace_id": trace_id,
    }


def _sanitize_message(message: str) -> str:
    sanitized = re.sub(r"(https?://[^?\s]+)\?[^\s]+", r"\1?<redacted>", message)
    sanitized = re.sub(
        r"(?i)(api[_-]?key|access[_-]?key|secret[_-]?key|password)\s*[=:]\s*\S+",
        r"\1=<redacted>",
        sanitized,
    )
    return sanitized

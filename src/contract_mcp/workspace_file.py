import math
from pathlib import Path
from typing import Any

from contract_mcp.errors import ValidationError
from contract_mcp.project_paths import workspace_root


SUPPORTED_TEXT_SUFFIXES = {".md", ".json"}


class WorkspaceTextFileReader:
    def __init__(self, workspace: Path | None = None) -> None:
        self._workspace = (workspace or workspace_root()).resolve()

    def read_text_file(self, file_path: str) -> str:
        path = self._resolve_supported_text_file(file_path)
        return path.read_text(encoding="utf-8")

    def read_text_file_edges(self, file_path: str, head_percent: Any, tail_percent: Any) -> str:
        path = self._resolve_supported_text_file(file_path)
        head = _validate_percent(head_percent, "head_percent")
        tail = _validate_percent(tail_percent, "tail_percent")
        content = path.read_text(encoding="utf-8")
        if head + tail >= 100:
            return content
        return _slice_edges(content, head, tail)

    def _resolve_supported_text_file(self, file_path: str) -> Path:
        if not isinstance(file_path, str) or not file_path.strip():
            raise ValidationError("file_path must be a non-empty string.")
        path = Path(file_path).expanduser().resolve()
        if not path.is_relative_to(self._workspace):
            raise ValidationError(f"file_path must be inside workspace: {self._workspace}")
        if not path.exists() or not path.is_file():
            raise ValidationError(f"file_path does not point to an existing file: {path}")
        if path.suffix.lower() not in SUPPORTED_TEXT_SUFFIXES:
            raise ValidationError(f"file_path must point to a .md or .json file: {path}")
        return path


def _validate_percent(value: Any, name: str) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValidationError(f"{name} must be a number between 0 and 100.")
    percent = float(value)
    if not math.isfinite(percent) or percent < 0 or percent > 100:
        raise ValidationError(f"{name} must be a number between 0 and 100.")
    return percent


def _slice_edges(content: str, head_percent: float, tail_percent: float) -> str:
    length = len(content)
    head_count = math.ceil(length * head_percent / 100)
    tail_count = math.ceil(length * tail_percent / 100)
    tail_start = max(head_count, length - tail_count)
    return content[:head_count] + content[tail_start:]

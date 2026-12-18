import json
import re
from typing import Any

import json_repair

from contract_mcp.errors import ValidationError


FENCED_JSON = re.compile(
    r"\A```(?:json)?[ \t]*\r?\n(?P<body>.*)\r?\n```[ \t]*\Z",
    re.DOTALL | re.IGNORECASE,
)


def parse_json_output(output: str, name: str) -> Any:
    text = output.lstrip("\ufeff").strip()
    fenced = FENCED_JSON.match(text)
    if fenced:
        text = fenced.group("body").strip()
    if not _looks_like_json_container(text):
        raise ValidationError(f"{name} must be valid JSON.")
    try:
        return json_repair.loads(text)
    except (json.JSONDecodeError, ValueError, TypeError) as exc:
        raise ValidationError(f"{name} must be valid JSON.") from exc


def unwrap_llm_result_item(item: dict[str, Any], name: str) -> Any:
    """Unwrap low-code / LLM payloads that nest JSON in an ``output`` string.

    Accepts ``{"output": "..."}`` and wrappers with extra sibling keys such as
    ``reasoning_content``. When ``output`` is a non-empty string, it is parsed
    and returned; otherwise the original item is returned unchanged.
    """
    output = item.get("output")
    if isinstance(output, str) and output.strip():
        return parse_json_output(output, f"{name}.output")
    return item


def _looks_like_json_container(text: str) -> bool:
    return bool(text) and text[0] in "{["

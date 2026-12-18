import json
from pathlib import Path
from typing import Any
from uuid import uuid4

from contract_mcp.errors import ValidationError
from contract_mcp.atomic_io import atomic_write_json
from contract_mcp.glossary import GlossaryService, selected_term_matches
from contract_mcp.project_paths import workspace_root


DEFAULT_CONTEXT_WINDOW = 1
DEFAULT_BATCH_SIZE = 8
LONG_SOURCE_CHAR_LIMIT = 300
TRANSLATION_CONTEXT_DIR = "translation-context"
SINGLE_UNIT_RULE = (
    "Return JSON only: {\"unit_id\":\"...\",\"translated_text\":\"...\"}. "
    "Translate source only. Use terms as reference. Context is for understanding only. "
    "If source is a Markdown table, return the translated Markdown table."
)
BATCH_UNIT_RULE = (
    "Return JSON only: [{\"unit_id\":\"...\",\"translated_text\":\"...\"}, ...]. "
    "Translate each unit source independently. Keep every unit_id and do not merge or omit units. "
    "Use each unit's terms as reference for that unit. Other units' terms are visible for consistency. Context is for understanding only. "
    "If a unit source is a Markdown table, return the translated Markdown table for that unit."
)


class TranslationContextService:
    def __init__(self, glossary_service: GlossaryService | None = None, workspace: Path | None = None) -> None:
        self._glossary_service = glossary_service or GlossaryService.from_env()
        self._workspace = (workspace or workspace_root()).resolve()

    def build_context(self, arguments: dict[str, Any]) -> dict[str, Any]:
        context = self.build_context_payload(arguments)
        context_path = self._write_context(context)
        return {
            "context_path": str(context_path),
            "batchId": context["batchId"],
            "fileTaskId": context["fileTaskId"],
            "sourceLanguage": context["sourceLanguage"],
            "targetLanguage": context["targetLanguage"],
            "translationScene": context["translationScene"],
            "glossaryVersion": context["glossaryVersion"],
            "summary": context["summary"],
        }

    def build_parallel_translation_inputs(self, arguments: dict[str, Any]) -> dict[str, Any]:
        context_path = arguments.get("context_path") if "context_path" in arguments else arguments.get("contextPath")
        start_index = _argument_optional_int(arguments, "start_index", "startIndex", default=0)
        limit = _optional_int(arguments.get("limit"), default=None)
        batch_size = _argument_optional_int(arguments, "batch_size", "batchSize", default=DEFAULT_BATCH_SIZE)
        if batch_size is None or batch_size < 1:
            raise ValidationError("batch_size must be greater than 0 when provided.")
        context = self.load_context(context_path)
        units = _slice_units(context["units"], start_index, limit)
        groups = pack_translation_units(units, batch_size)
        llm_inputs = [build_group_llm_input(context, group) for group in groups]
        return {
            "context_path": _string_value(context_path, "context_path"),
            "llm_inputs": llm_inputs,
            "summary": {
                "inputCount": len(llm_inputs),
                "unitCount": len(context["units"]),
                "packedUnitCount": len(units),
                "startIndex": start_index,
                "limit": limit,
                "batchSize": batch_size,
            },
        }

    def build_context_payload(self, arguments: dict[str, Any]) -> dict[str, Any]:
        documents = normalize_documents(arguments, self._workspace)
        skip_glossary = _argument_bool(arguments, "skip_glossary", "skipGlossary", default=False)
        source_language = _optional_string(arguments.get("source_language") or arguments.get("sourceLanguage"))
        target_language = _optional_string(arguments.get("target_language") or arguments.get("targetLanguage"))
        glossary_meta = (
            _empty_glossary_meta()
            if skip_glossary
            else self._glossary_service.sync(source_language, target_language)
        )
        units: list[dict[str, Any]] = []
        for document_index, document in enumerate(documents):
            document_units = document["translation_units"]
            block_by_id = {block["block_id"]: block for block in document["blocks"]}
            for unit_index, unit in enumerate(document_units):
                source_text = _string_value(unit.get("source_text"), "translation unit source_text")
                block = block_by_id.get(unit.get("block_id"), {})
                matched_terms = [] if skip_glossary else self._glossary_service.match_text(source_text)
                units.append(
                    {
                        "unitId": _string_value(unit.get("unit_id"), "translation unit unit_id"),
                        "documentIndex": document_index,
                        "blockId": _string_value(unit.get("block_id"), "translation unit block_id"),
                        "blockType": _string_value(unit.get("block_type"), "translation unit block_type"),
                        "sourceOrder": _int_value(unit.get("source_order"), "translation unit source_order"),
                        "sentenceIndex": _int_value(unit.get("sentence_index"), "translation unit sentence_index"),
                        "sourceText": source_text,
                        "sourceBlockMarkdown": block.get("markdown", source_text),
                        "matchedTerms": matched_terms,
                        "contextBefore": _nearby_sources(document_units, unit_index, -1),
                        "contextAfter": _nearby_sources(document_units, unit_index, 1),
                    }
                )
        return {
            "batchId": _optional_string(arguments.get("batch_id") or arguments.get("batchId")),
            "fileTaskId": _optional_string(arguments.get("file_task_id") or arguments.get("fileTaskId")),
            "sourceLanguage": source_language,
            "targetLanguage": target_language,
            "translationScene": _optional_string(
                arguments.get("translation_scene") or arguments.get("translationScene") or "CONTRACT"
            ),
            "glossaryVersion": glossary_meta,
            "documents": documents,
            "units": units,
            "promptHints": {
                "preserveMarkdown": True,
                "preserveNumbers": True,
                "preserveTables": True,
                "returnSchema": "translation_results_by_unit_id",
            },
            "summary": {
                "documentCount": len(documents),
                "unitCount": len(units),
                "matchedTermCount": sum(len(unit["matchedTerms"]) for unit in units),
            },
        }

    def load_context(self, context_path: Any) -> dict[str, Any]:
        path = resolve_context_path(context_path, self._workspace)
        payload = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(payload, dict):
            raise ValidationError("translation context file must contain a JSON object.")
        return payload

    def _write_context(self, context: dict[str, Any]) -> Path:
        output_dir = self._workspace / "contract-translate-mcp" / TRANSLATION_CONTEXT_DIR / f"job_{uuid4().hex}"
        output_dir.mkdir(parents=True, exist_ok=False)
        output_path = output_dir / "context.json"
        try:
            atomic_write_json(output_path, context)
        except Exception:
            output_dir.rmdir()
            raise
        return output_path


def build_llm_input(context: dict[str, Any], unit: dict[str, Any]) -> str:
    return build_group_llm_input(context, [unit])


def build_group_llm_input(context: dict[str, Any], units: list[dict[str, Any]]) -> str:
    if not units:
        raise ValidationError("translation unit group must not be empty.")
    if len(units) == 1:
        unit = units[0]
        payload = {
            "job": "translate_unit",
            "from": context.get("sourceLanguage"),
            "to": context.get("targetLanguage"),
            "scene": context.get("translationScene"),
            "rule": SINGLE_UNIT_RULE,
            "unit_id": unit["unitId"],
            "source": unit["sourceText"],
            "terms": _unit_terms(unit),
            "before": unit.get("contextBefore", []),
            "after": unit.get("contextAfter", []),
            "block_type": unit.get("blockType"),
        }
        return json.dumps(payload, ensure_ascii=False, separators=(",", ":"))
    payload = {
        "job": "translate_units",
        "from": context.get("sourceLanguage"),
        "to": context.get("targetLanguage"),
        "scene": context.get("translationScene"),
        "rule": BATCH_UNIT_RULE,
        "units": [
            {
                "unit_id": unit["unitId"],
                "source": unit["sourceText"],
                "block_type": unit.get("blockType"),
                "terms": _unit_terms(unit),
            }
            for unit in units
        ],
        "before": units[0].get("contextBefore", []),
        "after": units[-1].get("contextAfter", []),
    }
    return json.dumps(payload, ensure_ascii=False, separators=(",", ":"))


def pack_translation_units(units: list[dict[str, Any]], batch_size: int) -> list[list[dict[str, Any]]]:
    if batch_size < 1:
        raise ValidationError("batch_size must be greater than 0 when provided.")
    if batch_size == 1:
        return [[unit] for unit in units]
    groups: list[list[dict[str, Any]]] = []
    current: list[dict[str, Any]] = []

    def flush() -> None:
        if current:
            groups.append(list(current))
            current.clear()

    for unit in units:
        if _is_standalone_unit(unit):
            flush()
            groups.append([unit])
            continue
        if current and not _can_append_to_group(current, unit, batch_size):
            flush()
        current.append(unit)
    flush()
    return groups


def _is_standalone_unit(unit: dict[str, Any]) -> bool:
    block_type = str(unit.get("blockType") or "").lower()
    if block_type == "table":
        return True
    source_text = unit.get("sourceText")
    return isinstance(source_text, str) and len(source_text) >= LONG_SOURCE_CHAR_LIMIT


def _can_append_to_group(current: list[dict[str, Any]], unit: dict[str, Any], batch_size: int) -> bool:
    if len(current) >= batch_size:
        return False
    return current[-1].get("documentIndex") == unit.get("documentIndex")


def _unit_terms(unit: dict[str, Any]) -> list[dict[str, Any]]:
    return selected_term_matches(unit.get("matchedTerms", []))


def resolve_context_path(context_path: Any, workspace: Path | None = None) -> Path:
    source = Path(_string_value(context_path, "context_path")).expanduser().resolve()
    workspace_root_path = (workspace or workspace_root()).resolve()
    if not source.is_relative_to(workspace_root_path):
        raise ValidationError(f"context_path must be inside workspace: {workspace_root_path}")
    if not source.exists() or not source.is_file():
        raise ValidationError(f"context_path does not point to an existing file: {source}")
    return source


def normalize_documents(arguments: dict[str, Any], workspace: Path | None = None) -> list[dict[str, Any]]:
    workspace_root_path = (workspace or workspace_root()).resolve()
    document_paths = _document_paths_from_arguments(arguments)
    if document_paths:
        return [
            _normalize_document(_load_document_payload(document_path, workspace_root_path), index, workspace_root_path)
            for index, document_path in enumerate(document_paths)
        ]

    raw_documents = arguments.get("documents")
    if raw_documents is None and "json" in arguments:
        raw_documents = [arguments["json"]]
    if raw_documents is None and "translation_units" in arguments:
        raw_documents = [arguments]
    if not isinstance(raw_documents, list) or not raw_documents:
        raise ValidationError("document_path, document_paths, or documents must be provided.")
    return [_normalize_document(document, index, workspace_root_path) for index, document in enumerate(raw_documents)]


def _normalize_document(document: Any, index: int, workspace: Path) -> dict[str, Any]:
    if not isinstance(document, dict):
        raise ValidationError(f"documents[{index}] must be an object.")
    document = _resolve_document_reference(document, index, workspace)
    metadata = document.get("document") if isinstance(document.get("document"), dict) else {}
    summary = document.get("summary") if isinstance(document.get("summary"), dict) else {}
    blocks = _normalize_blocks(document.get("blocks"), index)
    units = _normalize_units(document.get("translation_units"), index)
    return {
        "documentIndex": index,
        "sourcePath": _optional_string(
            document.get("source_path")
            or document.get("sourcePath")
            or metadata.get("source_path")
            or metadata.get("sourcePath")
        ),
        "sourceFormat": _optional_string(
            document.get("source_format")
            or document.get("sourceFormat")
            or metadata.get("source_format")
            or metadata.get("sourceFormat")
            or "docx"
        ),
        "markdownPath": _optional_string(
            document.get("markdown_path")
            or document.get("markdownPath")
            or summary.get("markdown_output_path")
            or summary.get("markdownOutputPath")
        ),
        "jsonOutputPath": _optional_string(
            document.get("json_output_path")
            or document.get("jsonOutputPath")
            or document.get("document_path")
            or document.get("documentPath")
            or summary.get("json_output_path")
            or summary.get("jsonOutputPath")
        ),
        "sourceMarkdown": document.get("sourceMarkdown") or render_markdown(blocks),
        "blockCount": len(blocks),
        "translationUnitCount": len(units),
        "tableCount": sum(block.get("type") == "table" for block in blocks),
        "blocks": blocks,
        "translation_units": units,
    }


def _document_paths_from_arguments(arguments: dict[str, Any]) -> list[str]:
    raw_paths = arguments.get("document_paths") if "document_paths" in arguments else arguments.get("documentPaths")
    if raw_paths is not None:
        if not isinstance(raw_paths, list) or not raw_paths:
            raise ValidationError("document_paths must be a non-empty array when provided.")
        return [_string_value(path, "document_paths item") for path in raw_paths]
    raw_path = _first_present_value(arguments, "document_path", "documentPath", "json_output_path", "jsonOutputPath")
    return [] if raw_path is None else [_string_value(raw_path, "document_path")]


def _resolve_document_reference(document: dict[str, Any], index: int, workspace: Path) -> dict[str, Any]:
    if _has_inline_document_payload(document):
        return document
    inline_json = document.get("json")
    if isinstance(inline_json, dict):
        return _resolve_document_reference(inline_json, index, workspace)
    document_path = _document_path_from_reference(document)
    if document_path is None:
        return document
    return _load_document_payload(document_path, workspace)


def _has_inline_document_payload(document: dict[str, Any]) -> bool:
    return "blocks" in document and "translation_units" in document


def _document_path_from_reference(document: dict[str, Any]) -> str | None:
    summary = document.get("summary") if isinstance(document.get("summary"), dict) else {}
    value = _first_present_value(
        document,
        "document_path",
        "documentPath",
        "json_output_path",
        "jsonOutputPath",
    )
    if value is None:
        value = _first_present_value(
            summary,
            "json_output_path",
            "jsonOutputPath",
        )
    return None if value is None else _string_value(value, "document_path")


def _first_present_value(mapping: dict[str, Any], *keys: str) -> Any:
    return next(
        (mapping[key] for key in keys if key in mapping),
        None,
    )


def _load_document_payload(document_path: Any, workspace: Path) -> dict[str, Any]:
    path = resolve_workspace_json_path(document_path, workspace, "document_path")
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except json.JSONDecodeError as exc:
        raise ValidationError(f"document_path must point to a valid JSON file: {path}") from exc
    if not isinstance(payload, dict):
        raise ValidationError("document_path JSON must contain an object.")
    payload = dict(payload)
    payload.setdefault("document_path", str(path))
    return payload


def resolve_workspace_json_path(path_value: Any, workspace: Path, field_name: str) -> Path:
    source = Path(_string_value(path_value, field_name)).expanduser().resolve()
    if not source.is_relative_to(workspace):
        raise ValidationError(f"{field_name} must be inside workspace: {workspace}")
    if not source.exists() or not source.is_file():
        raise ValidationError(f"{field_name} does not point to an existing file: {source}")
    return source


def render_markdown(blocks: list[dict[str, Any]]) -> str:
    rendered = ""
    previous_type: str | None = None
    for block in blocks:
        block_markdown = block.get("markdown")
        if not isinstance(block_markdown, str) or not block_markdown:
            continue
        separator = "\n" if previous_type == "list_item" and block.get("type") == "list_item" else "\n\n"
        if not rendered:
            separator = ""
        rendered += separator + block_markdown
        previous_type = block.get("type")
    return rendered


def _normalize_blocks(raw_blocks: Any, document_index: int) -> list[dict[str, Any]]:
    if isinstance(raw_blocks, str):
        try:
            raw_blocks = json.loads(raw_blocks)
        except json.JSONDecodeError as exc:
            raise ValidationError(f"documents[{document_index}].blocks must be valid JSON when provided as string.") from exc
    if not isinstance(raw_blocks, list):
        raise ValidationError(f"documents[{document_index}].blocks must be an array.")
    blocks: list[dict[str, Any]] = []
    for block_index, block in enumerate(raw_blocks):
        if not isinstance(block, dict):
            raise ValidationError(f"documents[{document_index}].blocks[{block_index}] must be an object.")
        block_id = _string_value(block.get("block_id") or block.get("blockId"), "block_id")
        block_type = _string_value(block.get("type") or block.get("block_type") or block.get("blockType"), "block type")
        markdown = _string_value(block.get("markdown") or block.get("sourceBlockMarkdown"), "block markdown")
        normalized = dict(block)
        normalized["block_id"] = block_id
        normalized["source_order"] = _int_value(
            block.get("source_order") if "source_order" in block else block.get("sourceOrder"),
            "source_order",
        )
        normalized["type"] = block_type
        normalized["markdown"] = markdown
        blocks.append(normalized)
    return blocks


def _normalize_units(raw_units: Any, document_index: int) -> list[dict[str, Any]]:
    if not isinstance(raw_units, list) or not raw_units:
        raise ValidationError(f"documents[{document_index}].translation_units must be a non-empty array.")
    units: list[dict[str, Any]] = []
    seen_ids: set[str] = set()
    for unit_index, unit in enumerate(raw_units):
        if not isinstance(unit, dict):
            raise ValidationError(f"documents[{document_index}].translation_units[{unit_index}] must be an object.")
        unit_id = _string_value(unit.get("unit_id") or unit.get("unitId"), "unit_id")
        if unit_id in seen_ids:
            raise ValidationError(f"duplicate translation unit id: {unit_id}")
        seen_ids.add(unit_id)
        normalized = dict(unit)
        normalized["unit_id"] = unit_id
        normalized["block_id"] = _string_value(unit.get("block_id") or unit.get("blockId"), "block_id")
        normalized["block_type"] = _string_value(unit.get("block_type") or unit.get("blockType"), "block_type")
        normalized["sentence_index"] = _int_value(
            unit.get("sentence_index") if "sentence_index" in unit else unit.get("sentenceIndex"),
            "sentence_index",
        )
        normalized["source_order"] = _int_value(
            unit.get("source_order") if "source_order" in unit else unit.get("sourceOrder"),
            "source_order",
        )
        normalized["source_text"] = _string_value(unit.get("source_text") or unit.get("sourceText"), "source_text")
        units.append(normalized)
    return units


def _nearby_sources(units: list[dict[str, Any]], unit_index: int, direction: int) -> list[dict[str, Any]]:
    nearby: list[dict[str, Any]] = []
    for offset in range(1, DEFAULT_CONTEXT_WINDOW + 1):
        index = unit_index + direction * offset
        if index < 0 or index >= len(units):
            continue
        unit = units[index]
        nearby.append({"unitId": unit["unit_id"], "sourceText": unit["source_text"]})
    if direction < 0:
        nearby.reverse()
    return nearby


def _optional_string(value: Any) -> str | None:
    if value is None:
        return None
    if not isinstance(value, str):
        raise ValidationError("optional string fields must be strings when provided.")
    return value


def _empty_glossary_meta() -> dict[str, Any]:
    return {
        "enabled": False,
        "syncedAt": None,
        "catalogVersion": None,
        "dictionaries": [],
        "skipped": True,
    }


def _bool_value(value: Any, default: bool) -> bool:
    if value is None:
        return default
    if isinstance(value, bool):
        return value
    raise ValidationError("skip_glossary must be a boolean when provided.")


def _argument_bool(arguments: dict[str, Any], snake_name: str, camel_name: str, default: bool) -> bool:
    if snake_name in arguments:
        return _bool_value(arguments[snake_name], default)
    if camel_name in arguments:
        return _bool_value(arguments[camel_name], default)
    return default


def _string_value(value: Any, name: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ValidationError(f"{name} must be a non-empty string.")
    return value


def _int_value(value: Any, name: str) -> int:
    if isinstance(value, int):
        return value
    raise ValidationError(f"{name} must be an integer.")


def _optional_int(value: Any, default: int | None) -> int | None:
    if value is None:
        return default
    if isinstance(value, int):
        return value
    raise ValidationError("start_index, limit, and batch_size must be integers when provided.")


def _argument_optional_int(
    arguments: dict[str, Any],
    snake_name: str,
    camel_name: str,
    default: int | None,
) -> int | None:
    if snake_name in arguments:
        return _optional_int(arguments[snake_name], default)
    if camel_name in arguments:
        return _optional_int(arguments[camel_name], default)
    return default


def _slice_units(units: list[dict[str, Any]], start_index: int | None, limit: int | None) -> list[dict[str, Any]]:
    start = start_index or 0
    if start < 0:
        raise ValidationError("start_index must be greater than or equal to 0.")
    if limit is not None and limit < 1:
        raise ValidationError("limit must be greater than 0 when provided.")
    end = None if limit is None else start + limit
    return units[start:end]

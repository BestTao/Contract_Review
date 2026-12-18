import json
import re
from pathlib import Path
from typing import Any

from contract_mcp.errors import ValidationError
from contract_mcp.project_paths import workspace_root
from contract_mcp.translation_context import render_markdown, resolve_context_path


MARKDOWN_HEADING = re.compile(r"^(#{1,6})\s+(.+)$")


class TranslationOutputService:
    def __init__(self, workspace: Path | None = None) -> None:
        self._workspace = (workspace or workspace_root()).resolve()

    def assemble_output(self, arguments: dict[str, Any]) -> dict[str, Any]:
        context = self._load_context(arguments)
        translation_results = _normalize_translations(arguments.get("translations"))
        units = _context_units(context)
        documents = _context_documents(context)
        translations = translation_results["translations"]
        translation_status = _translation_status(units, translations, translation_results["reportedFailures"])
        blocks = _build_blocks(documents, units, translations)
        glossary_summary = _glossary_matches_summary(blocks)
        return {
            "status": translation_status["status"],
            "documentTitle": _document_title(blocks),
            "sourceMarkdown": _combined_source_markdown(documents),
            "translatedMarkdown": _render_translated_markdown(blocks),
            "translationStatus": translation_status,
            "blocks": blocks,
            "glossaryMatchesSummary": glossary_summary,
            "meta": {
                "parseMode": "RAW_FILE",
                "sourceFileType": documents[0].get("sourceFormat") if documents else None,
                "translationScene": context.get("translationScene") or "CONTRACT",
                "fallbackStrategy": "SOURCE_TEXT",
                "containsSourceFallback": translation_status["failedUnitCount"] > 0,
            },
        }

    def _load_context(self, arguments: dict[str, Any]) -> dict[str, Any]:
        context = arguments.get("context")
        if isinstance(context, dict):
            return context
        context_path = arguments.get("context_path") or arguments.get("contextPath")
        if context_path is None:
            raise ValidationError("context or context_path must be provided.")
        path = resolve_context_path(context_path, self._workspace)
        payload = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(payload, dict):
            raise ValidationError("translation context file must contain a JSON object.")
        return payload


def _normalize_translations(raw_translations: Any) -> dict[str, Any]:
    if not isinstance(raw_translations, list):
        raise ValidationError("translations must be an array.")
    translations: dict[str, str] = {}
    reported_failures: list[dict[str, Any]] = []
    seen_unit_ids: set[str] = set()
    for index, item in enumerate(raw_translations):
        if not isinstance(item, dict):
            raise ValidationError(f"translations[{index}] must be an object.")
        unit_id = item.get("unit_id") or item.get("unitId")
        translated_text = item.get("translated_text") or item.get("translatedText") or item.get("target_text")
        if not isinstance(unit_id, str) or not unit_id.strip():
            raise ValidationError(f"translations[{index}].unit_id must be a non-empty string.")
        if unit_id in seen_unit_ids:
            raise ValidationError(f"duplicate translation unit id in translations: {unit_id}")
        seen_unit_ids.add(unit_id)
        if isinstance(translated_text, str) and translated_text.strip():
            translations[unit_id] = translated_text
            continue
        reported_failures.append(
            {
                "unitId": unit_id,
                "reason": "invalid_translation",
                "message": _failure_message(item) or "translated_text must be a non-empty string.",
            }
        )
    return {"translations": translations, "reportedFailures": reported_failures}


def _context_units(context: dict[str, Any]) -> list[dict[str, Any]]:
    units = context.get("units")
    if not isinstance(units, list) or not units:
        raise ValidationError("context.units must be a non-empty array.")
    return units


def _context_documents(context: dict[str, Any]) -> list[dict[str, Any]]:
    documents = context.get("documents")
    if not isinstance(documents, list) or not documents:
        raise ValidationError("context.documents must be a non-empty array.")
    return documents


def _translation_status(
    units: list[dict[str, Any]],
    translations: dict[str, str],
    reported_failures: list[dict[str, Any]],
) -> dict[str, Any]:
    unit_by_id = {_unit_id(unit): unit for unit in units}
    success_unit_ids = [_unit_id(unit) for unit in units if _unit_id(unit) in translations]
    failed_units = _reported_failures(unit_by_id, reported_failures)
    failed_unit_ids = {failure["unitId"] for failure in failed_units}

    for unit in units:
        unit_id = _unit_id(unit)
        if unit_id in translations or unit_id in failed_unit_ids:
            continue
        failed_units.append(_failed_unit(unit, "missing_translation", "translation result was not provided."))
        failed_unit_ids.add(unit_id)

    for unit_id in translations:
        if unit_id not in unit_by_id:
            failed_units.append(
                {
                    "unitId": unit_id,
                    "reason": "unknown_unit",
                    "message": "translation unit id does not exist in context.",
                    "sourceText": None,
                    "blockId": None,
                    "documentIndex": None,
                    "sentenceIndex": None,
                }
            )

    status = _output_status(len(success_unit_ids), len(failed_units))
    return {
        "status": status,
        "isComplete": status == "SUCCESS",
        "hasSuccessfulTranslations": bool(success_unit_ids),
        "totalUnitCount": len(units),
        "translatedUnitCount": len(success_unit_ids),
        "failedUnitCount": len(failed_units),
        "successUnitIds": success_unit_ids,
        "failedUnits": failed_units,
    }


def _reported_failures(unit_by_id: dict[str, dict[str, Any]], failures: list[dict[str, Any]]) -> list[dict[str, Any]]:
    reported: list[dict[str, Any]] = []
    seen: set[str] = set()
    for failure in failures:
        unit_id = failure["unitId"]
        if unit_id in seen:
            continue
        seen.add(unit_id)
        unit = unit_by_id.get(unit_id)
        if unit is None:
            reported.append(
                {
                    "unitId": unit_id,
                    "reason": "unknown_unit",
                    "message": "translation unit id does not exist in context.",
                    "sourceText": None,
                    "blockId": None,
                    "documentIndex": None,
                    "sentenceIndex": None,
                }
            )
            continue
        reported.append(_failed_unit(unit, failure["reason"], failure["message"]))
    return reported


def _failed_unit(unit: dict[str, Any], reason: str, message: str) -> dict[str, Any]:
    return {
        "unitId": _unit_id(unit),
        "reason": reason,
        "message": message,
        "sourceText": _string_value(unit.get("sourceText"), "sourceText"),
        "blockId": _string_value(unit.get("blockId"), "unit blockId"),
        "documentIndex": _document_index(unit),
        "sentenceIndex": _int_value(unit.get("sentenceIndex"), "sentenceIndex"),
    }


def _output_status(success_count: int, failure_count: int) -> str:
    if failure_count == 0:
        return "SUCCESS"
    if success_count > 0:
        return "PARTIAL_SUCCESS"
    return "FAILED"


def _failure_message(item: dict[str, Any]) -> str | None:
    for key in ("error", "message", "failure_reason", "failureReason"):
        value = item.get(key)
        if isinstance(value, str) and value.strip():
            return value
    return None


def _build_blocks(
    documents: list[dict[str, Any]],
    units: list[dict[str, Any]],
    translations: dict[str, str],
) -> list[dict[str, Any]]:
    units_by_block: dict[tuple[int, str], list[dict[str, Any]]] = {}
    for unit in units:
        key = (_document_index(unit), _string_value(unit.get("blockId"), "unit blockId"))
        units_by_block.setdefault(key, []).append(unit)
    output_blocks: list[dict[str, Any]] = []
    for document in documents:
        document_index = _document_index(document)
        for block in sorted(document["blocks"], key=lambda item: item["source_order"]):
            block_id = _string_value(block.get("block_id"), "block_id")
            block_units = sorted(
                units_by_block.get((document_index, block_id), []),
                key=lambda item: _int_value(item.get("sentenceIndex"), "sentenceIndex"),
            )
            if not block_units:
                source_markdown = _string_value(block.get("markdown"), "block markdown")
                output_blocks.append(
                    {
                        "blockId": block_id,
                        "blockNo": len(output_blocks) + 1,
                        "blockType": _output_block_type(block),
                        "sourceBlockMarkdown": source_markdown,
                        "translatedBlockMarkdown": source_markdown,
                        "styleMeta": _style_meta(block),
                        "sentences": [],
                        "translationState": "SOURCE_FALLBACK",
                    }
                )
                continue
            sentences = [
                {
                    "sentenceId": _unit_id(unit),
                    "sentenceNo": index + 1,
                    "sourceText": _string_value(unit.get("sourceText"), "sourceText"),
                    "translatedText": translations.get(
                        _unit_id(unit), _string_value(unit.get("sourceText"), "sourceText")
                    ),
                    "translationState": (
                        "TRANSLATED" if _unit_id(unit) in translations else "SOURCE_FALLBACK"
                    ),
                    "matchedTerms": unit.get("matchedTerms") or [],
                }
                for index, unit in enumerate(block_units)
            ]
            source_markdown = _string_value(block.get("markdown"), "block markdown")
            translated_markdown = _translated_block_markdown(block, source_markdown, sentences)
            output_blocks.append(
                {
                    "blockId": block_id,
                    "blockNo": len(output_blocks) + 1,
                    "blockType": _output_block_type(block),
                    "sourceBlockMarkdown": source_markdown,
                    "translatedBlockMarkdown": translated_markdown,
                    "styleMeta": _style_meta(block),
                    "sentences": sentences,
                    "translationState": (
                        "SOURCE_FALLBACK"
                        if all(sentence["translationState"] == "SOURCE_FALLBACK" for sentence in sentences)
                        else "PARTIAL_FALLBACK"
                        if any(sentence["translationState"] == "SOURCE_FALLBACK" for sentence in sentences)
                        else "TRANSLATED"
                    ),
                }
            )
    return output_blocks


def _glossary_matches_summary(blocks: list[dict[str, Any]]) -> dict[str, int]:
    matches = [
        match
        for block in blocks
        for sentence in block["sentences"]
        for match in sentence["matchedTerms"]
    ]
    candidate_counts = [
        len(match.get("candidates") or [match])
        for match in matches
    ]
    return {
        "totalMatchCount": sum(candidate_counts),
        "selectedMatchCount": len(matches),
        "multiCandidateCount": sum(count > 1 for count in candidate_counts),
    }


def _translated_block_markdown(
    block: dict[str, Any],
    source_markdown: str,
    sentences: list[dict[str, Any]],
) -> str:
    block_type = str(block.get("type", "")).lower()
    translated_text = " ".join(sentence["translatedText"] for sentence in sentences)
    if block_type == "heading":
        level = _int_value(block.get("level", 1), "heading level")
        return f"{'#' * max(1, min(level, 6))} {translated_text}"
    if block_type == "list_item":
        level = _int_value(block.get("level", 0), "list level")
        marker = "-" if block.get("list_type") == "unordered" else "1."
        return f"{'  ' * level}{marker} {translated_text}"
    if block_type == "table":
        return sentences[0]["translatedText"]
    heading = MARKDOWN_HEADING.match(source_markdown)
    if heading:
        return f"{heading.group(1)} {translated_text}"
    return translated_text


def _render_translated_markdown(blocks: list[dict[str, Any]]) -> str:
    normalized_blocks = [
        {
            "type": block["blockType"].lower(),
            "markdown": block["translatedBlockMarkdown"],
        }
        for block in blocks
    ]
    return render_markdown(normalized_blocks)


def _combined_source_markdown(documents: list[dict[str, Any]]) -> str:
    return "\n\n".join(str(document.get("sourceMarkdown") or "") for document in documents).strip()


def _document_title(blocks: list[dict[str, Any]]) -> str:
    for block in blocks:
        if block["blockType"] == "HEADING":
            return _strip_markdown_heading(block["sourceBlockMarkdown"])
    for block in blocks:
        text = _strip_markdown_heading(block["sourceBlockMarkdown"]).strip()
        if text:
            return text
    return ""


def _strip_markdown_heading(text: str) -> str:
    match = MARKDOWN_HEADING.match(text)
    return match.group(2) if match else text


def _output_block_type(block: dict[str, Any]) -> str:
    block_type = str(block.get("type", "")).lower()
    if block_type == "heading" or MARKDOWN_HEADING.match(str(block.get("markdown", ""))):
        return "HEADING"
    return block_type.upper()


def _style_meta(block: dict[str, Any]) -> dict[str, Any]:
    block_type = str(block.get("type", "")).lower()
    heading_level = block.get("level") if block_type == "heading" else None
    return {
        "headingLevel": heading_level,
        "listType": block.get("list_type") if block_type == "list_item" else None,
        "indentLevel": block.get("level", 0) if block_type == "list_item" else 0,
        "table": block_type == "table",
        "quote": False,
        "align": "LEFT",
    }


def _unit_id(unit: dict[str, Any]) -> str:
    return _string_value(unit.get("unitId"), "unitId")


def _document_index(item: dict[str, Any]) -> int:
    return _int_value(item.get("documentIndex"), "documentIndex")


def _string_value(value: Any, name: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ValidationError(f"{name} must be a non-empty string.")
    return value


def _int_value(value: Any, name: str) -> int:
    if isinstance(value, int):
        return value
    raise ValidationError(f"{name} must be an integer.")

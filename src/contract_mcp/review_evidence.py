import re
from typing import Any

from contract_mcp.errors import ValidationError


WHITESPACE = re.compile(r"\s+")
MAX_CONTIGUOUS_EVIDENCE_BLOCKS = 3


def documents_by_id(documents: list[dict[str, Any]]) -> dict[str, dict[str, Any]]:
    return {document["document_id"]: document for document in documents}


def normalize_evidence_list(
    owner_id: str,
    raw_evidence: Any,
    documents: dict[str, dict[str, Any]],
    warnings: list[dict[str, Any]] | None = None,
    task: dict[str, Any] | None = None,
) -> list[dict[str, Any]]:
    if raw_evidence is None:
        return []
    if not isinstance(raw_evidence, list):
        message = f"{owner_id}.evidence must be an array."
        if warnings is None:
            raise ValidationError(message)
        warnings.append(
            {
                "type": "recoverable_invalid_evidence_item",
                "task_id": owner_id,
                "message": message + "; ignored evidence.",
            }
        )
        return []
    evidence: list[dict[str, Any]] = []
    seen: set[tuple[str, str, str, str | None]] = set()
    for index, raw_item in enumerate(raw_evidence):
        if not isinstance(raw_item, dict):
            message = f"{owner_id}.evidence[{index}] must be an object."
            if warnings is None:
                raise ValidationError(message)
            warnings.append(
                {
                    "type": "recoverable_invalid_evidence_item",
                    "task_id": owner_id,
                    "index": index,
                    "message": message + "; skipped.",
                }
            )
            continue
        try:
            document_id = _non_empty_string(
                raw_item.get("document_id"), f"{owner_id}.evidence[{index}].document_id"
            )
            block_id = _non_empty_string(
                raw_item.get("block_id"), f"{owner_id}.evidence[{index}].block_id"
            )
            quote = _non_empty_string(
                raw_item.get("quote"), f"{owner_id}.evidence[{index}].quote"
            )
        except ValidationError as exc:
            if warnings is None:
                raise
            warnings.append(
                {
                    "type": "recoverable_invalid_evidence_item",
                    "task_id": owner_id,
                    "index": index,
                    "message": str(exc) + "; skipped.",
                }
            )
            continue
        document = documents.get(document_id)
        if document is None:
            message = (
                f"{owner_id}.evidence[{index}] references unknown document_id."
            )
            if warnings is None:
                raise ValidationError(message)
            warnings.append(
                {
                    "type": "recoverable_invalid_evidence_ref",
                    "task_id": owner_id,
                    "index": index,
                    "document_id": document_id,
                    "block_id": block_id,
                    "message": message + "; skipped.",
                }
            )
            continue
        block = next((block for block in document["blocks"] if block["block_id"] == block_id), None)
        if block is None:
            message = f"{owner_id}.evidence[{index}] references unknown block_id."
            if warnings is None:
                raise ValidationError(message)
            warnings.append(
                {
                    "type": "recoverable_invalid_evidence_ref",
                    "task_id": owner_id,
                    "index": index,
                    "document_id": document_id,
                    "block_id": block_id,
                    "message": message + "; skipped.",
                }
            )
            continue
        normalized_quote = _normalized_text(quote)
        normalized_block = _normalized_text(block["markdown"])
        if normalized_quote not in normalized_block:
            if "..." in quote or "…" in quote:
                message = (
                    f"{owner_id}.evidence[{index}].quote contains an ellipsis and was not "
                    "copied verbatim from the referenced block."
                )
                if warnings is None:
                    raise ValidationError(message)
                warnings.append(
                    _invalid_quote_warning(owner_id, index, document_id, block_id, quote, message)
                )
                continue
            matched_blocks = _contiguous_quote_blocks(
                document,
                block_id,
                normalized_quote,
            )
            if matched_blocks is not None:
                scope = _evidence_scope(owner_id, index, raw_item, task, warnings)
                if scope is None:
                    continue
                for matched_block in matched_blocks:
                    matched_quote = matched_block["markdown"]
                    key = (
                        document_id,
                        matched_block["block_id"],
                        _normalized_text(matched_quote),
                        scope.get("fact_path"),
                    )
                    if key in seen:
                        continue
                    seen.add(key)
                    evidence.append(
                        _normalized_evidence(
                            document_id, document, matched_block, matched_quote, scope
                        )
                    )
                continue
            message = f"{owner_id}.evidence[{index}].quote was not found in referenced block."
            if warnings is None:
                raise ValidationError(message)
            warnings.append(
                _invalid_quote_warning(owner_id, index, document_id, block_id, quote, message)
            )
            continue
        scope = _evidence_scope(owner_id, index, raw_item, task, warnings)
        if scope is None:
            continue
        key = (document_id, block_id, normalized_quote, scope.get("fact_path"))
        if key in seen:
            continue
        seen.add(key)
        evidence.append(_normalized_evidence(document_id, document, block, quote, scope))
    return evidence


def _normalized_text(value: str) -> str:
    return WHITESPACE.sub("", value)


def _contiguous_quote_blocks(
    document: dict[str, Any],
    referenced_block_id: str,
    normalized_quote: str,
) -> list[dict[str, Any]] | None:
    blocks = document["blocks"]
    referenced_index = next(
        index
        for index, block in enumerate(blocks)
        if block["block_id"] == referenced_block_id
    )
    maximum_span = min(MAX_CONTIGUOUS_EVIDENCE_BLOCKS, len(blocks))
    for span_length in range(2, maximum_span + 1):
        first_start = max(0, referenced_index - span_length + 1)
        last_start = min(referenced_index, len(blocks) - span_length)
        for start in range(first_start, last_start + 1):
            candidate = blocks[start : start + span_length]
            if not _source_orders_are_contiguous(candidate):
                continue
            normalized_candidate = "".join(
                _normalized_text(block["markdown"])
                for block in candidate
            )
            if _quote_crosses_boundary_in_referenced_span(
                candidate,
                referenced_block_id,
                normalized_candidate,
                normalized_quote,
            ):
                return candidate
    return None


def _quote_crosses_boundary_in_referenced_span(
    blocks: list[dict[str, Any]],
    referenced_block_id: str,
    normalized_blocks: str,
    normalized_quote: str,
) -> bool:
    lengths = [_normalized_text(block["markdown"]) for block in blocks]
    boundaries: list[int] = []
    position = 0
    referenced_start = 0
    referenced_end = 0
    for block, text in zip(blocks, lengths):
        block_start = position
        position += len(text)
        if block["block_id"] == referenced_block_id:
            referenced_start = block_start
            referenced_end = position
        boundaries.append(position)

    match_start = normalized_blocks.find(normalized_quote)
    while match_start >= 0:
        match_end = match_start + len(normalized_quote)
        crosses_boundary = any(
            match_start < boundary < match_end
            for boundary in boundaries[:-1]
        )
        overlaps_referenced = (
            match_start < referenced_end and match_end > referenced_start
        )
        if crosses_boundary and overlaps_referenced:
            return True
        match_start = normalized_blocks.find(normalized_quote, match_start + 1)
    return False


def _source_orders_are_contiguous(blocks: list[dict[str, Any]]) -> bool:
    return all(
        current.get("source_order") == previous.get("source_order") + 1
        for previous, current in zip(blocks, blocks[1:])
        if isinstance(previous.get("source_order"), int)
        and isinstance(current.get("source_order"), int)
    ) and all(isinstance(block.get("source_order"), int) for block in blocks)


def _normalized_evidence(
    document_id: str,
    document: dict[str, Any],
    block: dict[str, Any],
    quote: str,
    scope: dict[str, Any],
) -> dict[str, Any]:
    normalized = {
        "document_id": document_id,
        "file_name": document["file_name"],
        "block_id": block["block_id"],
        "source_order": block["source_order"],
        "quote": quote,
        "block_markdown": block["markdown"],
        **scope,
    }
    if "page_index" in block:
        normalized["page_index"] = block["page_index"]
    return normalized


def _evidence_scope(
    owner_id: str,
    index: int,
    raw_item: dict[str, Any],
    task: dict[str, Any] | None,
    warnings: list[dict[str, Any]] | None,
) -> dict[str, Any] | None:
    if task is None:
        return {"task_id": owner_id}
    mapping = task.get("fact_path_subcheck_ids")
    mapping = mapping if isinstance(mapping, dict) else {}
    fact_path = raw_item.get("fact_path")
    if fact_path is None and len(mapping) == 1:
        fact_path = next(iter(mapping))
    if not isinstance(fact_path, str) or fact_path not in mapping:
        message = (
            f"{owner_id}.evidence[{index}] cannot be uniquely associated with a requested fact_path."
        )
        if warnings is None:
            raise ValidationError(message)
        warnings.append(
            {
                "task_id": owner_id,
                "type": "ambiguous_evidence_scope",
                "message": message,
                "evidence_index": index,
            }
        )
        return None
    allowed_subchecks = [item for item in mapping[fact_path] if isinstance(item, str)]
    requested_subchecks = raw_item.get("subcheck_ids")
    if requested_subchecks is None:
        subcheck_ids = allowed_subchecks
    elif isinstance(requested_subchecks, list) and all(
        isinstance(item, str) and item in allowed_subchecks for item in requested_subchecks
    ):
        subcheck_ids = list(dict.fromkeys(requested_subchecks))
    else:
        raise ValidationError(
            f"{owner_id}.evidence[{index}].subcheck_ids contains an unrequested subcheck."
        )
    return {
        "task_id": owner_id,
        "domain": task.get("domain"),
        "fact_path": fact_path,
        "subcheck_ids": subcheck_ids,
    }


def _invalid_quote_warning(
    owner_id: str,
    index: int,
    document_id: str,
    block_id: str,
    quote: str,
    message: str,
) -> dict[str, Any]:
    return {
        "task_id": owner_id,
        "type": "invalid_evidence_quote",
        "message": message,
        "evidence_index": index,
        "document_id": document_id,
        "block_id": block_id,
        "quote": quote,
    }


def _non_empty_string(value: Any, name: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ValidationError(f"{name} must be a non-empty string.")
    return value.strip()

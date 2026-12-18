import hashlib
import json
import re
from pathlib import Path
from typing import Any
from uuid import uuid4

from contract_mcp.errors import ValidationError
from contract_mcp.atomic_io import atomic_write_json
from contract_mcp.json_output import unwrap_llm_result_item
from contract_mcp.project_paths import workspace_root
from contract_mcp.review_extraction_planner import (
    build_extraction_payload,
    plan_extraction_tasks,
    refresh_task_size_estimation,
    task_subchecks,
)
from contract_mcp.review_context_estimator import input_budget_tokens
from contract_mcp.review_context_router import (
    build_document_inventory,
    context_strategy_summary,
    route_task_context,
)
from contract_mcp.review_spec import iter_spec_subchecks, subcheck_extraction_fact_paths
from contract_mcp.review_spec_store import ReviewSpecStore


REVIEW_CONTEXT_DIR = "review-context"
REVIEW_MANIFEST_DIR = "review-manifest"
REVIEW_FACT_PLAN_DIR = "review-fact-plan"
MIN_NORMAL_TEXT_LENGTH = 100
WHITESPACE = re.compile(r"\s+")


class ContractReviewContextService:
    def __init__(self, workspace: Path | None = None, spec_store: ReviewSpecStore | None = None) -> None:
        self._workspace = (workspace or workspace_root()).resolve()
        self._spec_store = spec_store or ReviewSpecStore(self._workspace)

    def build_context(self, arguments: dict[str, Any]) -> dict[str, Any]:
        contract_id = _non_empty_string(arguments.get("contract_id"), "contract_id")
        document_paths = _non_empty_string_array(arguments.get("document_paths"), "document_paths")
        documents = [
            _load_document(path, index, self._workspace)
            for index, path in enumerate(document_paths)
        ]
        context = {
            "schema_version": "1.0",
            "contract_id": contract_id,
            "documents": documents,
            "summary": {
                "document_count": len(documents),
                "block_count": sum(len(document["blocks"]) for document in documents),
                "table_count": sum(
                    block["type"] == "table"
                    for document in documents
                    for block in document["blocks"]
                ),
            },
        }
        context_path = _write_json(
            self._workspace,
            REVIEW_CONTEXT_DIR,
            "review-context.json",
            context,
        )
        metadata_inputs = [_metadata_input(contract_id, document) for document in documents]
        return {
            "context_path": str(context_path),
            "metadata_inputs": metadata_inputs,
            "summary": {
                **context["summary"],
                "metadata_input_count": len(metadata_inputs),
            },
        }

    def assemble_manifest(self, arguments: dict[str, Any]) -> dict[str, Any]:
        allow_partial = arguments.get("allow_partial", False)
        if not isinstance(allow_partial, bool):
            raise ValidationError("allow_partial must be a boolean.")
        context_path = resolve_review_path(
            arguments.get("context_path"), self._workspace, "context_path"
        )
        context = _load_json_object(context_path, "review context")
        documents = _context_documents(context)
        raw_metadata = arguments.get("metadata_results")
        if allow_partial and raw_metadata == []:
            metadata_results = []
        else:
            metadata_results = _normalize_result_array(raw_metadata, "metadata_results")
        metadata_by_document = _metadata_by_document(
            metadata_results, documents, allow_partial=allow_partial
        )
        manifest_documents = []
        for document in documents:
            document_id = document["document_id"]
            metadata = metadata_by_document[document_id]
            manifest_documents.append(
                {
                    **document,
                    "document_type": metadata["document_type"],
                    "title": metadata["title"],
                    "semantic_summary": metadata["summary"],
                    "topics": metadata["topics"],
                    "parties": metadata["parties"],
                    "metadata_complete": metadata["metadata_complete"],
                    "metadata_warning": metadata.get("metadata_warning"),
                }
            )
        manifest = {
            "schema_version": "1.0",
            "contract_id": context["contract_id"],
            "context_path": str(context_path),
            "documents": manifest_documents,
            "summary": {
                **context.get("summary", {}),
                "metadata_complete": all(
                    document["metadata_complete"] for document in manifest_documents
                ),
                "metadata_incomplete_count": sum(
                    not document["metadata_complete"] for document in manifest_documents
                ),
            },
        }
        manifest_path = _write_json(
            self._workspace,
            REVIEW_MANIFEST_DIR,
            "contract-manifest.json",
            manifest,
        )
        return {
            "manifest_path": str(manifest_path),
            "summary": manifest["summary"],
        }

    def build_review_extraction_inputs(self, arguments: dict[str, Any]) -> dict[str, Any]:
        manifest_path = resolve_review_path(
            arguments.get("manifest_path"), self._workspace, "manifest_path"
        )
        manifest = _load_json_object(manifest_path, "contract manifest")
        documents = _context_documents(manifest)
        spec = self._spec_store.load(arguments.get("spec_name"))
        tasks, planner_metadata = plan_extraction_tasks(
            manifest,
            spec,
            arguments.get("planning_options"),
            arguments.get("planner_mode"),
        )
        retry_task_ids = _validate_retry_task_ids(arguments.get("retry_task_ids"), tasks)
        input_tasks = (
            tasks
            if retry_task_ids is None
            else [task for task in tasks if task["task_id"] in retry_task_ids]
        )
        planning_options = planner_metadata["planning_options"]
        subchecks_by_task = {
            task["task_id"]: task_subchecks(spec, task) for task in tasks
        }
        inventory = build_document_inventory(manifest, tasks, subchecks_by_task)
        inventory_path = _write_json(
            self._workspace,
            REVIEW_FACT_PLAN_DIR,
            "review-document-inventory.json",
            inventory,
        )
        routed_documents: dict[str, list[dict[str, Any]]] = {}
        routed_inventories: dict[str, dict[str, Any] | None] = {}
        for task in tasks:
            selected_documents, diagnostics = route_task_context(
                manifest,
                task,
                subchecks_by_task[task["task_id"]],
                inventory,
                task.get("context_strategy", "full_document"),
                planning_options.get("max_adjacent_blocks", 1),
            )
            task["context_strategy"] = diagnostics["strategy"]
            task["context_diagnostics"] = diagnostics
            for fact_group in task.get("fact_groups", []):
                if isinstance(fact_group, dict):
                    fact_group["context_strategy"] = diagnostics["strategy"]
            if diagnostics.get("fallback"):
                task["context_fallback"] = diagnostics["fallback"]
            routed_documents[task["task_id"]] = selected_documents
            # Inventory is only useful when body blocks were stripped (inventory strategies).
            # Attaching it to candidate_blocks payloads re-introduces full-doc noise.
            routed_inventories[task["task_id"]] = (
                inventory
                if diagnostics["strategy"]
                in {"global_inventory", "cross_document_fields"}
                else None
            )
            refresh_task_size_estimation(
                manifest,
                spec,
                task,
                planning_options,
                selected_documents,
                routed_inventories[task["task_id"]],
            )
            if task["estimated_input_tokens"] > input_budget_tokens(planning_options):
                raise ValidationError(
                    f"{task['task_id']} context exceeds input budget after routing: "
                    f"{task['estimated_input_tokens']} > "
                    f"{input_budget_tokens(planning_options)} tokens."
                )
        task_domains = {task["domain"] for task in tasks}
        estimated_inputs = [
            task.get("estimated_input_tokens")
            for task in tasks
            if isinstance(task.get("estimated_input_tokens"), int)
        ]
        plan = {
            "schema_version": "2.0" if planner_metadata["planner_mode"] == "budget_v2" else "1.0",
            "contract_id": manifest["contract_id"],
            "manifest_path": str(manifest_path),
            "spec_name": spec["spec_name"],
            "planner_mode": planner_metadata["planner_mode"],
            "planning_options": planning_options,
            "fact_path_owners": planner_metadata["fact_path_owners"],
            "document_inventory_path": str(inventory_path),
            "context_summary": context_strategy_summary(tasks),
            "stable_context_sha256": planner_metadata["stable_context_sha256"],
            "model_tier_counts": _model_tier_counts(tasks),
            "tasks": tasks,
            "summary": {
                "domain_count": len(task_domains),
                "task_count": len(tasks),
                "fact_path_count": planner_metadata["fact_path_count"],
                "document_count": len(documents),
                "review_item_count": sum(len(module["items"]) for module in spec["modules"]),
                "review_subcheck_count": sum(
                    len(item["subchecks"])
                    for module in spec["modules"]
                    for item in module["items"]
                ),
                "total_score": spec["total_score"],
                "largest_task_estimated_input_tokens": max(estimated_inputs, default=None),
                "input_task_count": len(input_tasks),
            },
        }
        if retry_task_ids is not None:
            plan["retry_task_ids"] = retry_task_ids
        plan_path = _write_json(
            self._workspace,
            REVIEW_FACT_PLAN_DIR,
            "review-fact-plan.json",
            plan,
        )
        extraction_inputs = [
            _extraction_input(
                manifest,
                task,
                spec,
                routed_documents[task["task_id"]],
                routed_inventories[task["task_id"]],
            )
            for task in input_tasks
        ]
        return {
            "fact_plan_path": str(plan_path),
            "extraction_inputs": extraction_inputs,
            "summary": {
                **plan["summary"],
                "input_count": len(extraction_inputs),
                "retry_task_ids": retry_task_ids,
            },
        }


def resolve_review_path(path_value: Any, workspace: Path, field_name: str) -> Path:
    source = Path(_non_empty_string(path_value, field_name)).expanduser().resolve()
    if not source.is_relative_to(workspace):
        raise ValidationError(f"{field_name} must be inside workspace: {workspace}")
    if not source.exists() or not source.is_file():
        raise ValidationError(f"{field_name} does not point to an existing file: {source}")
    return source


def _load_document(path_value: str, index: int, workspace: Path) -> dict[str, Any]:
    path = resolve_review_path(path_value, workspace, f"document_paths[{index}]")
    payload = _load_json_object(path, f"document_paths[{index}]")
    blocks = _normalize_blocks(payload.get("blocks"), index)
    metadata = payload.get("document") if isinstance(payload.get("document"), dict) else {}
    summary = payload.get("summary") if isinstance(payload.get("summary"), dict) else {}
    diagnostics = payload.get("diagnostics") if isinstance(payload.get("diagnostics"), dict) else {}
    source_path = metadata.get("source_path")
    source_name = Path(source_path).name if isinstance(source_path, str) and source_path else path.stem
    markdown = _render_markdown(blocks)
    digest = hashlib.sha256(path.read_bytes()).hexdigest()
    document_id = f"doc_{index + 1:03d}_{digest[:12]}"
    return {
        "document_id": document_id,
        "document_index": index,
        "document_path": str(path),
        "source_path": source_path,
        "file_name": source_name,
        "source_format": metadata.get("source_format"),
        "parse_route": metadata.get("route"),
        "markdown_path": payload.get("markdown_path") or summary.get("markdown_output_path"),
        "content_sha256": digest,
        "parse_quality": _parse_quality(markdown, blocks, diagnostics),
        "diagnostics": diagnostics,
        "blocks": blocks,
        "markdown": markdown,
    }


def _normalize_blocks(raw_blocks: Any, document_index: int) -> list[dict[str, Any]]:
    if not isinstance(raw_blocks, list) or not raw_blocks:
        raise ValidationError(f"document_paths[{document_index}].blocks must be a non-empty array.")
    blocks: list[dict[str, Any]] = []
    seen_ids: set[str] = set()
    for block_index, block in enumerate(raw_blocks):
        if not isinstance(block, dict):
            raise ValidationError(
                f"document_paths[{document_index}].blocks[{block_index}] must be an object."
            )
        block_id = _non_empty_string(
            block.get("block_id"), f"document_paths[{document_index}].blocks[{block_index}].block_id"
        )
        if block_id in seen_ids:
            raise ValidationError(f"duplicate block_id in document {document_index}: {block_id}")
        seen_ids.add(block_id)
        source_order = block.get("source_order")
        if not isinstance(source_order, int):
            raise ValidationError(f"block {block_id}.source_order must be an integer.")
        normalized = {
            "block_id": block_id,
            "source_order": source_order,
            "type": _non_empty_string(block.get("type"), f"block {block_id}.type"),
            "markdown": _non_empty_string(block.get("markdown"), f"block {block_id}.markdown"),
        }
        if isinstance(block.get("page_index"), int):
            normalized["page_index"] = block["page_index"]
        blocks.append(normalized)
    return sorted(blocks, key=lambda item: item["source_order"])


def _parse_quality(
    markdown: str,
    blocks: list[dict[str, Any]],
    diagnostics: dict[str, Any],
) -> str:
    if not markdown.strip() or not blocks:
        return "empty_or_too_short"
    if len(WHITESPACE.sub("", markdown)) < MIN_NORMAL_TEXT_LENGTH:
        return "empty_or_too_short"
    ignored_count = sum(
        value
        for key, value in diagnostics.items()
        if key.startswith("ignored_") and isinstance(value, int)
    )
    if ignored_count > 0:
        return "low_text_quality"
    return "normal"


def _metadata_input(contract_id: str, document: dict[str, Any]) -> str:
    payload = {
        "job": "extract_contract_metadata",
        "contract_id": contract_id,
        "document_id": document["document_id"],
        "file_name": document["file_name"],
        "source_format": document["source_format"],
        "parse_quality": document["parse_quality"],
        "instruction": (
            "Return JSON only with document_id, document_type, title, summary, topics, parties. "
            "Do not perform contract risk review. topics and parties must be string arrays."
        ),
        "markdown": document["markdown"],
    }
    return json.dumps(payload, ensure_ascii=False, separators=(",", ":"))


def _extraction_input(
    manifest: dict[str, Any],
    task: dict[str, Any],
    spec: dict[str, Any],
    documents: list[dict[str, Any]] | None = None,
    inventory: dict[str, Any] | None = None,
) -> str:
    payload = build_extraction_payload(manifest, task, spec, documents, inventory)
    return json.dumps(payload, ensure_ascii=False, separators=(",", ":"))


def _spec_fact_paths(spec: dict[str, Any]) -> list[str]:
    paths: list[str] = []
    seen: set[str] = set()
    for _module, _item, subcheck in iter_spec_subchecks(spec):
        if subcheck.get("rule_type") == "external_data_compare":
            continue
        for path in subcheck_extraction_fact_paths(subcheck):
            if path not in seen:
                seen.add(path)
                paths.append(path)
    return paths


def _task_fact_paths(spec: dict[str, Any], task: dict[str, Any]) -> list[str]:
    paths: list[str] = []
    seen: set[str] = set()
    for subcheck in _task_subchecks(spec, task):
        if subcheck.get("rule_type") == "external_data_compare":
            continue
        for path in subcheck.get("fact_paths", []):
            if isinstance(path, str) and path not in seen:
                seen.add(path)
                paths.append(path)
    return paths


def _task_fact_path_subcheck_ids(
    spec: dict[str, Any], task: dict[str, Any]
) -> dict[str, list[str]]:
    mapping: dict[str, list[str]] = {}
    for subcheck in _task_subchecks(spec, task):
        if subcheck.get("rule_type") == "external_data_compare":
            continue
        subcheck_id = subcheck.get("subcheck_id")
        if not isinstance(subcheck_id, str):
            continue
        for path in subcheck.get("fact_paths", []):
            if isinstance(path, str):
                mapping.setdefault(path, []).append(subcheck_id)
    return mapping


def _domain_subcheck_ids(spec: dict[str, Any], domain: str) -> list[str]:
    selected = []
    for _module, _item, subcheck in iter_spec_subchecks(spec):
        if subcheck.get("rule_type") == "external_data_compare":
            continue
        if not subcheck_extraction_fact_paths(subcheck):
            continue
        domains = subcheck.get("domains")
        if isinstance(domains, list) and domain in domains:
            selected.append(subcheck["subcheck_id"])
    return selected


def _task_subchecks(spec: dict[str, Any], task: dict[str, Any]) -> list[dict[str, Any]]:
    selected_ids = set(task.get("subcheck_ids", []))
    payload = []
    for module, item, subcheck in iter_spec_subchecks(spec):
        if subcheck["subcheck_id"] not in selected_ids:
            continue
        payload.append(
            {
                "module_id": module["module_id"],
                "item_id": item["item_id"],
                "subcheck_id": subcheck["subcheck_id"],
                "subcheck_name": subcheck["subcheck_name"],
                "rule_type": subcheck["rule_type"],
                "score_mode": subcheck["score_mode"],
                "fact_path": subcheck.get("fact_path"),
                "fact_paths": subcheck_extraction_fact_paths(subcheck),
                "data_sources": subcheck.get("data_sources", []),
                "evidence_required": subcheck.get("evidence_required", False),
            }
        )
        if (
            isinstance(subcheck.get("tiers"), list)
            and not isinstance(subcheck.get("deterministic_rule"), dict)
        ):
            payload[-1]["allowed_tiers"] = [
                tier["tier"]
                for tier in subcheck["tiers"]
                if isinstance(tier, dict) and isinstance(tier.get("tier"), str)
            ]
            payload[-1]["tier_guidance"] = [
                {"tier": tier["tier"], "when": tier["when"]}
                for tier in subcheck["tiers"]
                if isinstance(tier, dict)
                and isinstance(tier.get("tier"), str)
                and isinstance(tier.get("when"), str)
            ]
        if isinstance(subcheck.get("review_guidance"), dict):
            payload[-1]["review_guidance"] = subcheck["review_guidance"]
    return payload


def _review_document(document: dict[str, Any]) -> dict[str, Any]:
    return {
        "document_id": document["document_id"],
        "file_name": document["file_name"],
        "source_format": document["source_format"],
        "parse_quality": document["parse_quality"],
        "document_type": document["document_type"],
        "title": document["title"],
        "semantic_summary": document["semantic_summary"],
        "topics": document["topics"],
        "parties": document["parties"],
        "metadata_complete": document.get("metadata_complete", True),
        "metadata_warning": document.get("metadata_warning"),
        "blocks": document["blocks"],
    }


def _metadata_by_document(
    results: list[dict[str, Any]],
    documents: list[dict[str, Any]],
    allow_partial: bool = False,
) -> dict[str, dict[str, Any]]:
    expected_ids = {document["document_id"] for document in documents}
    normalized: dict[str, dict[str, Any]] = {}
    for index, result in enumerate(results):
        document_id = _non_empty_string(
            result.get("document_id"), f"metadata_results[{index}].document_id"
        )
        if document_id not in expected_ids:
            raise ValidationError(f"unknown metadata document_id: {document_id}")
        if document_id in normalized:
            raise ValidationError(f"duplicate metadata document_id: {document_id}")
        try:
            normalized[document_id] = {
                "document_type": _non_empty_string(
                    result.get("document_type"), f"metadata_results[{index}].document_type"
                ),
                "title": _non_empty_string(result.get("title"), f"metadata_results[{index}].title"),
                "summary": _non_empty_string(
                    result.get("summary"), f"metadata_results[{index}].summary"
                ),
                "topics": _string_array(result.get("topics"), f"metadata_results[{index}].topics"),
                "parties": _string_array(result.get("parties"), f"metadata_results[{index}].parties"),
                "metadata_complete": True,
            }
        except ValidationError as exc:
            if not allow_partial:
                raise
            document = next(item for item in documents if item["document_id"] == document_id)
            normalized[document_id] = _fallback_metadata(document, str(exc))
    missing_ids = expected_ids - set(normalized)
    if missing_ids and not allow_partial:
        raise ValidationError(f"metadata results missing document_ids: {sorted(missing_ids)}")
    if allow_partial:
        documents_by_id = {document["document_id"]: document for document in documents}
        for document_id in missing_ids:
            document = documents_by_id[document_id]
            normalized[document_id] = _fallback_metadata(
                document, "metadata result was not provided; defaults were used."
            )
    return normalized


def _fallback_metadata(document: dict[str, Any], warning: str) -> dict[str, Any]:
    return {
        "document_type": "unknown",
        "title": Path(document["file_name"]).stem,
        "summary": "",
        "topics": [],
        "parties": [],
        "metadata_complete": False,
        "metadata_warning": warning,
    }


def _normalize_result_array(value: Any, name: str) -> list[dict[str, Any]]:
    if not isinstance(value, list) or not value:
        raise ValidationError(f"{name} must be a non-empty array.")
    results = []
    for index, item in enumerate(value):
        if not isinstance(item, dict):
            raise ValidationError(f"{name}[{index}] must be an object.")
        item = unwrap_llm_result_item(item, f"{name}[{index}]")
        if not isinstance(item, dict):
            raise ValidationError(f"{name}[{index}] must resolve to an object.")
        results.append(item)
    return results


def _context_documents(payload: dict[str, Any]) -> list[dict[str, Any]]:
    documents = payload.get("documents")
    if not isinstance(documents, list) or not documents:
        raise ValidationError("documents must be a non-empty array.")
    return documents


def _load_json_object(path: Path, name: str) -> dict[str, Any]:
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except json.JSONDecodeError as exc:
        raise ValidationError(f"{name} must contain valid JSON: {path}") from exc
    if not isinstance(payload, dict):
        raise ValidationError(f"{name} must contain a JSON object.")
    return payload


def _write_json(workspace: Path, directory: str, file_name: str, payload: dict[str, Any]) -> Path:
    output_dir = workspace / "contract-review-mcp" / directory / f"job_{uuid4().hex}"
    output_dir.mkdir(parents=True, exist_ok=False)
    output_path = output_dir / file_name
    try:
        atomic_write_json(output_path, payload)
    except Exception:
        output_dir.rmdir()
        raise
    return output_path


def _render_markdown(blocks: list[dict[str, Any]]) -> str:
    rendered = ""
    previous_type: str | None = None
    for block in blocks:
        separator = "\n" if previous_type == "list_item" and block["type"] == "list_item" else "\n\n"
        if not rendered:
            separator = ""
        rendered += separator + block["markdown"]
        previous_type = block["type"]
    return rendered


def _non_empty_string(value: Any, name: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ValidationError(f"{name} must be a non-empty string.")
    return value.strip()


def _non_empty_string_array(value: Any, name: str) -> list[str]:
    if not isinstance(value, list) or not value:
        raise ValidationError(f"{name} must be a non-empty array.")
    return [_non_empty_string(item, f"{name}[{index}]") for index, item in enumerate(value)]


def _validate_retry_task_ids(
    value: Any, tasks: list[dict[str, Any]]
) -> list[str] | None:
    if value is None:
        return None
    task_ids = _non_empty_string_array(value, "retry_task_ids")
    if len(set(task_ids)) != len(task_ids):
        raise ValidationError("retry_task_ids contains duplicate task IDs.")
    known_ids = {task["task_id"] for task in tasks}
    unknown_ids = set(task_ids) - known_ids
    if unknown_ids:
        raise ValidationError(f"retry_task_ids contains unknown task IDs: {sorted(unknown_ids)}")
    return task_ids


def _model_tier_counts(tasks: list[dict[str, Any]]) -> dict[str, int]:
    counts: dict[str, int] = {}
    for task in tasks:
        tier = task.get("model_tier", "default")
        counts[tier] = counts.get(tier, 0) + 1
    return counts


def _string_array(value: Any, name: str) -> list[str]:
    if not isinstance(value, list):
        raise ValidationError(f"{name} must be an array.")
    return [_non_empty_string(item, f"{name}[{index}]") for index, item in enumerate(value)]


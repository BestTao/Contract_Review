import json
from pathlib import Path
from typing import Any
from uuid import uuid4

from contract_mcp.errors import ValidationError
from contract_mcp.atomic_io import atomic_write_json
from contract_mcp.json_output import unwrap_llm_result_item
from contract_mcp.project_paths import workspace_root
from contract_mcp.review_context import resolve_review_path
from contract_mcp.review_evidence import documents_by_id, normalize_evidence_list
from contract_mcp.review_external_facts import normalize_external_facts


REVIEW_FACTS_DIR = "review-facts"

# Warnings that record LLM output hygiene fixes but do not block scoring readiness.
NON_BLOCKING_WARNING_TYPES = frozenset(
    {
        "recoverable_duplicate_fact_path",
        "recoverable_conflicting_fact_path",
        "recoverable_unexpected_fact_path",
        "recoverable_duplicate_key",
        "recoverable_invalid_evidence_ref",
        "recoverable_invalid_evidence_item",
    }
)


class ContractReviewFactsService:
    def __init__(self, workspace: Path | None = None) -> None:
        self._workspace = (workspace or workspace_root()).resolve()

    def assemble_facts(self, arguments: dict[str, Any]) -> dict[str, Any]:
        allow_partial = arguments.get("allow_partial", False)
        if not isinstance(allow_partial, bool):
            raise ValidationError("allow_partial must be a boolean.")
        fact_plan_path = resolve_review_path(
            arguments.get("fact_plan_path"), self._workspace, "fact_plan_path"
        )
        fact_plan = _load_json_object(fact_plan_path, "review fact plan")
        manifest_path = resolve_review_path(
            fact_plan.get("manifest_path"), self._workspace, "manifest_path"
        )
        manifest = _load_json_object(manifest_path, "contract manifest")
        plan_tasks = _plan_tasks(fact_plan)
        task_by_id = {task["task_id"]: task for task in plan_tasks}
        outputs = _normalize_outputs(arguments.get("extraction_outputs"))
        document_lookup = documents_by_id(manifest["documents"])

        facts: dict[str, Any] = {}
        signals: dict[str, Any] = {}
        extracted_fields: dict[str, Any] = {}
        evidence: list[dict[str, Any]] = []
        completed_domains: set[str] = set()
        completed_tasks: set[str] = set()
        fact_gaps: list[dict[str, Any]] = []
        warnings: list[dict[str, Any]] = []
        task_diagnostics: dict[str, Any] = {}
        seen_tasks: set[str] = set()

        for output in outputs:
            _reject_forbidden_review_fields(output)
            task_id = _non_empty_string(output.get("task_id"), "extraction_outputs[].task_id")
            task = task_by_id.get(task_id)
            if task is None:
                raise ValidationError(f"unknown extraction task_id: {task_id}")
            if task_id in seen_tasks:
                raise ValidationError(f"duplicate extraction task_id: {task_id}")
            seen_tasks.add(task_id)
            domain = _non_empty_string(output.get("domain"), f"{task_id}.domain")
            if domain == task.get("domain_name"):
                domain = task["domain"]
            if domain != task["domain"]:
                raise ValidationError(
                    f"domain mismatch for {task_id}: expected {task['domain']}, actual {domain}"
                )
            diagnostics = output.get("diagnostics")
            if isinstance(diagnostics, dict):
                task_diagnostics[task_id] = diagnostics
            error = output.get("error")
            if isinstance(error, str) and error.strip():
                if not allow_partial:
                    raise ValidationError(f"{task_id} extraction failed: {error.strip()}")
                fact_gaps.append(_task_gap(task, error.strip()))
                continue
            try:
                domain_facts = _normalize_fact_object(
                    _object_value(output.get("facts"), f"{task_id}.facts"),
                    f"{task_id}.facts",
                    warnings,
                    task_id=task_id,
                )
                domain_facts = _prune_unexpected_fact_paths(
                    domain_facts, task, task_id, warnings
                )
            except ValidationError as exc:
                if not allow_partial:
                    raise
                fact_gaps.append(_task_gap(task, str(exc)))
                continue
            for fact_path in _missing_task_fact_paths(domain_facts, task):
                fact_gaps.append(
                    {
                        "task_id": task_id,
                        "domain": domain,
                        "fact_path": fact_path,
                        "subcheck_ids": _fact_path_subcheck_ids(task, fact_path),
                        "reason": "required fact was not provided.",
                    }
                )
            try:
                _merge_fact_object(
                    facts,
                    domain_facts,
                    f"{task_id}.facts",
                    warnings,
                    task_id=task_id,
                )
                _merge_object(
                    signals,
                    _optional_object(output.get("signals"), f"{task_id}.signals"),
                    f"{task_id}.signals",
                    warnings,
                    task_id=task_id,
                )
                _merge_object(
                    extracted_fields,
                    _optional_object(
                        output.get("extracted_fields"), f"{task_id}.extracted_fields"
                    ),
                    f"{task_id}.extracted_fields",
                    warnings,
                    task_id=task_id,
                )
                evidence.extend(
                    normalize_evidence_list(
                        task_id,
                        output.get("evidence", []),
                        document_lookup,
                        warnings,
                        task,
                    )
                )
            except ValidationError as exc:
                if not allow_partial:
                    raise
                fact_gaps.append(_task_gap(task, str(exc)))
                continue
            completed_tasks.add(task_id)
            completed_domains.add(domain)

        for task in plan_tasks:
            if task["task_id"] not in seen_tasks:
                fact_gaps.append(_task_gap(task, "extraction output was not provided."))

        external_facts = normalize_external_facts(
            arguments.get("external_facts"), allow_partial=allow_partial
        )
        for source_name, source in external_facts.items():
            if isinstance(source, dict) and source.get("status") == "invalid":
                warnings.append(
                    {
                        "type": "invalid_external_fact_source",
                        "source": source_name,
                        "message": source.get("message"),
                    }
                )
        score_ready = not fact_gaps and not _blocking_warnings(warnings)
        failure_type_counts = _failure_type_counts(task_diagnostics)
        plan_diagnostics = {
            "planner_mode": fact_plan.get("planner_mode"),
            "context_summary": fact_plan.get("context_summary", {}),
            "stable_context_sha256": fact_plan.get("stable_context_sha256"),
            "model_tier_counts": fact_plan.get("model_tier_counts", {}),
        }
        payload = {
            "schema_version": "2.0",
            "contract_id": fact_plan["contract_id"],
            "spec_name": fact_plan["spec_name"],
            "assembly_status": "READY" if score_ready else "PARTIAL",
            "score_ready": score_ready,
            "fact_plan_path": str(fact_plan_path),
            "manifest_path": str(manifest_path),
            "contract_context": _optional_object(
                arguments.get("contract_context"), "contract_context"
            ),
            "facts": facts,
            "subcheck_inputs": _subcheck_inputs(fact_plan, facts),
            "external_facts": external_facts,
            "signals": signals,
            "extracted_fields": extracted_fields,
            "evidence": evidence,
            "warnings": warnings,
            "fact_gaps": fact_gaps,
            "task_diagnostics": task_diagnostics,
            "diagnostics": {
                "planner": plan_diagnostics,
                "tasks": task_diagnostics,
                "failure_type_counts": failure_type_counts,
            },
            "summary": {
                "domain_count": len({task["domain"] for task in plan_tasks}),
                "task_count": len(task_by_id),
                "fact_path_count": len(
                    {
                        fact_path
                        for task in plan_tasks
                        for fact_path in task.get("fact_paths", [])
                    }
                ),
                "completed_domain_count": len(completed_domains),
                "completed_task_count": len(completed_tasks),
                "fact_gap_count": len(fact_gaps),
                "warning_count": len(warnings),
                "evidence_count": len(evidence),
                "retry_count": sum(
                    value.get("retry_count", 0)
                    for value in task_diagnostics.values()
                    if isinstance(value, dict) and isinstance(value.get("retry_count", 0), int)
                ),
                "failed_task_count": len({gap.get("task_id") for gap in fact_gaps}),
                "failure_type_counts": failure_type_counts,
                "context_fallback_count": _context_fallback_count(plan_diagnostics),
            },
        }
        facts_path = _write_json(self._workspace, payload)
        return {
            "review_facts_path": str(facts_path),
            "summary": payload["summary"],
            "fact_gaps": fact_gaps,
            "warnings": warnings,
            "score_ready": score_ready,
            "assembly_status": payload["assembly_status"],
        }


def _plan_tasks(fact_plan: dict[str, Any]) -> list[dict[str, Any]]:
    tasks = fact_plan.get("tasks")
    if not isinstance(tasks, list):
        raise ValidationError("fact_plan.tasks must be an array.")
    seen_task_ids: set[str] = set()
    fact_path_owners: dict[str, str] = {}
    for index, task in enumerate(tasks):
        if not isinstance(task, dict):
            raise ValidationError(f"fact_plan.tasks[{index}] must be an object.")
        task_id = _non_empty_string(
            task.get("task_id"), f"fact_plan.tasks[{index}].task_id"
        )
        if task_id in seen_task_ids:
            raise ValidationError(f"duplicate extraction task_id in fact plan: {task_id}")
        seen_task_ids.add(task_id)
        _non_empty_string(task.get("domain"), f"{task_id}.domain")
        fact_paths = task.get("fact_paths")
        if not isinstance(fact_paths, list) or any(
            not isinstance(path, str) or not path.strip() for path in fact_paths
        ):
            raise ValidationError(f"{task_id}.fact_paths must be an array of strings.")
        if len(set(fact_paths)) != len(fact_paths):
            raise ValidationError(f"{task_id}.fact_paths contains duplicate paths.")
        mapping = task.get("fact_path_subcheck_ids")
        if not isinstance(mapping, dict):
            raise ValidationError(f"{task_id}.fact_path_subcheck_ids must be an object.")
        for fact_path in fact_paths:
            previous_owner = fact_path_owners.get(fact_path)
            if previous_owner is not None and previous_owner != task_id:
                raise ValidationError(
                    f"fact_path {fact_path} has multiple task owners: "
                    f"{previous_owner}, {task_id}"
                )
            fact_path_owners[fact_path] = task_id
            subcheck_ids = mapping.get(fact_path)
            if not isinstance(subcheck_ids, list) or any(
                not isinstance(subcheck_id, str) or not subcheck_id.strip()
                for subcheck_id in subcheck_ids
            ):
                raise ValidationError(
                    f"{task_id}.fact_path_subcheck_ids[{fact_path}] must be an array of strings."
                )
    declared_owners = fact_plan.get("fact_path_owners")
    if declared_owners is not None and declared_owners != fact_path_owners:
        raise ValidationError("fact_plan.fact_path_owners does not match task ownership.")
    return tasks


def _task_gap(task: dict[str, Any], reason: str) -> dict[str, Any]:
    return {
        "task_id": task["task_id"],
        "domain": task["domain"],
        "fact_paths": list(task.get("fact_paths", [])),
        "subcheck_ids": list(task.get("subcheck_ids", [])),
        "reason": reason,
    }


def _failure_type_counts(task_diagnostics: dict[str, Any]) -> dict[str, int]:
    counts: dict[str, int] = {}
    for diagnostics in task_diagnostics.values():
        if not isinstance(diagnostics, dict):
            continue
        failure_type = diagnostics.get("failure_type")
        if not isinstance(failure_type, str) or not failure_type:
            continue
        counts[failure_type] = counts.get(failure_type, 0) + 1
    return counts


def _context_fallback_count(plan_diagnostics: dict[str, Any]) -> int:
    context_summary = plan_diagnostics.get("context_summary")
    if not isinstance(context_summary, dict):
        return 0
    count = context_summary.get("fallback_count")
    return count if isinstance(count, int) else 0


def _normalize_outputs(value: Any) -> list[dict[str, Any]]:
    if not isinstance(value, list):
        raise ValidationError("extraction_outputs must be an array.")
    outputs: list[dict[str, Any]] = []
    for index, item in enumerate(value):
        if not isinstance(item, dict):
            raise ValidationError(f"extraction_outputs[{index}] must be an object.")
        item = unwrap_llm_result_item(item, f"extraction_outputs[{index}]")
        outputs.extend(_normalize_output_item(item, f"extraction_outputs[{index}]"))
    return outputs


def _normalize_output_item(item: Any, name: str) -> list[dict[str, Any]]:
    if isinstance(item, dict):
        return [item]
    if isinstance(item, list):
        return _merge_output_fragments(item, name)
    raise ValidationError(f"{name} must resolve to an object.")


def _merge_output_fragments(items: list[Any], name: str) -> list[dict[str, Any]]:
    outputs: list[dict[str, Any]] = []
    current: dict[str, Any] | None = None

    for fragment_index, fragment in enumerate(items):
        fragment_name = f"{name}[{fragment_index}]"
        if not isinstance(fragment, dict):
            raise ValidationError(f"{fragment_name} must be an object.")
        if "task_id" in fragment:
            if current is not None:
                outputs.append(current)
            current = dict(fragment)
            continue
        if current is None:
            raise ValidationError(f"{fragment_name} is missing task_id.")
        _merge_extraction_fragment(current, fragment, fragment_name)

    if current is not None:
        outputs.append(current)
    if not outputs:
        raise ValidationError(f"{name} must resolve to an object.")
    return outputs


def _merge_extraction_fragment(target: dict[str, Any], fragment: dict[str, Any], name: str) -> None:
    for key, value in fragment.items():
        if key in target:
            raise ValidationError(f"duplicate key in {name}: {key}")
        target[key] = value


def _reject_forbidden_review_fields(output: dict[str, Any]) -> None:
    forbidden = {
        "score",
        "status",
        "risk_level",
        "conclusion",
        "reason",
        "item_results",
        "subcheck_results",
    } & set(output)
    if forbidden:
        raise ValidationError(
            f"extraction output contains forbidden review fields: {sorted(forbidden)}"
        )


def _blocking_warnings(warnings: list[dict[str, Any]]) -> list[dict[str, Any]]:
    return [
        warning
        for warning in warnings
        if not isinstance(warning, dict)
        or warning.get("type") not in NON_BLOCKING_WARNING_TYPES
    ]


def _merge_object(
    target: dict[str, Any],
    source: dict[str, Any],
    name: str,
    warnings: list[dict[str, Any]] | None = None,
    task_id: str | None = None,
) -> None:
    for key, value in source.items():
        if key in target:
            message = f"duplicate key in {name}: {key}"
            if warnings is None:
                raise ValidationError(message)
            warnings.append(
                {
                    "type": "recoverable_duplicate_key",
                    "task_id": task_id,
                    "key": key,
                    "path": name,
                    "message": message + "; kept the first value.",
                }
            )
            continue
        target[key] = value


def _normalize_fact_object(
    source: dict[str, Any],
    name: str,
    warnings: list[dict[str, Any]] | None = None,
    task_id: str | None = None,
) -> dict[str, Any]:
    normalized: dict[str, Any] = {}
    for key, value in source.items():
        if not isinstance(key, str) or not key.strip():
            raise ValidationError(f"{name} contains an invalid fact key.")
        _set_fact_path(
            normalized,
            key.strip(),
            value,
            name,
            warnings=warnings,
            task_id=task_id,
        )
    return normalized


def _prune_unexpected_fact_paths(
    facts: dict[str, Any],
    task: dict[str, Any],
    task_id: str,
    warnings: list[dict[str, Any]],
) -> dict[str, Any]:
    allowed = task.get("fact_paths")
    if not isinstance(allowed, list):
        return facts
    allowed_paths = {item for item in allowed if isinstance(item, str)}
    actual_paths = set(_flatten_fact_paths(facts))
    unexpected = sorted(actual_paths - allowed_paths)
    if not unexpected:
        return facts
    warnings.append(
        {
            "type": "recoverable_unexpected_fact_path",
            "task_id": task_id,
            "fact_paths": unexpected,
            "message": (
                f"{task_id}.facts dropped unrequested paths {unexpected}; "
                "kept only fact_plan paths."
            ),
        }
    )
    return _remove_fact_paths(facts, set(unexpected))


def _missing_task_fact_paths(facts: dict[str, Any], task: dict[str, Any]) -> list[str]:
    allowed = task.get("fact_paths")
    if not isinstance(allowed, list):
        return []
    actual_paths = set(_flatten_fact_paths(facts))
    nullable_paths = {
        path
        for path in task.get("nullable_fact_paths", [])
        if isinstance(path, str)
    }
    return sorted(
        {
            path
            for path in allowed
            if isinstance(path, str)
            and (
                path not in actual_paths
                or (path not in nullable_paths and _get_fact_path(facts, path) is None)
            )
        }
    )


def _fact_path_subcheck_ids(task: dict[str, Any], fact_path: str) -> list[str]:
    mapping = task.get("fact_path_subcheck_ids")
    if isinstance(mapping, dict):
        subcheck_ids = mapping.get(fact_path)
        if isinstance(subcheck_ids, list):
            return [item for item in subcheck_ids if isinstance(item, str)]
    fallback = task.get("subcheck_ids")
    if not isinstance(fallback, list):
        return []
    return [item for item in fallback if isinstance(item, str)]


def _get_fact_path(facts: dict[str, Any], fact_path: str) -> Any:
    current: Any = facts
    for part in fact_path.split("."):
        if not isinstance(current, dict) or part not in current:
            return None
        current = current[part]
    return current


def _flatten_fact_paths(payload: dict[str, Any], prefix: str = "") -> list[str]:
    paths: list[str] = []
    for key, value in payload.items():
        path = f"{prefix}.{key}" if prefix else key
        if isinstance(value, dict):
            paths.extend(_flatten_fact_paths(value, path))
        else:
            paths.append(path)
    return paths


def _set_fact_path(
    target: dict[str, Any],
    path: str,
    value: Any,
    name: str,
    warnings: list[dict[str, Any]] | None = None,
    task_id: str | None = None,
) -> None:
    current = target
    parts = path.split(".")
    if any(not part for part in parts):
        raise ValidationError(f"{name} contains an invalid fact path: {path}")
    for part in parts[:-1]:
        existing = current.get(part)
        if existing is None:
            existing = {}
            current[part] = existing
        if not isinstance(existing, dict):
            message = f"conflicting fact path in {name}: {path}"
            if warnings is None:
                raise ValidationError(message)
            warnings.append(
                {
                    "type": "recoverable_conflicting_fact_path",
                    "task_id": task_id,
                    "fact_path": path,
                    "message": message + "; kept the existing value.",
                }
            )
            return
        current = existing
    leaf = parts[-1]
    if leaf in current:
        message = f"duplicate fact path in {name}: {path}"
        if warnings is None:
            raise ValidationError(message)
        # Identical re-write is a no-op; differing values keep the first.
        if current[leaf] == value:
            warnings.append(
                {
                    "type": "recoverable_duplicate_fact_path",
                    "task_id": task_id,
                    "fact_path": path,
                    "message": message + "; identical values, ignored the duplicate.",
                }
            )
        else:
            warnings.append(
                {
                    "type": "recoverable_duplicate_fact_path",
                    "task_id": task_id,
                    "fact_path": path,
                    "message": message + "; kept the first value.",
                }
            )
        return
    current[leaf] = value


def _merge_fact_object(
    target: dict[str, Any],
    source: dict[str, Any],
    name: str,
    warnings: list[dict[str, Any]] | None = None,
    task_id: str | None = None,
) -> None:
    for key, value in source.items():
        if key not in target:
            target[key] = value
            continue
        existing = target[key]
        if isinstance(existing, dict) and isinstance(value, dict):
            _merge_fact_object(
                existing, value, f"{name}.{key}", warnings=warnings, task_id=task_id
            )
            continue
        message = f"duplicate fact path in {name}: {key}"
        if warnings is None:
            raise ValidationError(message)
        if existing == value:
            warnings.append(
                {
                    "type": "recoverable_duplicate_fact_path",
                    "task_id": task_id,
                    "fact_path": f"{name}.{key}" if name else key,
                    "message": message + "; identical values, ignored the duplicate.",
                }
            )
        else:
            warnings.append(
                {
                    "type": "recoverable_duplicate_fact_path",
                    "task_id": task_id,
                    "fact_path": f"{name}.{key}" if name else key,
                    "message": message + "; kept the first value.",
                }
            )


def _remove_fact_paths(facts: dict[str, Any], paths: set[str]) -> dict[str, Any]:
    if not paths:
        return facts
    clone = json.loads(json.dumps(facts))
    for path in paths:
        _delete_fact_path(clone, path)
    return clone


def _delete_fact_path(target: dict[str, Any], path: str) -> None:
    parts = path.split(".")
    if not parts or any(not part for part in parts):
        return
    stack: list[tuple[dict[str, Any], str]] = []
    current: Any = target
    for part in parts[:-1]:
        if not isinstance(current, dict) or part not in current:
            return
        stack.append((current, part))
        current = current[part]
    if not isinstance(current, dict):
        return
    current.pop(parts[-1], None)
    # Drop empty parents created only as containers.
    for parent, key in reversed(stack):
        child = parent.get(key)
        if isinstance(child, dict) and not child:
            parent.pop(key, None)
        else:
            break


def _object_value(value: Any, name: str) -> dict[str, Any]:
    if not isinstance(value, dict):
        raise ValidationError(f"{name} must be an object.")
    return value


def _optional_object(value: Any, name: str) -> dict[str, Any]:
    if value is None:
        return {}
    return _object_value(value, name)


def _subcheck_inputs(fact_plan: dict[str, Any], facts: dict[str, Any]) -> list[dict[str, Any]]:
    inputs = []
    for task in _plan_tasks(fact_plan):
        for subcheck_id in task.get("subcheck_ids", []):
            inputs.append(
                {
                    "task_id": task["task_id"],
                    "domain": task["domain"],
                    "subcheck_id": subcheck_id,
                    "facts_available": bool(facts),
                }
            )
    return inputs


def _write_json(workspace: Path, payload: dict[str, Any]) -> Path:
    output_dir = workspace / "contract-review-mcp" / REVIEW_FACTS_DIR / f"job_{uuid4().hex}"
    output_dir.mkdir(parents=True, exist_ok=False)
    output_path = output_dir / "review-facts.json"
    try:
        atomic_write_json(output_path, payload)
    except Exception:
        output_dir.rmdir()
        raise
    return output_path


def _load_json_object(path: Path, name: str) -> dict[str, Any]:
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except json.JSONDecodeError as exc:
        raise ValidationError(f"{name} must contain valid JSON: {path}") from exc
    if not isinstance(payload, dict):
        raise ValidationError(f"{name} must contain a JSON object.")
    return payload


def _non_empty_string(value: Any, name: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ValidationError(f"{name} must be a non-empty string.")
    return value.strip()

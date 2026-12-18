from __future__ import annotations

import json
from collections import Counter
from pathlib import Path
from typing import Any

from contract_mcp.errors import ValidationError
from contract_mcp.review_context_estimator import (
    input_budget_tokens,
    normalize_planning_options,
)
from contract_mcp.review_context_router import (
    build_document_inventory,
    route_task_context,
)
from contract_mcp.review_extraction_planner import (
    plan_extraction_tasks,
    refresh_task_size_estimation,
    task_subchecks,
)
from contract_mcp.review_spec import validate_review_spec


PLANNER_MODES = ("domain_v1", "budget_v2")


def load_json_object(path: Path, label: str) -> dict[str, Any]:
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise ValidationError(f"cannot load {label}: {path}") from exc
    if not isinstance(payload, dict):
        raise ValidationError(f"{label} must contain a JSON object.")
    return payload


def build_planner_snapshot(
    manifest: dict[str, Any],
    spec: dict[str, Any],
    planner_mode: str,
    planning_options: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Run planning and routing without writing files or invoking an LLM."""
    validate_review_spec(spec)
    _validate_manifest(manifest)
    options = normalize_planning_options(planning_options)
    tasks, metadata = plan_extraction_tasks(
        manifest, spec, options, planner_mode
    )
    subchecks_by_task = {
        task["task_id"]: task_subchecks(spec, task) for task in tasks
    }
    inventory = build_document_inventory(manifest, tasks, subchecks_by_task)
    snapshots = []
    for task in tasks:
        documents, diagnostics = route_task_context(
            manifest,
            task,
            subchecks_by_task[task["task_id"]],
            inventory,
            task.get("context_strategy", "full_document"),
            options["max_adjacent_blocks"],
        )
        task["context_strategy"] = diagnostics["strategy"]
        task["context_diagnostics"] = diagnostics
        refresh_task_size_estimation(
            manifest,
            spec,
            task,
            options,
            documents,
            inventory
            if diagnostics["strategy"] in {"global_inventory", "cross_document_fields"}
            else None,
        )
        snapshots.append(_task_snapshot(task, documents, options))

    owners = {
        fact_path: task["task_id"]
        for task in snapshots
        for fact_path in task["fact_paths"]
    }
    estimated_inputs = [task["estimated_input_tokens"] for task in snapshots]
    estimated_outputs = [task["estimated_output_tokens"] for task in snapshots]
    return {
        "snapshot_schema_version": "1.0",
        "planner_mode": planner_mode,
        "contract_id": manifest.get("contract_id"),
        "spec_name": spec.get("spec_name"),
        "stable_context_sha256": metadata["stable_context_sha256"],
        "planning_options": options,
        "fact_path_owners": owners,
        "tasks": snapshots,
        "summary": {
            "domain_count": len({task["domain"] for task in snapshots}),
            "task_count": len(snapshots),
            "fact_path_count": len(owners),
            "subcheck_count": len(
                {item for task in snapshots for item in task["subcheck_ids"]}
            ),
            "total_estimated_input_tokens": sum(estimated_inputs),
            "largest_estimated_input_tokens": max(estimated_inputs, default=0),
            "total_estimated_output_tokens": sum(estimated_outputs),
            "full_document_task_count": sum(
                task["context_strategy"] == "full_document" for task in snapshots
            ),
            "fallback_count": sum(task["context_fallback"] is not None for task in snapshots),
            "budget_violation_count": sum(
                bool(task["budget_violations"]) for task in snapshots
            ),
            "model_tier_counts": dict(Counter(task["model_tier"] for task in snapshots)),
            "input_budget_tokens": input_budget_tokens(options),
        },
    }


def compare_planner_snapshots(
    baseline: dict[str, Any], candidate: dict[str, Any]
) -> dict[str, Any]:
    _validate_comparable(baseline, candidate)
    baseline_owners = baseline["fact_path_owners"]
    candidate_owners = candidate["fact_path_owners"]
    fact_paths = sorted(set(baseline_owners) | set(candidate_owners))
    ownership_changes = []
    for fact_path in fact_paths:
        old_owner = baseline_owners.get(fact_path)
        new_owner = candidate_owners.get(fact_path)
        if old_owner == new_owner:
            change = "UNCHANGED"
        elif old_owner is None:
            change = "ADDED"
        elif new_owner is None:
            change = "REMOVED"
        else:
            change = "OWNER_CHANGED"
        ownership_changes.append(
            {
                "fact_path": fact_path,
                "baseline_owner": old_owner,
                "candidate_owner": new_owner,
                "change": change,
            }
        )

    baseline_domains = _domain_summary(baseline["tasks"])
    candidate_domains = _domain_summary(candidate["tasks"])
    domains = sorted(set(baseline_domains) | set(candidate_domains))
    return {
        "comparison_schema_version": "1.0",
        "baseline_mode": baseline["planner_mode"],
        "candidate_mode": candidate["planner_mode"],
        "contract_id": baseline.get("contract_id"),
        "spec_name": baseline.get("spec_name"),
        "summary_delta": _summary_delta(baseline["summary"], candidate["summary"]),
        "coverage": {
            "removed_fact_paths": [
                item["fact_path"] for item in ownership_changes if item["change"] == "REMOVED"
            ],
            "added_fact_paths": [
                item["fact_path"] for item in ownership_changes if item["change"] == "ADDED"
            ],
            "owner_changed_count": sum(
                item["change"] == "OWNER_CHANGED" for item in ownership_changes
            ),
        },
        "fact_path_ownership": ownership_changes,
        "domains": [
            {
                "domain": domain,
                "baseline": baseline_domains.get(domain, _empty_domain_summary()),
                "candidate": candidate_domains.get(domain, _empty_domain_summary()),
            }
            for domain in domains
        ],
    }


def render_comparison_markdown(comparison: dict[str, Any]) -> str:
    delta = comparison["summary_delta"]
    coverage = comparison["coverage"]
    lines = [
        "# Planner Dry-run Comparison",
        "",
        f"- Baseline: `{comparison['baseline_mode']}`",
        f"- Candidate: `{comparison['candidate_mode']}`",
        f"- Contract: `{comparison.get('contract_id')}`",
        f"- Spec: `{comparison.get('spec_name')}`",
        f"- Removed fact paths: {len(coverage['removed_fact_paths'])}",
        f"- Added fact paths: {len(coverage['added_fact_paths'])}",
        f"- Owner changes: {coverage['owner_changed_count']}",
        "",
        "## Summary",
        "",
        "| Metric | Baseline | Candidate | Delta |",
        "|---|---:|---:|---:|",
    ]
    for name, values in delta.items():
        lines.append(
            f"| `{name}` | {values['baseline']} | {values['candidate']} | {values['delta']:+} |"
        )
    lines.extend(["", "## Domains", "", "| Domain | Tasks | Input tokens | Blocks |", "|---|---:|---:|---:|"])
    for item in comparison["domains"]:
        old = item["baseline"]
        new = item["candidate"]
        lines.append(
            f"| `{item['domain']}` | {old['task_count']} → {new['task_count']} | "
            f"{old['estimated_input_tokens']} → {new['estimated_input_tokens']} | "
            f"{old['block_count']} → {new['block_count']} |"
        )
    if coverage["removed_fact_paths"]:
        lines.extend(["", "## Removed Fact Paths", ""])
        lines.extend(f"- `{path}`" for path in coverage["removed_fact_paths"])
    return "\n".join(lines) + "\n"


def _task_snapshot(
    task: dict[str, Any],
    documents: list[dict[str, Any]],
    options: dict[str, Any],
) -> dict[str, Any]:
    selected_blocks = {
        document["document_id"]: [block["block_id"] for block in document["blocks"]]
        for document in documents
    }
    diagnostics = task.get("context_diagnostics", {})
    violations = []
    if len(task["fact_paths"]) > options["max_fact_paths_per_task"]:
        violations.append("max_fact_paths_per_task")
    if len(task["subcheck_ids"]) > options["max_subchecks_per_task"]:
        violations.append("max_subchecks_per_task")
    if task["estimated_input_tokens"] > input_budget_tokens(options):
        violations.append("input_budget_tokens")
    if task["estimated_output_tokens"] > options["reserved_output_tokens"]:
        violations.append("reserved_output_tokens")
    return {
        "task_id": task["task_id"],
        "domain": task["domain"],
        "group_ids": list(task.get("group_ids", [])),
        "fact_paths": list(task.get("fact_paths", [])),
        "subcheck_ids": list(task.get("subcheck_ids", [])),
        "fact_path_subcheck_ids": task.get("fact_path_subcheck_ids", {}),
        "context_strategy": task.get("context_strategy", "full_document"),
        "context_fallback": diagnostics.get("fallback"),
        "selected_blocks": selected_blocks,
        "document_count": len(documents),
        "block_count": sum(len(items) for items in selected_blocks.values()),
        "model_tier": task.get("model_tier", "default"),
        "estimated_input_tokens": task["estimated_input_tokens"],
        "estimated_output_tokens": task["estimated_output_tokens"],
        "budget_violations": violations,
    }


def _summary_delta(
    baseline: dict[str, Any], candidate: dict[str, Any]
) -> dict[str, dict[str, int]]:
    fields = (
        "task_count",
        "fact_path_count",
        "subcheck_count",
        "total_estimated_input_tokens",
        "largest_estimated_input_tokens",
        "total_estimated_output_tokens",
        "full_document_task_count",
        "fallback_count",
        "budget_violation_count",
    )
    return {
        field: {
            "baseline": int(baseline[field]),
            "candidate": int(candidate[field]),
            "delta": int(candidate[field]) - int(baseline[field]),
        }
        for field in fields
    }


def _domain_summary(tasks: list[dict[str, Any]]) -> dict[str, dict[str, int]]:
    summaries: dict[str, dict[str, int]] = {}
    for task in tasks:
        summary = summaries.setdefault(task["domain"], _empty_domain_summary())
        summary["task_count"] += 1
        summary["fact_path_count"] += len(task["fact_paths"])
        summary["subcheck_count"] += len(task["subcheck_ids"])
        summary["estimated_input_tokens"] += task["estimated_input_tokens"]
        summary["estimated_output_tokens"] += task["estimated_output_tokens"]
        summary["block_count"] += task["block_count"]
    return summaries


def _empty_domain_summary() -> dict[str, int]:
    return {
        "task_count": 0,
        "fact_path_count": 0,
        "subcheck_count": 0,
        "estimated_input_tokens": 0,
        "estimated_output_tokens": 0,
        "block_count": 0,
    }


def _validate_manifest(manifest: dict[str, Any]) -> None:
    if not isinstance(manifest.get("contract_id"), str):
        raise ValidationError("manifest.contract_id must be a string.")
    documents = manifest.get("documents")
    if not isinstance(documents, list) or not documents:
        raise ValidationError("manifest.documents must be a non-empty array.")


def _validate_comparable(
    baseline: dict[str, Any], candidate: dict[str, Any]
) -> None:
    for field in ("contract_id", "spec_name", "stable_context_sha256"):
        if baseline.get(field) != candidate.get(field):
            raise ValidationError(f"planner snapshots have different {field} values.")

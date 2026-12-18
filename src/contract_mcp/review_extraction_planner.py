from __future__ import annotations

import json
import hashlib
import os
from collections import OrderedDict
from typing import Any

from contract_mcp.errors import ValidationError
from contract_mcp.review_context_estimator import (
    build_size_estimation,
    input_budget_tokens,
    normalize_planning_options,
)
from contract_mcp.review_extraction_domains import REVIEW_EXTRACTION_DOMAINS
from contract_mcp.review_spec import (
    iter_spec_subchecks,
    subcheck_extraction_fact_paths,
    subcheck_nullable_fact_paths,
)


PLANNER_MODE_ENV = "CONTRACT_REVIEW_EXTRACTION_PLANNER"
CONTEXT_STRATEGY_ENV = "CONTRACT_REVIEW_CONTEXT_STRATEGY"
SUPPORTED_PLANNER_MODES = {"domain_v1", "budget_v2"}
DEFAULT_PLANNER_MODE = "budget_v2"


def resolve_planner_mode(value: Any = None) -> str:
    mode = value or os.getenv(PLANNER_MODE_ENV, DEFAULT_PLANNER_MODE)
    if mode not in SUPPORTED_PLANNER_MODES:
        raise ValidationError(
            f"planner_mode must be one of {sorted(SUPPORTED_PLANNER_MODES)}."
        )
    return mode


def plan_extraction_tasks(
    manifest: dict[str, Any],
    spec: dict[str, Any],
    planning_options: Any = None,
    planner_mode: Any = None,
) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    options = normalize_planning_options(planning_options)
    if not isinstance(planning_options, dict) or "context_strategy" not in planning_options:
        environment_strategy = os.getenv(CONTEXT_STRATEGY_ENV, "").strip()
        if environment_strategy:
            options["context_strategy"] = normalize_planning_options(
                {"context_strategy": environment_strategy}
            )["context_strategy"]
    mode = resolve_planner_mode(planner_mode)
    if mode == "domain_v1":
        tasks = _plan_domain_v1_tasks(spec, options.get("context_strategy", "full_document"))
    else:
        tasks = _plan_budget_v2_tasks(manifest, spec, options)
    _add_nullable_fact_paths(tasks, spec)
    _validate_task_fact_path_owners(tasks)
    fact_path_owners = {
        fact_path: task["task_id"]
        for task in tasks
        for fact_path in task.get("fact_paths", [])
    }
    metadata = {
        "planner_mode": mode,
        "planning_options": options,
        "fact_path_owners": fact_path_owners,
        "fact_path_count": len(fact_path_owners),
        "domain_count": len({task["domain"] for task in tasks}),
        "task_count": len(tasks),
        "stable_context_sha256": stable_context_digest(manifest),
        "model_tier_counts": _model_tier_counts(tasks),
    }
    if mode == "budget_v2":
        metadata["input_budget_tokens"] = input_budget_tokens(options)
        metadata["size_estimation_method"] = "utf8_weighted_estimate"
    return tasks, metadata


def _add_nullable_fact_paths(tasks: list[dict[str, Any]], spec: dict[str, Any]) -> None:
    nullable_by_subcheck = {
        subcheck["subcheck_id"]: subcheck_nullable_fact_paths(subcheck)
        for _module, _item, subcheck in iter_spec_subchecks(spec)
    }
    for task in tasks:
        task_paths = set(task.get("fact_paths", []))
        task["nullable_fact_paths"] = [
            path
            for subcheck_id in task.get("subcheck_ids", [])
            for path in nullable_by_subcheck.get(subcheck_id, [])
            if path in task_paths
        ]


def build_extraction_payload(
    manifest: dict[str, Any],
    task: dict[str, Any],
    spec: dict[str, Any],
    documents: list[dict[str, Any]] | None = None,
    inventory: dict[str, Any] | None = None,
) -> dict[str, Any]:
    document_payload = documents if documents is not None else manifest["documents"]
    payload: dict[str, Any] = {
        "job": "extract_review_facts",
        "contract_id": manifest["contract_id"],
        "task_id": task["task_id"],
        "domain": task["domain"],
        "domain_name": task["domain_name"],
        "coverage": task["coverage"],
        "group_ids": task.get("group_ids", []),
        "context_strategy": task.get("context_strategy", "full_document"),
        "context_cache_key": stable_context_digest(manifest),
        "model_tier": task.get("model_tier", "default"),
        "max_evidence_items_per_fact": task.get("max_evidence_items_per_fact"),
        "review_spec": {
            "spec_name": spec["spec_name"],
            "spec_display_name": spec["spec_display_name"],
            "status": spec.get("status"),
            "subchecks": task_subchecks(spec, task),
            "facts_required": task["fact_paths"],
            "nullable_fact_paths": task.get("nullable_fact_paths", []),
            "fact_path_subcheck_ids": task["fact_path_subcheck_ids"],
        },
        "documents": [_review_document(document) for document in document_payload],
        "instruction": _extraction_instruction(task),
    }
    if inventory is not None:
        payload["document_inventory"] = inventory
    return payload


def task_subchecks(spec: dict[str, Any], task: dict[str, Any]) -> list[dict[str, Any]]:
    selected_ids = set(task.get("subcheck_ids", []))
    payload = []
    for module, item, subcheck in iter_spec_subchecks(spec):
        if subcheck["subcheck_id"] not in selected_ids:
            continue
        entry = {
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
        if (
            isinstance(subcheck.get("tiers"), list)
            and not isinstance(subcheck.get("deterministic_rule"), dict)
        ):
            entry["allowed_tiers"] = [
                tier["tier"]
                for tier in subcheck["tiers"]
                if isinstance(tier, dict) and isinstance(tier.get("tier"), str)
            ]
            entry["tier_guidance"] = [
                {"tier": tier["tier"], "when": tier["when"]}
                for tier in subcheck["tiers"]
                if isinstance(tier, dict)
                and isinstance(tier.get("tier"), str)
                and isinstance(tier.get("when"), str)
            ]
        if isinstance(subcheck.get("review_guidance"), dict):
            entry["review_guidance"] = subcheck["review_guidance"]
        if isinstance(subcheck.get("extraction_group"), str):
            entry["extraction_group"] = subcheck["extraction_group"]
        if isinstance(subcheck.get("deterministic_rule"), dict):
            entry["deterministic_rule"] = subcheck["deterministic_rule"]
        context_terms = subcheck.get("context_terms")
        if isinstance(context_terms, list) and context_terms:
            entry["context_terms"] = [
                term for term in context_terms if isinstance(term, str) and term.strip()
            ]
        payload.append(entry)
    return payload


def _plan_domain_v1_tasks(spec: dict[str, Any], context_strategy: str) -> list[dict[str, Any]]:
    tasks: list[dict[str, Any]] = []
    for domain in REVIEW_EXTRACTION_DOMAINS:
        subcheck_ids = _domain_subcheck_ids(spec, domain["domain"])
        fact_paths, mapping = _fact_paths_and_mapping(spec, subcheck_ids)
        if not fact_paths:
            continue
        tasks.append(
            {
                "task_id": f"extract_{domain['domain']}",
                "domain": domain["domain"],
                "domain_name": domain["domain_name"],
                "coverage": domain["coverage"],
                "subcheck_ids": subcheck_ids,
                "fact_paths": fact_paths,
                "fact_path_subcheck_ids": mapping,
                "context_strategy": context_strategy,
            }
        )
    return tasks


def _plan_budget_v2_tasks(
    manifest: dict[str, Any],
    spec: dict[str, Any],
    options: dict[str, Any],
) -> list[dict[str, Any]]:
    tasks: list[dict[str, Any]] = []
    for domain in REVIEW_EXTRACTION_DOMAINS:
        groups = _fact_groups(spec, domain["domain"])
        if not groups:
            continue
        current: list[dict[str, Any]] = []
        batch_index = 1
        for group in groups:
            candidate = current + [group]
            candidate_task = _make_budget_task(
                domain, candidate, batch_index, options.get("context_strategy", "full_document")
            )
            if current and _task_exceeds_budget(
                manifest, spec, candidate_task, options
            ):
                task = _make_budget_task(
                    domain, current, batch_index, options.get("context_strategy", "full_document")
                )
                _ensure_group_fits(manifest, spec, task, options)
                tasks.append(_add_size_estimation(manifest, spec, task, options))
                batch_index += 1
                current = [group]
                continue
            _ensure_group_fits(manifest, spec, candidate_task, options)
            current = candidate
        if current:
            task = _make_budget_task(
                domain, current, batch_index, options.get("context_strategy", "full_document")
            )
            _ensure_group_fits(manifest, spec, task, options)
            tasks.append(_add_size_estimation(manifest, spec, task, options))
    return tasks


def _fact_groups(spec: dict[str, Any], domain: str) -> list[dict[str, Any]]:
    records: list[dict[str, Any]] = []
    explicit_groups_by_path: dict[str, set[str]] = {}
    cross_clause_paths: set[str] = set()
    for module, item, subcheck in iter_spec_subchecks(spec):
        if subcheck.get("rule_type") == "external_data_compare":
            continue
        domains = subcheck.get("domains")
        if not isinstance(domains, list):
            continue
        if domain not in domains:
            continue
        explicit_group = subcheck.get("extraction_group")
        if not isinstance(explicit_group, str) and isinstance(
            subcheck.get("deterministic_rule"), dict
        ):
            explicit_group = f"deterministic:{subcheck['subcheck_id']}"
        if not isinstance(explicit_group, str) and subcheck.get(
            "fact_path_overrides"
        ):
            explicit_group = f"conditional:{subcheck['subcheck_id']}"
        for fact_path in subcheck_extraction_fact_paths(subcheck):
            if isinstance(explicit_group, str):
                explicit_groups_by_path.setdefault(fact_path, set()).add(explicit_group)
            if subcheck.get("rule_type") == "cross_clause_consistency":
                cross_clause_paths.add(fact_path)
            records.append(
                {
                    "module_id": module["module_id"],
                    "item_id": item["item_id"],
                    "subcheck_id": subcheck["subcheck_id"],
                    "fact_path": fact_path,
                    "explicit_group": explicit_group,
                }
            )

    conflicts = {
        path: sorted(groups)
        for path, groups in explicit_groups_by_path.items()
        if len(groups) > 1
    }
    if conflicts:
        raise ValidationError(
            "a fact_path cannot be declared by multiple FactGroups: "
            f"{conflicts}"
        )

    path_group = {
        path: next(iter(groups))
        if groups
        else "cross_clause_consistency"
        if path in cross_clause_paths
        else f"fact:{path}"
        for path, groups in explicit_groups_by_path.items()
    }
    for record in records:
        path_group.setdefault(
            record["fact_path"],
            "cross_clause_consistency"
            if record["fact_path"] in cross_clause_paths
            else f"fact:{record['fact_path']}",
        )

    groups: OrderedDict[str, dict[str, Any]] = OrderedDict()
    for record in records:
        group_id = path_group[record["fact_path"]]
        group = groups.setdefault(
            group_id,
            {
                "group_id": group_id,
                "fact_paths": [],
                "subcheck_ids": [],
                "fact_path_subcheck_ids": {},
            },
        )
        if record["fact_path"] not in group["fact_paths"]:
            group["fact_paths"].append(record["fact_path"])
        if record["subcheck_id"] not in group["subcheck_ids"]:
            group["subcheck_ids"].append(record["subcheck_id"])
        group["fact_path_subcheck_ids"].setdefault(record["fact_path"], []).append(
            record["subcheck_id"]
        )
    return list(groups.values())


def _make_budget_task(
    domain: dict[str, str],
    groups: list[dict[str, Any]],
    batch_index: int,
    context_strategy: str,
) -> dict[str, Any]:
    fact_paths = _ordered_unique(
        fact_path for group in groups for fact_path in group["fact_paths"]
    )
    subcheck_ids = _ordered_unique(
        subcheck_id for group in groups for subcheck_id in group["subcheck_ids"]
    )
    mapping = _mapping_for_groups(groups)
    return {
        "task_id": f"extract_{domain['domain']}_{batch_index:03d}",
        "domain": domain["domain"],
        "domain_name": domain["domain_name"],
        "coverage": domain["coverage"],
        "batch_index": batch_index,
        "group_ids": [group["group_id"] for group in groups],
        "fact_groups": [
            {
                "group_id": group["group_id"],
                "fact_paths": list(group["fact_paths"]),
                "subcheck_ids": list(group["subcheck_ids"]),
                "context_strategy": context_strategy,
                "fact_path_subcheck_ids": {
                    path: list(subcheck_ids)
                    for path, subcheck_ids in group["fact_path_subcheck_ids"].items()
                },
            }
            for group in groups
        ],
        "subcheck_ids": subcheck_ids,
        "fact_paths": fact_paths,
        "fact_path_subcheck_ids": mapping,
        "context_strategy": context_strategy,
    }


def _task_exceeds_budget(
    manifest: dict[str, Any],
    spec: dict[str, Any],
    task: dict[str, Any],
    options: dict[str, Any],
) -> bool:
    if len(task["fact_paths"]) > options["max_fact_paths_per_task"]:
        return True
    if len(task["subcheck_ids"]) > options["max_subchecks_per_task"]:
        return True
    estimation = _estimate_task(manifest, spec, task, options)
    return (
        estimation["estimated_input_tokens"] > input_budget_tokens(options)
        and options.get("context_strategy", "full_document") == "full_document"
    ) or estimation["estimated_output_tokens"] > options["reserved_output_tokens"]


def _ensure_group_fits(
    manifest: dict[str, Any],
    spec: dict[str, Any],
    task: dict[str, Any],
    options: dict[str, Any],
) -> None:
    if _task_exceeds_budget(manifest, spec, task, options):
        raise ValidationError(
            f"FactGroup cannot fit planning budget: domain={task['domain']}, "
            f"groups={task.get('group_ids')}, fact_paths={len(task['fact_paths'])}, "
            f"subchecks={len(task['subcheck_ids'])}."
        )


def _add_size_estimation(
    manifest: dict[str, Any],
    spec: dict[str, Any],
    task: dict[str, Any],
    options: dict[str, Any],
) -> dict[str, Any]:
    task["max_evidence_items_per_fact"] = options["max_evidence_items_per_fact"]
    task["model_tier"] = _task_model_tier(spec, task)
    task["size_estimation"] = _estimate_task(manifest, spec, task, options)
    task["estimated_input_tokens"] = task["size_estimation"]["estimated_input_tokens"]
    task["estimated_output_tokens"] = task["size_estimation"]["estimated_output_tokens"]
    return task


def _estimate_task(
    manifest: dict[str, Any],
    spec: dict[str, Any],
    task: dict[str, Any],
    options: dict[str, Any],
) -> dict[str, Any]:
    payload = build_extraction_payload(manifest, task, spec)
    return build_size_estimation(
        payload,
        len(task["fact_paths"]),
        len(task["subcheck_ids"]),
        options,
    )


def refresh_task_size_estimation(
    manifest: dict[str, Any],
    spec: dict[str, Any],
    task: dict[str, Any],
    options: dict[str, Any],
    documents: list[dict[str, Any]],
    inventory: dict[str, Any] | None = None,
) -> dict[str, Any]:
    task["model_tier"] = _task_model_tier(spec, task)
    payload = build_extraction_payload(manifest, task, spec, documents, inventory)
    estimation = build_size_estimation(
        payload,
        len(task["fact_paths"]),
        len(task["subcheck_ids"]),
        options,
    )
    task["size_estimation"] = estimation
    task["estimated_input_tokens"] = estimation["estimated_input_tokens"]
    task["estimated_output_tokens"] = estimation["estimated_output_tokens"]
    return estimation


def _domain_subcheck_ids(spec: dict[str, Any], domain: str) -> list[str]:
    return [
        subcheck["subcheck_id"]
        for _module, _item, subcheck in iter_spec_subchecks(spec)
        if subcheck.get("rule_type") != "external_data_compare"
        and bool(subcheck_extraction_fact_paths(subcheck))
        and isinstance(subcheck.get("domains"), list)
        and domain in subcheck["domains"]
    ]


def _fact_paths_and_mapping(
    spec: dict[str, Any], subcheck_ids: list[str]
) -> tuple[list[str], dict[str, list[str]]]:
    selected = set(subcheck_ids)
    fact_paths: list[str] = []
    mapping: dict[str, list[str]] = {}
    for _module, _item, subcheck in iter_spec_subchecks(spec):
        if subcheck["subcheck_id"] not in selected:
            continue
        for fact_path in subcheck_extraction_fact_paths(subcheck):
            if fact_path not in mapping:
                fact_paths.append(fact_path)
                mapping[fact_path] = []
            mapping[fact_path].append(subcheck["subcheck_id"])
    return fact_paths, mapping


def _mapping_for_groups(groups: list[dict[str, Any]]) -> dict[str, list[str]]:
    mapping: dict[str, list[str]] = {}
    for group in groups:
        for fact_path, subcheck_ids in group["fact_path_subcheck_ids"].items():
            mapping[fact_path] = list(subcheck_ids)
    return mapping


def _validate_task_fact_path_owners(tasks: list[dict[str, Any]]) -> None:
    owners: dict[str, str] = {}
    for task in tasks:
        for fact_path in task.get("fact_paths", []):
            previous = owners.get(fact_path)
            if previous is not None and previous != task["task_id"]:
                raise ValidationError(
                    f"fact_path {fact_path} has multiple task owners: {previous}, "
                    f"{task['task_id']}"
                )
            owners[fact_path] = task["task_id"]


def _task_model_tier(spec: dict[str, Any], task: dict[str, Any]) -> str:
    rules = {
        subcheck.get("rule_type")
        for subcheck in task_subchecks(spec, task)
        if isinstance(subcheck.get("rule_type"), str)
    }
    if rules & {"cross_clause_consistency", "semantic", "numeric_semantic"}:
        return "complex"
    if rules and rules <= {
        "missing_or_presence",
        "structured_format",
        "structured_semantic",
    }:
        return "simple"
    return "default"


def _model_tier_counts(tasks: list[dict[str, Any]]) -> dict[str, int]:
    counts: dict[str, int] = {}
    for task in tasks:
        tier = task.get("model_tier", "default")
        counts[tier] = counts.get(tier, 0) + 1
    return counts


def stable_context_digest(manifest: dict[str, Any]) -> str:
    common_documents = [
        {
            "document_id": document["document_id"],
            "content_sha256": document.get("content_sha256"),
            "blocks": [
                {
                    "block_id": block["block_id"],
                    "source_order": block["source_order"],
                    "type": block["type"],
                    "markdown": block["markdown"],
                }
                for block in document["blocks"]
            ],
        }
        for document in manifest["documents"]
    ]
    serialized = json.dumps(common_documents, ensure_ascii=False, separators=(",", ":"))
    return hashlib.sha256(serialized.encode("utf-8")).hexdigest()


def _ordered_unique(values: Any) -> list[Any]:
    result: list[Any] = []
    for value in values:
        if value not in result:
            result.append(value)
    return result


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


def _extraction_instruction(task: dict[str, Any]) -> str:
    evidence_limit = task.get("max_evidence_items_per_fact")
    evidence_limit_instruction = (
        f"Return at most {evidence_limit} evidence items for each fact_path. "
        if isinstance(evidence_limit, int)
        else ""
    )
    return (
        "Extract only the facts requested for this task across all documents. Return only strict JSON. "
        "The top-level JSON object must have exactly these fields: task_id, domain, facts, signals, "
        "extracted_fields, evidence. Copy task_id and domain character-for-character from the input: "
        f"task_id must be {json.dumps(task['task_id'])} and domain must be "
        f"{json.dumps(task['domain'])}. domain is an immutable machine identifier: never translate it, "
        "rewrite it, or replace it with domain_name. facts, signals, and extracted_fields must be JSON "
        "objects, never arrays, even when empty. Evidence must be an array of objects shaped as "
        "{fact_path, document_id, block_id, quote, subcheck_ids}. fact_path must be one of the requested "
        "facts and must be associated with review_spec.fact_path_subcheck_ids. subcheck_ids may contain "
        "only IDs from that fact path mapping; never return evidence without an unambiguous fact_path. "
        f"{evidence_limit_instruction}"
        "Each quote must be copied verbatim from its single referenced block. Do not return score, status, "
        "risk_level, conclusion, reason, item_results, subcheck_results, or any final review judgment. "
        "In facts, use only nested objects that realize each review_spec.facts_required path exactly once "
        "(example: path a.b.c becomes {\"a\":{\"b\":{\"c\": <value>}}}). Do not use dotted keys inside "
        "facts. Never emit the same path both as nested objects and as a dotted key. Never add an "
        "unrequested fact path. Do not invent facts from coverage, domain_name, document wording, or "
        "extracted_fields. When a subcheck has deterministic_rule or review_guidance that asks for raw "
        "structures (arrays, objects, numbers, booleans), emit exactly those shapes and never emit tier "
        "names or scores for those facts. Only when allowed_tiers is present and there is no "
        "deterministic_rule, the corresponding fact leaf must be exactly one allowed tier string. "
        "Apply review_guidance and tier_guidance when present; they define value normalization and are "
        "not permission to return scores. "
        "Do not summarize, rewrite, concatenate separate text spans, or use ellipses in quote."
    )

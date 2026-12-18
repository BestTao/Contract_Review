import json
import math
from pathlib import Path
from typing import Any
from uuid import uuid4

from contract_mcp.errors import ValidationError
from contract_mcp.atomic_io import atomic_write_json
from contract_mcp.project_paths import workspace_root
from contract_mcp.review_display import ReviewDisplayComposer
from contract_mcp.review_context import resolve_review_path
from contract_mcp.review_resolver import RuleResolver, SubCheckDecision
from contract_mcp.review_spec import DEFAULT_MODULE_RISK_THRESHOLDS
from contract_mcp.review_spec_store import ReviewSpecStore


REVIEW_RESULT_DIR = "review-result"


class ContractReviewScoringService:
    def __init__(
        self,
        workspace: Path | None = None,
        resolver: RuleResolver | None = None,
        spec_store: ReviewSpecStore | None = None,
    ) -> None:
        self._workspace = (workspace or workspace_root()).resolve()
        self._resolver = resolver or RuleResolver()
        self._spec_store = spec_store or ReviewSpecStore(self._workspace)

    def score(self, arguments: dict[str, Any]) -> dict[str, Any]:
        facts_path = resolve_review_path(
            arguments.get("review_facts_path"), self._workspace, "review_facts_path"
        )
        review_facts = _load_json_object(facts_path, "review facts")
        warnings = (
            review_facts.get("warnings")
            if isinstance(review_facts.get("warnings"), list)
            else []
        )
        spec_name = arguments.get("spec_name") or review_facts.get("spec_name")
        spec = self._spec_store.load(spec_name)
        if review_facts.get("spec_name") != spec["spec_name"]:
            raise ValidationError(
                f"review_facts spec_name mismatch: expected {spec['spec_name']}, "
                f"actual {review_facts.get('spec_name')}"
            )

        facts = _object_value(review_facts.get("facts", {}), "review_facts.facts")
        external_facts = _object_value(
            review_facts.get("external_facts", {}), "review_facts.external_facts"
        )
        evidence = review_facts.get("evidence") if isinstance(review_facts.get("evidence"), list) else []
        fact_gaps = review_facts.get("fact_gaps") if isinstance(review_facts.get("fact_gaps"), list) else []
        diagnostics = (
            review_facts.get("diagnostics")
            if isinstance(review_facts.get("diagnostics"), dict)
            else {}
        )

        scored_modules: dict[str, dict[str, Any]] = {}
        for module_spec in spec["modules"]:
            if module_spec["module_type"] != "scoring":
                continue
            scored_modules[module_spec["module_id"]] = self._score_module(
                module_spec,
                facts,
                external_facts,
                evidence,
                spec["module_risk_thresholds"],
            )
        modules = ReviewDisplayComposer(
            spec, scored_modules, external_facts
        ).compose_modules()
        all_items = [item for module in modules for item in module["items"]]
        vetoes = [veto for module in modules for veto in module["vetoes"]]
        uncertain_subchecks = [
            subcheck
            for module in modules
            for subcheck in module["uncertain_subchecks"]
        ]

        raw_score = round(
            sum(module["score"] for module in modules if module["module_type"] == "scoring"), 2
        )
        score = 0.0 if vetoes and spec["policies"]["veto_sets_total_score_to_zero"] else raw_score
        score_is_final = not uncertain_subchecks and not fact_gaps
        score_lower_bound = (
            score
            if score_is_final
            else _score_lower_bound(modules, spec, vetoes)
        )
        score_upper_bound = score
        result = {
            "schema_version": "3.1",
            "contract_id": _non_empty_string(review_facts.get("contract_id"), "contract_id"),
            "status": "SUCCESS" if score_is_final else "PARTIAL_SUCCESS",
            "score": score,
            "provisional_score": None if score_is_final else score,
            "score_lower_bound": score_lower_bound,
            "score_upper_bound": score_upper_bound,
            "raw_score_before_veto": raw_score,
            "max_score": float(spec["total_score"]),
            "score_is_final": score_is_final,
            "risk_level": _overall_risk_level(score, vetoes, score_is_final),
            "vetoes": vetoes,
            "uncertain_subchecks": uncertain_subchecks,
            "modules": modules,
            "items": all_items,
            "fact_gaps": fact_gaps,
            "warnings": warnings,
            "diagnostics": diagnostics,
            "summary": {
                "module_count": len(modules),
                "item_count": len(all_items),
                "subcheck_count": sum(len(item["subchecks"]) for item in all_items),
                "score_credit_count": sum(
                    len(module.get("score_credits", [])) for module in modules
                ),
                "veto_count": len(vetoes),
                "uncertain_count": len(uncertain_subchecks),
                "fact_gap_count": len(fact_gaps),
                "warning_count": len(warnings),
                "retry_count": _summary_int(review_facts, "retry_count"),
                "context_fallback_count": _summary_int(
                    review_facts, "context_fallback_count"
                ),
            },
            "review_facts_path": str(facts_path),
            "spec_name": spec["spec_name"],
            "spec_display_name": spec["spec_display_name"],
            "spec_applies_to": dict(spec["applies_to"]),
        }
        result_path = _write_result(self._workspace, result)
        return {
            "result_path": str(result_path),
            "status": result["status"],
            "score": score,
            "provisional_score": result["provisional_score"],
            "score_lower_bound": score_lower_bound,
            "score_upper_bound": score_upper_bound,
            "max_score": result["max_score"],
            "score_is_final": score_is_final,
            "risk_level": result["risk_level"],
            "summary": result["summary"],
        }

    def _score_module(
        self,
        module_spec: dict[str, Any],
        facts: dict[str, Any],
        external_facts: dict[str, Any],
        evidence: list[dict[str, Any]],
        module_risk_thresholds: list[dict[str, Any]] | None = None,
    ) -> dict[str, Any]:
        items = [
            score_item(item_spec, facts, external_facts, evidence, self._resolver)
            for item_spec in module_spec["items"]
        ]
        score_credits = [
            {
                "credit_id": credit["credit_id"],
                "score": float(credit["score"]),
                "reason": credit["reason"],
                "report_visibility": credit.get("report_visibility", "strategy_only"),
            }
            for credit in module_spec.get("score_credits", [])
        ]
        score = round(
            sum(item["score"] for item in items)
            + sum(credit["score"] for credit in score_credits),
            2,
        )
        vetoes = [
            {
                "item_id": item["item_id"],
                "item_name": item["item_name"],
                "subcheck_id": subcheck["subcheck_id"],
                "subcheck_name": subcheck["subcheck_name"],
                "reason": subcheck["hint"] or "一票否决项命中",
            }
            for item in items
            for subcheck in item["subchecks"]
            if subcheck["veto"]
        ]
        uncertain = [
            {
                "item_id": item["item_id"],
                "subcheck_id": subcheck["subcheck_id"],
                "subcheck_name": subcheck["subcheck_name"],
                "hint": subcheck["hint"],
            }
            for item in items
            for subcheck in item["subchecks"]
            if subcheck["status"] == "UNCERTAIN"
        ]
        return {
            "module_id": module_spec["module_id"],
            "module_name": module_spec["module_name"],
            "module_type": module_spec["module_type"],
            "score": score,
            "max_score": float(module_spec["max_score"]),
            "risk_level": _module_risk_level(
                score,
                float(module_spec["max_score"]),
                bool(vetoes),
                module_risk_thresholds
                or list(DEFAULT_MODULE_RISK_THRESHOLDS),
            ),
            "report_visibility": module_spec.get("report_visibility", "default"),
            "score_credits": score_credits,
            "report_groups": _report_groups(items),
            "items": items,
            "vetoes": vetoes,
            "uncertain_subchecks": uncertain,
        }


def score_item(
    item_spec: dict[str, Any],
    facts: dict[str, Any],
    external_facts: dict[str, Any],
    evidence: list[dict[str, Any]] | None = None,
    resolver: RuleResolver | None = None,
) -> dict[str, Any]:
    resolver = resolver or RuleResolver()
    max_score = float(item_spec["max_score"])
    total_deduct = 0.0
    veto_triggered = False
    scored_subchecks: list[dict[str, Any]] = []

    for subcheck_spec in item_spec["subchecks"]:
        if veto_triggered:
            break
        subcheck_evidence = [
            item
            for item in (evidence or [])
            if subcheck_spec["subcheck_id"] in item.get("subcheck_ids", [])
        ]
        decision = resolver.resolve(subcheck_spec, facts, external_facts, subcheck_evidence)
        scored = _scored_subcheck(subcheck_spec, decision)
        scored_subchecks.append(scored)
        if decision.status in {"UNCERTAIN", "SKIP"}:
            continue
        if decision.veto:
            veto_triggered = True
            total_deduct = max_score
            break
        total_deduct += decision.deduct

    if not veto_triggered:
        total_deduct = min(total_deduct, max_score)
    score = 0.0 if veto_triggered else max(0.0, max_score - total_deduct)
    rounded_score = round(score, 2)
    return {
        "item_id": item_spec["item_id"],
        "item_name": item_spec["item_name"],
        "aggregation": item_spec["aggregation"],
        "report_group": item_spec.get("report_group"),
        "report_group_name": item_spec.get("report_group_name"),
        "score": rounded_score,
        "earned_score": rounded_score,
        "max_score": max_score,
        "deducted_score": round(max_score - score, 2),
        "veto": veto_triggered,
        "subchecks": scored_subchecks,
    }


def _score_lower_bound(
    modules: list[dict[str, Any]],
    spec: dict[str, Any],
    vetoes: list[dict[str, Any]],
) -> float:
    """Return the guaranteed score if every uncertain subcheck has its worst outcome."""
    if vetoes:
        return 0.0
    lower_bound = 0.0
    for module, module_spec in zip(modules, spec["modules"]):
        if module["module_type"] != "scoring":
            continue
        lower_bound += sum(
            float(credit["score"])
            for credit in module_spec.get("score_credits", [])
        )
        for item, item_spec in zip(module["items"], module_spec["items"]):
            uncertain_deduction = 0.0
            for subcheck, subcheck_spec in zip(
                item["subchecks"], item_spec["subchecks"]
            ):
                if subcheck["status"] != "UNCERTAIN":
                    continue
                if subcheck_spec.get("veto") is True or any(
                    tier.get("veto") is True
                    for tier in subcheck_spec.get("tiers", [])
                    if isinstance(tier, dict)
                ):
                    return 0.0
                uncertain_deduction += float(subcheck_spec["deduction_cap"])
            lower_bound += max(0.0, float(item["score"]) - uncertain_deduction)
    return round(lower_bound, 2)


def _scored_subcheck(
    subcheck_spec: dict[str, Any],
    decision: SubCheckDecision,
) -> dict[str, Any]:
    max_score = _subcheck_max_score(subcheck_spec)
    score = 0.0 if decision.veto else max(0.0, max_score - decision.deduct)
    rounded_score = round(score, 2)
    selected_tier = next(
        (
            tier
            for tier in subcheck_spec.get("tiers", [])
            if isinstance(tier, dict) and tier.get("tier") == decision.tier
        ),
        {},
    )
    report_text = selected_tier.get("report_text", subcheck_spec.get("report_text", {}))
    risk_level = selected_tier.get(
        "risk_level_on_hit", subcheck_spec.get("risk_level_on_hit")
    )
    deduction_tier = None
    deduction_condition = None
    if decision.deduct > 0 or decision.veto:
        if subcheck_spec["score_mode"] in {"tiered", "veto_or_na"}:
            deduction_tier = selected_tier.get("tier_label")
            deduction_condition = selected_tier.get("when")
        else:
            deduction_tier = subcheck_spec.get("deduction_tier")
            deduction_condition = subcheck_spec.get("deduction_condition")
    return {
        "subcheck_id": subcheck_spec["subcheck_id"],
        "subcheck_name": subcheck_spec["subcheck_name"],
        "score_mode": subcheck_spec["score_mode"],
        "rule_type": subcheck_spec["rule_type"],
        "status": decision.status,
        "tier": decision.tier,
        "confidence": decision.confidence,
        "score": rounded_score,
        "max_score": max_score,
        "deducted_score": round(decision.deduct, 2),
        "deduction_tier": deduction_tier,
        "deduction_condition": deduction_condition,
        "veto": decision.veto,
        "risk_level": risk_level if decision.deduct > 0 or decision.veto else "none",
        "hint": decision.hint,
        "evidence": decision.evidence,
        "report_text": report_text,
        "show_when_zero": bool(
            selected_tier.get(
                "show_when_zero", subcheck_spec.get("show_when_zero", False)
            )
        ),
        "include_in_z6": bool(subcheck_spec.get("include_in_z6", True)),
        "display_data": decision.display_data,
    }


def _subcheck_max_score(subcheck_spec: dict[str, Any]) -> float:
    deduction_cap = subcheck_spec.get("deduction_cap")
    if isinstance(deduction_cap, (int, float)) and not isinstance(deduction_cap, bool):
        return float(deduction_cap)
    if subcheck_spec.get("score_mode") == "tiered":
        return max(
            (
                float(tier.get("deduct", 0))
                for tier in subcheck_spec.get("tiers", [])
                if isinstance(tier, dict)
            ),
            default=0.0,
        )
    return float(subcheck_spec.get("deduct", 0))


def _report_groups(items: list[dict[str, Any]]) -> list[dict[str, Any]]:
    groups: dict[str, dict[str, Any]] = {}
    for item in items:
        group_id = item.get("report_group")
        if not isinstance(group_id, str) or not group_id:
            continue
        group = groups.setdefault(
            group_id,
            {
                "group_id": group_id,
                "group_name": item.get("report_group_name") or group_id,
                "score": 0.0,
                "max_score": 0.0,
            },
        )
        group["score"] += float(item["score"])
        group["max_score"] += float(item["max_score"])
    for group in groups.values():
        group["score"] = round(group["score"], 2)
        group["max_score"] = round(group["max_score"], 2)
    return list(groups.values())


def _overall_risk_level(
    score: float,
    vetoes: list[dict[str, Any]],
    score_is_final: bool,
) -> str:
    if vetoes:
        return "极高风险"
    if score >= 85:
        return "低风险"
    if score >= 70:
        return "中风险"
    if score >= 50:
        return "高风险"
    return "极高风险"


def _module_risk_level(
    score: float,
    max_score: float,
    veto: bool,
    thresholds: list[dict[str, Any]],
) -> str:
    if veto:
        return "极高风险"
    if max_score <= 0:
        return "合规"
    score_percentage = math.floor(
        max(0.0, min(1.0, score / max_score)) * 100
    )
    risk_level = str(thresholds[0]["risk_level"])
    for threshold in thresholds:
        if score_percentage < float(threshold["min_score_percentage"]):
            break
        risk_level = str(threshold["risk_level"])
    return risk_level


def _write_result(workspace: Path, result: dict[str, Any]) -> Path:
    output_dir = workspace / "contract-review-mcp" / REVIEW_RESULT_DIR / f"job_{uuid4().hex}"
    output_dir.mkdir(parents=True, exist_ok=False)
    output_path = output_dir / "review-result.json"
    try:
        atomic_write_json(output_path, result)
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


def _object_value(value: Any, name: str) -> dict[str, Any]:
    if not isinstance(value, dict):
        raise ValidationError(f"{name} must be an object.")
    return value


def _summary_int(review_facts: dict[str, Any], key: str) -> int:
    summary = review_facts.get("summary")
    if isinstance(summary, dict) and isinstance(summary.get(key), int):
        return summary[key]
    return 0


def _non_empty_string(value: Any, name: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ValidationError(f"{name} must be a non-empty string.")
    return value.strip()

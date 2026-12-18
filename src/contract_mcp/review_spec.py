import json
import re
from pathlib import Path
from typing import Any

from contract_mcp.errors import ValidationError
from contract_mcp.review_deterministic_rules import (
    DETERMINISTIC_RULE_INPUTS,
    DETERMINISTIC_RULE_NULLABLE_INPUTS,
    DETERMINISTIC_RULE_TIERS,
)
from contract_mcp.review_display import DISPLAY_BINDING_KINDS
from contract_mcp.review_extraction_domains import REVIEW_EXTRACTION_DOMAIN_IDS


REVIEW_SPEC_SCHEMA_VERSION = "3.0"
SPEC_NAME_PATTERN = re.compile(r"^[A-Za-z][A-Za-z0-9_-]{2,63}$")
ID_PATTERN = re.compile(r"^[A-Z]+[0-9]*(?:-[A-Z]?[0-9]{2}){0,2}$")
FACT_PATH_PATTERN = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*(\.[A-Za-z_][A-Za-z0-9_]*)*$")
CREDIT_ID_PATTERN = re.compile(r"^[A-Z][A-Z0-9_-]{1,63}$")

MODULE_TYPES = {"scoring", "display"}
ITEM_AGGREGATIONS = {"subcheck_deduction_sum"}
SCORE_MODES = {"independent", "tiered", "veto_or_na", "display_only"}
RULE_TYPES = {
    "missing_or_presence",
    "keyword_semantic",
    "semantic",
    "numeric_semantic",
    "cross_clause_consistency",
    "external_data_compare",
    "structured_format",
    "structured_semantic",
    "display_aggregation",
}
AUTO_CHECK_VALUES = {"yes", "partial", "no"}
UNCERTAIN_POLICIES = {"no_deduction_no_veto"}
REPORT_VISIBILITIES = {"default", "hidden", "strategy_only"}
MODULE_RISK_LEVELS = {"合规", "需关注", "高风险", "极高风险"}
DEFAULT_MODULE_RISK_THRESHOLDS = (
    {"risk_level": "极高风险", "min_score_percentage": 0},
    {"risk_level": "高风险", "min_score_percentage": 50},
    {"risk_level": "需关注", "min_score_percentage": 70},
    {"risk_level": "合规", "min_score_percentage": 85},
)


def subcheck_extraction_fact_paths(subcheck: dict[str, Any]) -> list[str]:
    rule = subcheck.get("deterministic_rule")
    if not isinstance(rule, dict):
        paths = []
        fact_path = subcheck.get("fact_path")
        if isinstance(fact_path, str):
            paths.append(fact_path)
        for override in subcheck.get("fact_path_overrides", []):
            if isinstance(override, dict) and isinstance(override.get("fact_path"), str):
                if override["fact_path"] not in paths:
                    paths.append(override["fact_path"])
        return paths
    paths: list[str] = []
    input_sets = [rule.get("inputs")]
    input_sets.extend(
        override.get("inputs")
        for override in rule.get("input_overrides", [])
        if isinstance(override, dict)
    )
    for inputs in input_sets:
        if not isinstance(inputs, dict):
            continue
        for path in inputs.values():
            if isinstance(path, str) and path not in paths:
                paths.append(path)
    return paths


def subcheck_nullable_fact_paths(subcheck: dict[str, Any]) -> list[str]:
    rule = subcheck.get("deterministic_rule")
    if not isinstance(rule, dict):
        return []
    nullable_names = DETERMINISTIC_RULE_NULLABLE_INPUTS.get(rule.get("kind"), frozenset())
    paths: list[str] = []
    input_sets = [rule.get("inputs")]
    input_sets.extend(
        override.get("inputs")
        for override in rule.get("input_overrides", [])
        if isinstance(override, dict)
    )
    for inputs in input_sets:
        if not isinstance(inputs, dict):
            continue
        for name in nullable_names:
            path = inputs.get(name)
            if isinstance(path, str) and path not in paths:
                paths.append(path)
    return paths


def load_spec_from_file(path_value: Any) -> dict[str, Any]:
    path = Path(_non_empty_string(path_value, "spec_path")).expanduser().resolve()
    if not path.exists() or not path.is_file():
        raise ValidationError(f"spec_path does not point to an existing file: {path}")
    try:
        spec = json.loads(path.read_text(encoding="utf-8"))
    except json.JSONDecodeError as exc:
        raise ValidationError(f"review spec contains invalid JSON: {path}") from exc
    if not isinstance(spec, dict):
        raise ValidationError("review spec must contain a JSON object.")
    validate_review_spec(spec)
    return spec


def spec_from_arguments(arguments: dict[str, Any]) -> dict[str, Any]:
    has_path = arguments.get("spec_path") not in (None, "")
    has_json = arguments.get("spec_json") is not None
    if has_path == has_json:
        raise ValidationError("exactly one of spec_path or spec_json must be provided.")
    if has_path:
        return load_spec_from_file(arguments["spec_path"])
    spec_json = arguments["spec_json"]
    if isinstance(spec_json, str):
        try:
            spec_json = json.loads(spec_json)
        except json.JSONDecodeError as exc:
            raise ValidationError("spec_json must contain valid JSON.") from exc
    if not isinstance(spec_json, dict):
        raise ValidationError("spec_json must be a JSON object or an object.")
    validate_review_spec(spec_json)
    return spec_json


def validate_review_spec(spec: dict[str, Any]) -> None:
    schema_version = _non_empty_string(spec.get("schema_version"), "schema_version")
    if schema_version != REVIEW_SPEC_SCHEMA_VERSION:
        raise ValidationError(
            f"review spec schema_version must be {REVIEW_SPEC_SCHEMA_VERSION}."
        )
    spec_name = _spec_name(spec.get("spec_name"), "spec_name")
    _non_empty_string(spec.get("spec_display_name"), "spec_display_name")
    _non_empty_string(spec.get("status"), "status")
    total_score = _non_negative_number(spec.get("total_score"), "total_score")
    if total_score <= 0:
        raise ValidationError("total_score must be greater than 0.")

    _validate_module_risk_thresholds(spec.get("module_risk_thresholds"))
    _validate_applies_to(spec.get("applies_to"))
    _validate_policies(spec.get("policies"))

    modules = spec.get("modules")
    if not isinstance(modules, list) or not modules:
        raise ValidationError("modules must be a non-empty array.")

    module_ids: set[str] = set()
    item_ids: set[str] = set()
    subcheck_ids: set[str] = set()
    scoring_total = 0.0
    for module_index, module in enumerate(modules):
        if not isinstance(module, dict):
            raise ValidationError(f"modules[{module_index}] must be an object.")
        module_id = _spec_id(module.get("module_id"), f"modules[{module_index}].module_id")
        if module_id in module_ids:
            raise ValidationError(f"duplicate module_id: {module_id}")
        module_ids.add(module_id)
        _non_empty_string(module.get("module_name"), f"{module_id}.module_name")
        module_type = _enum_value(
            module.get("module_type"), MODULE_TYPES, f"{module_id}.module_type"
        )
        module_score = _non_negative_number(module.get("max_score"), f"{module_id}.max_score")
        if module_type == "scoring" and module_score <= 0:
            raise ValidationError(f"{module_id}.max_score must be greater than 0.")
        if module_type == "display" and module_score != 0:
            raise ValidationError(f"{module_id}.max_score must be 0 for display modules.")
        _validate_report_visibility(module.get("report_visibility"), module_id)
        credit_total = _validate_score_credits(
            module.get("score_credits", []), module_id, module_type
        )

        items = module.get("items")
        if not isinstance(items, list) or not items:
            raise ValidationError(f"{module_id}.items must be a non-empty array.")
        item_total = 0.0
        for item_index, item in enumerate(items):
            item_total += _validate_item(
                module_id,
                module_type,
                item,
                item_index,
                item_ids,
                subcheck_ids,
            )
        if round(item_total + credit_total, 6) != round(module_score, 6):
            raise ValidationError(
                f"{module_id}.items max_score plus score credits must equal module max_score."
            )
        if module_type == "scoring":
            scoring_total += module_score

    if round(scoring_total, 6) != round(total_score, 6):
        raise ValidationError("scoring module max_score total must equal total_score.")
    _validate_fact_path_assignments(spec)
    _validate_display_bindings(spec, subcheck_ids)
    if spec_name != spec["spec_name"]:
        raise ValidationError("spec_name contains surrounding whitespace.")


def summarize_review_spec(spec: dict[str, Any]) -> dict[str, Any]:
    scoring_modules = [m for m in spec["modules"] if m["module_type"] == "scoring"]
    display_modules = [m for m in spec["modules"] if m["module_type"] == "display"]
    items = [item for module in spec["modules"] for item in module["items"]]
    subchecks = [
        subcheck
        for module in spec["modules"]
        for item in module["items"]
        for subcheck in item["subchecks"]
    ]
    veto_count = sum(
        1
        for subcheck in subchecks
        if subcheck.get("veto") is True
        or any(
            isinstance(tier, dict) and tier.get("veto") is True
            for tier in subcheck.get("tiers", [])
        )
    )
    score_credit_count = sum(
        len(module.get("score_credits", [])) for module in spec["modules"]
    )
    return {
        "schema_version": spec["schema_version"],
        "spec_name": spec["spec_name"],
        "spec_display_name": spec["spec_display_name"],
        "status": spec["status"],
        "total_score": spec["total_score"],
        "scoring_module_count": len(scoring_modules),
        "display_module_count": len(display_modules),
        "item_count": len(items),
        "subcheck_count": len(subchecks),
        "veto_subcheck_count": veto_count,
        "score_credit_count": score_credit_count,
    }


def iter_spec_items(spec: dict[str, Any]) -> list[tuple[dict[str, Any], dict[str, Any]]]:
    return [
        (module, item)
        for module in spec["modules"]
        for item in module["items"]
    ]


def iter_spec_subchecks(
    spec: dict[str, Any],
) -> list[tuple[dict[str, Any], dict[str, Any], dict[str, Any]]]:
    return [
        (module, item, subcheck)
        for module in spec["modules"]
        for item in module["items"]
        for subcheck in item["subchecks"]
    ]


def _validate_item(
    module_id: str,
    module_type: str,
    item: Any,
    item_index: int,
    item_ids: set[str],
    subcheck_ids: set[str],
) -> float:
    if not isinstance(item, dict):
        raise ValidationError(f"{module_id}.items[{item_index}] must be an object.")
    item_id = _spec_id(item.get("item_id"), f"{module_id}.items[{item_index}].item_id")
    if not _is_child_id(module_id, item_id):
        raise ValidationError(f"{item_id} must use module prefix {module_id}.")
    if item_id in item_ids:
        raise ValidationError(f"duplicate item_id: {item_id}")
    item_ids.add(item_id)
    _non_empty_string(item.get("item_name"), f"{item_id}.item_name")
    _enum_value(item.get("aggregation"), ITEM_AGGREGATIONS, f"{item_id}.aggregation")
    if item.get("report_group") is not None:
        _non_empty_string(item.get("report_group"), f"{item_id}.report_group")
    if item.get("report_group_name") is not None:
        _non_empty_string(item.get("report_group_name"), f"{item_id}.report_group_name")
    item_score = _non_negative_number(item.get("max_score"), f"{item_id}.max_score")
    if module_type == "scoring" and item_score <= 0:
        raise ValidationError(f"{item_id}.max_score must be greater than 0.")
    if module_type == "display" and item_score != 0:
        raise ValidationError(f"{item_id}.max_score must be 0 for display modules.")

    subchecks = item.get("subchecks")
    if not isinstance(subchecks, list) or not subchecks:
        raise ValidationError(f"{item_id}.subchecks must be a non-empty array.")
    max_deduct_total = 0.0
    has_veto = False
    for subcheck_index, subcheck in enumerate(subchecks):
        max_deduct_total += _validate_subcheck(
            module_type,
            item_id,
            item_score,
            subcheck,
            subcheck_index,
            subcheck_ids,
        )
        has_veto = has_veto or subcheck.get("veto") is True or any(
            isinstance(tier, dict) and tier.get("veto") is True
            for tier in subcheck.get("tiers", [])
        )
    if module_type == "scoring" and not has_veto:
        if round(max_deduct_total, 6) != round(item_score, 6):
            raise ValidationError(
                f"{item_id}.subchecks maximum deduction total must equal item max_score."
            )
    return item_score


def _validate_subcheck(
    module_type: str,
    item_id: str,
    item_score: float,
    subcheck: Any,
    subcheck_index: int,
    subcheck_ids: set[str],
) -> float:
    if not isinstance(subcheck, dict):
        raise ValidationError(f"{item_id}.subchecks[{subcheck_index}] must be an object.")
    subcheck_id = _spec_id(
        subcheck.get("subcheck_id"), f"{item_id}.subchecks[{subcheck_index}].subcheck_id"
    )
    if not _is_child_id(item_id, subcheck_id):
        raise ValidationError(f"{subcheck_id} must use item prefix {item_id}.")
    if subcheck_id in subcheck_ids:
        raise ValidationError(f"duplicate subcheck_id: {subcheck_id}")
    subcheck_ids.add(subcheck_id)
    _non_empty_string(subcheck.get("subcheck_name"), f"{subcheck_id}.subcheck_name")
    score_mode = _enum_value(subcheck.get("score_mode"), SCORE_MODES, f"{subcheck_id}.score_mode")
    rule_type = _enum_value(subcheck.get("rule_type"), RULE_TYPES, f"{subcheck_id}.rule_type")
    _enum_value(
        subcheck.get("auto_check", "yes"), AUTO_CHECK_VALUES, f"{subcheck_id}.auto_check"
    )
    _enum_value(
        subcheck.get("uncertain_policy", "no_deduction_no_veto"),
        UNCERTAIN_POLICIES,
        f"{subcheck_id}.uncertain_policy",
    )
    if isinstance(subcheck.get("fact_path"), str):
        _fact_path(subcheck["fact_path"], f"{subcheck_id}.fact_path")
        _validate_extraction_domains(
            subcheck.get("domains"),
            f"{subcheck_id}.domains",
            required=rule_type != "external_data_compare",
        )
    else:
        _validate_extraction_domains(
            subcheck.get("domains", []),
            f"{subcheck_id}.domains",
            required=False,
        )
    _validate_review_guidance(subcheck.get("review_guidance"), subcheck_id)
    _validate_dependencies(subcheck, subcheck_id)
    if rule_type == "external_data_compare":
        _fact_path(subcheck.get("external_source"), f"{subcheck_id}.external_source")
    if "extraction_group" in subcheck:
        _non_empty_string(subcheck.get("extraction_group"), f"{subcheck_id}.extraction_group")
    if "context_terms" in subcheck:
        _validate_string_array(subcheck.get("context_terms"), f"{subcheck_id}.context_terms")
        if not subcheck["context_terms"]:
            raise ValidationError(f"{subcheck_id}.context_terms must be a non-empty string array.")
    _validate_string_array(subcheck.get("data_sources", []), f"{subcheck_id}.data_sources")
    if not isinstance(subcheck.get("evidence_required", False), bool):
        raise ValidationError(f"{subcheck_id}.evidence_required must be a boolean.")
    if not isinstance(subcheck.get("veto", False), bool):
        raise ValidationError(f"{subcheck_id}.veto must be a boolean.")
    for field in ("show_when_zero", "include_in_z6"):
        if field in subcheck and not isinstance(subcheck[field], bool):
            raise ValidationError(f"{subcheck_id}.{field} must be a boolean.")
    if subcheck.get("external_source") is not None:
        _fact_path(subcheck.get("external_source"), f"{subcheck_id}.external_source")
    if module_type == "display":
        if score_mode != "display_only":
            raise ValidationError(f"{subcheck_id}.score_mode must be display_only.")
        if subcheck.get("veto") is True:
            raise ValidationError(f"{subcheck_id}.veto is not allowed for display modules.")
        return 0.0
    if score_mode == "display_only":
        raise ValidationError(f"{subcheck_id}.score_mode cannot be display_only in scoring modules.")
    if score_mode == "independent":
        deduct = _non_negative_number(subcheck.get("deduct"), f"{subcheck_id}.deduct")
        if deduct <= 0:
            raise ValidationError(f"{subcheck_id}.deduct must be greater than 0.")
        deduction_tier = subcheck.get("deduction_tier")
        deduction_condition = subcheck.get("deduction_condition")
        if deduction_tier is not None or deduction_condition is not None:
            _non_empty_string(
                deduction_tier, f"{subcheck_id}.deduction_tier"
            )
            _non_empty_string(
                deduction_condition, f"{subcheck_id}.deduction_condition"
            )
        _deduction_cap(subcheck, subcheck_id, deduct, item_score)
        return deduct
    tiers = subcheck.get("tiers")
    if not isinstance(tiers, list) or not tiers:
        raise ValidationError(f"{subcheck_id}.tiers must be a non-empty array.")
    tier_names: set[str] = set()
    max_deduct = 0.0
    for tier_index, tier in enumerate(tiers):
        if not isinstance(tier, dict):
            raise ValidationError(f"{subcheck_id}.tiers[{tier_index}] must be an object.")
        tier_name = _non_empty_string(tier.get("tier"), f"{subcheck_id}.tiers[{tier_index}].tier")
        if tier_name in tier_names:
            raise ValidationError(f"duplicate tier in {subcheck_id}: {tier_name}")
        tier_names.add(tier_name)
        if not isinstance(tier.get("veto", False), bool):
            raise ValidationError(f"{subcheck_id}.tiers[{tier_index}].veto must be a boolean.")
        if tier.get("when") is not None:
            _non_empty_string(
                tier.get("when"), f"{subcheck_id}.tiers[{tier_index}].when"
            )
        if tier.get("tier_label") is not None:
            _non_empty_string(
                tier.get("tier_label"),
                f"{subcheck_id}.tiers[{tier_index}].tier_label",
            )
        if tier.get("risk_level_on_hit") is not None:
            _non_empty_string(
                tier.get("risk_level_on_hit"),
                f"{subcheck_id}.tiers[{tier_index}].risk_level_on_hit",
            )
        if tier.get("report_text") is not None:
            _validate_report_text(
                tier.get("report_text"), f"{subcheck_id}.tiers[{tier_index}].report_text"
            )
        if "show_when_zero" in tier and not isinstance(tier["show_when_zero"], bool):
            raise ValidationError(
                f"{subcheck_id}.tiers[{tier_index}].show_when_zero must be a boolean."
            )
        deduct = _non_negative_number(
            tier.get("deduct"), f"{subcheck_id}.tiers[{tier_index}].deduct"
        )
        if deduct > max_deduct:
            max_deduct = deduct
    if score_mode == "veto_or_na":
        if (
            tier_names != {"hit", "not_applicable"}
            or max_deduct != 0
            or subcheck.get("veto", False)
            or any(bool(tier.get("veto")) != (tier["tier"] == "hit") for tier in tiers)
        ):
            raise ValidationError(
                f"{subcheck_id}.veto_or_na requires zero-deduction hit (veto) and not_applicable tiers."
            )
    elif max_deduct <= 0:
        raise ValidationError(f"{subcheck_id}.tiers must contain a positive deduct tier.")
    deterministic_rule = subcheck.get("deterministic_rule")
    if isinstance(deterministic_rule, dict):
        expected_tiers = DETERMINISTIC_RULE_TIERS[deterministic_rule["kind"]]
        if tier_names != set(expected_tiers):
            raise ValidationError(
                f"{subcheck_id}.tiers must match deterministic rule outputs: "
                f"{sorted(expected_tiers)}."
            )
    _deduction_cap(subcheck, subcheck_id, max_deduct, item_score)
    return max_deduct


def _validate_dependencies(subcheck: dict[str, Any], subcheck_id: str) -> None:
    skip_when = subcheck.get("skip_when")
    if skip_when is not None:
        _validate_condition(skip_when, f"{subcheck_id}.skip_when")
        _non_empty_string(skip_when.get("hint"), f"{subcheck_id}.skip_when.hint")
    overrides = subcheck.get("fact_path_overrides", [])
    if not isinstance(overrides, list):
        raise ValidationError(f"{subcheck_id}.fact_path_overrides must be an array.")
    for index, override in enumerate(overrides):
        name = f"{subcheck_id}.fact_path_overrides[{index}]"
        if not isinstance(override, dict):
            raise ValidationError(f"{name} must be an object.")
        _validate_condition(override.get("when"), f"{name}.when")
        _fact_path(override.get("fact_path"), f"{name}.fact_path")

    rule = subcheck.get("deterministic_rule")
    if rule is None:
        return
    if not isinstance(rule, dict):
        raise ValidationError(f"{subcheck_id}.deterministic_rule must be an object.")
    if subcheck.get("score_mode") not in {"tiered", "veto_or_na"}:
        raise ValidationError(
            f"{subcheck_id}.deterministic_rule requires score_mode tiered or veto_or_na."
        )
    kind = _enum_value(
        rule.get("kind"),
        set(DETERMINISTIC_RULE_INPUTS),
        f"{subcheck_id}.deterministic_rule.kind",
    )
    _validate_rule_inputs(
        rule.get("inputs"),
        DETERMINISTIC_RULE_INPUTS[kind],
        f"{subcheck_id}.deterministic_rule.inputs",
    )
    input_overrides = rule.get("input_overrides", [])
    if not isinstance(input_overrides, list):
        raise ValidationError(
            f"{subcheck_id}.deterministic_rule.input_overrides must be an array."
        )
    for index, override in enumerate(input_overrides):
        name = f"{subcheck_id}.deterministic_rule.input_overrides[{index}]"
        if not isinstance(override, dict):
            raise ValidationError(f"{name} must be an object.")
        _validate_condition(override.get("when"), f"{name}.when")
        _validate_rule_inputs(
            override.get("inputs"), DETERMINISTIC_RULE_INPUTS[kind], f"{name}.inputs"
        )


def _validate_rule_inputs(
    value: Any, required_names: frozenset[str], name: str
) -> None:
    if not isinstance(value, dict):
        raise ValidationError(f"{name} must be an object.")
    if set(value) != set(required_names):
        raise ValidationError(f"{name} must contain exactly {sorted(required_names)}.")
    for input_name, path in value.items():
        _fact_path(path, f"{name}.{input_name}")


def _validate_condition(value: Any, name: str) -> None:
    if not isinstance(value, dict):
        raise ValidationError(f"{name} must be an object.")
    _fact_path(value.get("fact_path"), f"{name}.fact_path")
    if value.get("equals") is None or isinstance(value.get("equals"), (dict, list)):
        raise ValidationError(f"{name}.equals must be a scalar value.")


def _deduction_cap(
    subcheck: dict[str, Any],
    subcheck_id: str,
    max_deduct: float,
    item_score: float,
) -> None:
    cap = _non_negative_number(subcheck.get("deduction_cap"), f"{subcheck_id}.deduction_cap")
    if round(cap, 6) != round(max_deduct, 6):
        raise ValidationError(f"{subcheck_id}.deduction_cap must equal max subcheck deduction.")
    if cap > item_score:
        raise ValidationError(f"{subcheck_id}.deduction_cap cannot exceed item max_score.")


def _validate_applies_to(value: Any) -> None:
    if not isinstance(value, dict):
        raise ValidationError("applies_to must be an object.")
    for key in ("contract_type", "our_role", "external_check_target"):
        _non_empty_string(value.get(key), f"applies_to.{key}")


def _validate_module_risk_thresholds(value: Any) -> None:
    if not isinstance(value, list) or len(value) != len(MODULE_RISK_LEVELS):
        raise ValidationError(
            "module_risk_thresholds must contain exactly four risk level thresholds."
        )
    seen_levels: set[str] = set()
    seen_percentages: set[float] = set()
    previous_percentage = -1.0
    for index, threshold in enumerate(value):
        name = f"module_risk_thresholds[{index}]"
        if not isinstance(threshold, dict):
            raise ValidationError(f"{name} must be an object.")
        if set(threshold) != {"risk_level", "min_score_percentage"}:
            raise ValidationError(
                f"{name} must contain exactly risk_level and min_score_percentage."
            )
        risk_level = _enum_value(
            threshold.get("risk_level"), MODULE_RISK_LEVELS, f"{name}.risk_level"
        )
        if risk_level in seen_levels:
            raise ValidationError(f"duplicate module risk level: {risk_level}")
        seen_levels.add(risk_level)
        percentage = _non_negative_number(
            threshold.get("min_score_percentage"),
            f"{name}.min_score_percentage",
        )
        if percentage > 100:
            raise ValidationError(f"{name}.min_score_percentage must be at most 100.")
        if percentage in seen_percentages:
            raise ValidationError(
                f"duplicate module risk threshold percentage: {percentage:g}"
            )
        if percentage <= previous_percentage:
            raise ValidationError(
                "module_risk_thresholds must be ordered by ascending "
                "min_score_percentage."
            )
        seen_percentages.add(percentage)
        previous_percentage = percentage
    if seen_levels != MODULE_RISK_LEVELS:
        raise ValidationError(
            "module_risk_thresholds must define 合规, 需关注, 高风险, and 极高风险."
        )
    if [entry["risk_level"] for entry in value] != [
        "极高风险",
        "高风险",
        "需关注",
        "合规",
    ]:
        raise ValidationError(
            "module_risk_thresholds risk levels must be ordered as "
            "极高风险, 高风险, 需关注, 合规."
        )
    if value[0]["risk_level"] != "极高风险" or float(
        value[0]["min_score_percentage"]
    ) != 0:
        raise ValidationError(
            "module_risk_thresholds must start with 极高风险 at 0%."
        )


def _validate_policies(value: Any) -> None:
    if not isinstance(value, dict):
        raise ValidationError("policies must be an object.")
    if value.get("no_manual_review") is not True:
        raise ValidationError("policies.no_manual_review must be true.")
    if value.get("veto_sets_total_score_to_zero") is not True:
        raise ValidationError("policies.veto_sets_total_score_to_zero must be true.")
    if not isinstance(value.get("collect_display_hints_after_veto", False), bool):
        raise ValidationError("policies.collect_display_hints_after_veto must be a boolean.")
    _enum_value(
        value.get("uncertain_default"),
        UNCERTAIN_POLICIES,
        "policies.uncertain_default",
    )


def _validate_score_credits(value: Any, module_id: str, module_type: str) -> float:
    if not isinstance(value, list):
        raise ValidationError(f"{module_id}.score_credits must be an array.")
    if module_type == "display" and value:
        raise ValidationError(f"{module_id}.score_credits are not allowed for display modules.")
    seen: set[str] = set()
    total = 0.0
    for index, credit in enumerate(value):
        name = f"{module_id}.score_credits[{index}]"
        if not isinstance(credit, dict):
            raise ValidationError(f"{name} must be an object.")
        credit_id = _non_empty_string(credit.get("credit_id"), f"{name}.credit_id")
        if CREDIT_ID_PATTERN.match(credit_id) is None:
            raise ValidationError(f"{name}.credit_id must contain safe uppercase characters.")
        if credit_id in seen:
            raise ValidationError(f"duplicate score credit in {module_id}: {credit_id}")
        seen.add(credit_id)
        score = _non_negative_number(credit.get("score"), f"{name}.score")
        if score <= 0:
            raise ValidationError(f"{name}.score must be greater than 0.")
        _non_empty_string(credit.get("reason"), f"{name}.reason")
        _validate_report_visibility(credit.get("report_visibility"), name)
        total += score
    return total


def _validate_report_visibility(value: Any, name: str) -> None:
    if value is None:
        return
    _enum_value(value, REPORT_VISIBILITIES, f"{name}.report_visibility")


def _validate_display_bindings(spec: dict[str, Any], subcheck_ids: set[str]) -> None:
    for module, _item, subcheck in iter_spec_subchecks(spec):
        binding = subcheck.get("display_binding")
        subcheck_id = subcheck["subcheck_id"]
        if binding is None:
            continue
        if module["module_type"] != "display":
            raise ValidationError(
                f"{subcheck_id}.display_binding is only allowed in display modules."
            )
        if not isinstance(binding, dict):
            raise ValidationError(f"{subcheck_id}.display_binding must be an object.")
        kind = _enum_value(
            binding.get("kind"),
            DISPLAY_BINDING_KINDS,
            f"{subcheck_id}.display_binding.kind",
        )
        if kind == "subcheck_projection":
            source_id = _spec_id(
                binding.get("source_subcheck_id"),
                f"{subcheck_id}.display_binding.source_subcheck_id",
            )
            if source_id not in subcheck_ids:
                raise ValidationError(
                    f"{subcheck_id}.display_binding references unknown subcheck: {source_id}"
                )
        elif kind == "external_records":
            _fact_path(
                binding.get("external_source"),
                f"{subcheck_id}.display_binding.external_source",
            )
            target_id = binding.get("embed_target_subcheck_id")
            if target_id is not None:
                _spec_id(
                    target_id,
                    f"{subcheck_id}.display_binding.embed_target_subcheck_id",
                )
            if not isinstance(binding.get("include_in_z6", False), bool):
                raise ValidationError(
                    f"{subcheck_id}.display_binding.include_in_z6 must be a boolean."
                )


def _is_child_id(parent_id: str, child_id: str) -> bool:
    if child_id.startswith(f"{parent_id}-"):
        return True
    suffix = child_id[len(parent_id) :] if child_id.startswith(parent_id) else ""
    return bool(suffix and suffix.isdigit())


def _validate_string_array(value: Any, name: str) -> None:
    if not isinstance(value, list):
        raise ValidationError(f"{name} must be an array.")
    for index, item in enumerate(value):
        _non_empty_string(item, f"{name}[{index}]")


def _validate_review_guidance(value: Any, subcheck_id: str) -> None:
    if value is None:
        return
    if not isinstance(value, dict):
        raise ValidationError(f"{subcheck_id}.review_guidance must be an object.")
    _non_empty_string(value.get("instruction"), f"{subcheck_id}.review_guidance.instruction")
    for key in ("criteria", "exclusions", "examples"):
        if key in value:
            _validate_string_array(value[key], f"{subcheck_id}.review_guidance.{key}")


def _validate_report_text(value: Any, name: str) -> None:
    if not isinstance(value, dict):
        raise ValidationError(f"{name} must be an object.")
    for key in ("risk", "recommendation"):
        if key in value:
            _non_empty_string(value[key], f"{name}.{key}")


def _validate_extraction_domains(value: Any, name: str, required: bool) -> None:
    if not isinstance(value, list):
        message = "must be a non-empty string array" if required else "must be an array"
        raise ValidationError(f"{name} {message}.")
    if required and not value:
        raise ValidationError(f"{name} must be a non-empty string array.")
    seen: set[str] = set()
    for index, item in enumerate(value):
        domain = _non_empty_string(item, f"{name}[{index}]")
        if domain not in REVIEW_EXTRACTION_DOMAIN_IDS:
            raise ValidationError(
                f"{name}[{index}] references unknown extraction domain: {domain}"
            )
        if domain in seen:
            raise ValidationError(f"{name} contains duplicate extraction domain: {domain}")
        seen.add(domain)


def _validate_fact_path_assignments(spec: dict[str, Any]) -> None:
    domains_by_path: dict[str, set[str]] = {}
    for _module, _item, subcheck in iter_spec_subchecks(spec):
        if subcheck.get("rule_type") == "external_data_compare":
            continue
        domains = subcheck.get("domains")
        if not isinstance(domains, list):
            continue
        for fact_path in subcheck_extraction_fact_paths(subcheck):
            domains_by_path.setdefault(fact_path, set()).update(
                item for item in domains if isinstance(item, str)
            )
    for fact_path, domains in domains_by_path.items():
        if len(domains) > 1:
            raise ValidationError(
                f"fact_path {fact_path} is assigned to multiple extraction domains: "
                f"{sorted(domains)}"
            )


def _spec_name(value: Any, name: str) -> str:
    text = _non_empty_string(value, name)
    if SPEC_NAME_PATTERN.match(text) is None:
        raise ValidationError(f"{name} must start with a letter and contain 3-64 safe characters.")
    return text


def _spec_id(value: Any, name: str) -> str:
    text = _non_empty_string(value, name)
    if ID_PATTERN.match(text) is None:
        raise ValidationError(f"{name} must be a module/item/subcheck id.")
    return text


def _fact_path(value: Any, name: str) -> str:
    text = _non_empty_string(value, name)
    if FACT_PATH_PATTERN.match(text) is None:
        raise ValidationError(f"{name} must be a dotted fact path.")
    return text


def _enum_value(value: Any, supported: set[str], name: str) -> str:
    text = _non_empty_string(value, name)
    if text not in supported:
        raise ValidationError(f"{name} is unsupported: {text}")
    return text


def _non_empty_string(value: Any, name: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ValidationError(f"{name} must be a non-empty string.")
    return value.strip()


def _non_negative_number(value: Any, name: str) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)) or value < 0:
        raise ValidationError(f"{name} must be a non-negative number.")
    return float(value)

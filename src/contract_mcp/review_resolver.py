from dataclasses import dataclass
from typing import Any

from contract_mcp.review_deterministic_rules import resolve_deterministic_tier
from contract_mcp.review_external_facts import AVAILABLE_EXTERNAL_STATUSES


@dataclass(frozen=True)
class SubCheckDecision:
    status: str
    deduct: float
    tier: str | None
    confidence: float | None
    veto: bool
    evidence: list[dict[str, Any]]
    hint: str | None = None
    display_data: Any = None


class RuleResolver:
    def resolve(
        self,
        subcheck: dict[str, Any],
        facts: dict[str, Any],
        external_facts: dict[str, Any],
        evidence: list[dict[str, Any]] | None = None,
    ) -> SubCheckDecision:
        if subcheck["score_mode"] == "display_only":
            return self._resolve_display(subcheck, external_facts, evidence)
        skip_when = subcheck.get("skip_when")
        if isinstance(skip_when, dict) and _condition_matches(skip_when, facts):
            return SubCheckDecision(
                "SKIP",
                0.0,
                None,
                1.0,
                False,
                evidence or [],
                skip_when["hint"],
            )
        if subcheck["rule_type"] == "external_data_compare":
            external_source = _external_source(subcheck, external_facts)
            if external_source is None or external_source.get("status") not in AVAILABLE_EXTERNAL_STATUSES:
                return SubCheckDecision(
                    "UNCERTAIN",
                    0.0,
                    None,
                    None,
                    False,
                    [],
                    "数据暂不可用，本项未自动扣分",
                )
            source_facts = external_source.get("facts")
            if not isinstance(source_facts, dict):
                return SubCheckDecision(
                    "UNCERTAIN",
                    0.0,
                    None,
                    None,
                    False,
                    [],
                    "系统无法自动判定，本项未自动扣分",
                )
            if source_facts.get("customer_type") == "new":
                return SubCheckDecision(
                    "SKIP",
                    0.0,
                    None,
                    None,
                    False,
                    [],
                    "新客户无履约数据，不参与扣分",
                )
            if _get_path(external_facts, subcheck.get("fact_path")) is None:
                return SubCheckDecision(
                    "UNCERTAIN",
                    0.0,
                    None,
                    None,
                    False,
                    [],
                    "系统无法自动判定，本项未自动扣分",
                )
            if isinstance(subcheck.get("deterministic_rule"), dict):
                return self._resolve_deterministic(subcheck, external_facts, [])
            if subcheck["score_mode"] in {"tiered", "veto_or_na"}:
                return self._resolve_tiered(subcheck, external_facts, [])
            return self._resolve_independent(subcheck, external_facts, [])
        if subcheck.get("evidence_required") and not evidence:
            return SubCheckDecision(
                "UNCERTAIN",
                0.0,
                None,
                None,
                False,
                [],
                "缺少可追溯的有效证据，本项未自动扣分",
            )
        deterministic_rule = subcheck.get("deterministic_rule")
        if isinstance(deterministic_rule, dict):
            return self._resolve_deterministic(subcheck, facts, evidence or [])
        if subcheck["score_mode"] in {"tiered", "veto_or_na"}:
            return self._resolve_tiered(subcheck, facts, evidence)
        return self._resolve_independent(subcheck, facts, evidence)

    def _resolve_deterministic(
        self,
        subcheck: dict[str, Any],
        facts: dict[str, Any],
        evidence: list[dict[str, Any]],
    ) -> SubCheckDecision:
        resolved = resolve_deterministic_tier(subcheck["deterministic_rule"], facts)
        if resolved.tier is None:
            return SubCheckDecision(
                "UNCERTAIN", 0.0, None, None, False, evidence,
                resolved.hint or "确定性判档所需事实缺失",
            )
        return self._resolve_tier_name(subcheck, resolved.tier, evidence)

    def _resolve_display(
        self,
        subcheck: dict[str, Any],
        external_facts: dict[str, Any],
        evidence: list[dict[str, Any]] | None,
    ) -> SubCheckDecision:
        source_name = subcheck.get("external_source")
        if not isinstance(source_name, str) or not source_name:
            return SubCheckDecision(
                "SKIP", 0.0, None, None, False, evidence or [], "展示聚合项"
            )
        source = external_facts.get(source_name)
        if not isinstance(source, dict) or source.get("status") not in AVAILABLE_EXTERNAL_STATUSES:
            return SubCheckDecision(
                "SKIP", 0.0, None, None, False, [], "展示数据暂不可用"
            )
        display_data = source.get("data")
        if display_data is None:
            display_data = source.get("facts")
        return SubCheckDecision(
            "AUTO",
            0.0,
            None,
            1.0,
            False,
            evidence or [],
            None,
            display_data,
        )

    def _resolve_independent(
        self,
        subcheck: dict[str, Any],
        facts: dict[str, Any],
        evidence: list[dict[str, Any]] | None,
    ) -> SubCheckDecision:
        value = _get_path(facts, subcheck.get("fact_path"))
        if value is None:
            return _uncertain_missing_fact(evidence)
        if value is False:
            return SubCheckDecision("AUTO", 0.0, None, 1.0, False, evidence or [])
        if value is True:
            deduct = float(subcheck["deduct"])
            return SubCheckDecision(
                "AUTO",
                deduct,
                None,
                1.0,
                bool(subcheck.get("veto")),
                evidence or [],
            )
        return _uncertain_missing_fact(evidence)

    def _resolve_tiered(
        self,
        subcheck: dict[str, Any],
        facts: dict[str, Any],
        evidence: list[dict[str, Any]] | None,
    ) -> SubCheckDecision:
        fact_path = subcheck.get("fact_path")
        for override in subcheck.get("fact_path_overrides", []):
            if _condition_matches(override["when"], facts):
                fact_path = override["fact_path"]
                break
        value = _get_path(facts, fact_path)
        if value is None:
            return _uncertain_missing_fact(evidence)
        return self._resolve_tier_name(subcheck, str(value).strip(), evidence or [])

    def _resolve_tier_name(
        self,
        subcheck: dict[str, Any],
        tier_name: str,
        evidence: list[dict[str, Any]],
    ) -> SubCheckDecision:
        for tier in subcheck["tiers"]:
            if tier["tier"] == tier_name:
                veto = bool(subcheck.get("veto")) or bool(tier.get("veto"))
                not_applicable = (
                    subcheck["score_mode"] == "veto_or_na" and tier_name == "not_applicable"
                )
                hint = "不适用" if not_applicable else None
                if veto:
                    hint = tier.get("report_text", {}).get("risk")
                return SubCheckDecision(
                    "SKIP" if not_applicable else "AUTO",
                    float(tier["deduct"]),
                    tier["tier"],
                    1.0,
                    veto,
                    evidence,
                    hint,
                )
        return SubCheckDecision(
            "UNCERTAIN",
            0.0,
            None,
            None,
            False,
            evidence,
            "系统无法自动判定，本项未自动扣分",
        )


def _uncertain_missing_fact(
    evidence: list[dict[str, Any]] | None,
) -> SubCheckDecision:
    return SubCheckDecision(
        "UNCERTAIN",
        0.0,
        None,
        None,
        False,
        evidence or [],
        "必需事实缺失，本项未自动扣分",
    )


def _get_path(payload: dict[str, Any], path: Any) -> Any:
    if not isinstance(path, str) or not path:
        return None
    current: Any = payload
    for part in path.split("."):
        if not isinstance(current, dict) or part not in current:
            return None
        current = current[part]
    return current


def _condition_matches(condition: dict[str, Any], facts: dict[str, Any]) -> bool:
    return _get_path(facts, condition.get("fact_path")) == condition.get("equals")


def _external_source(subcheck: dict[str, Any], external_facts: dict[str, Any]) -> dict[str, Any] | None:
    source_name = subcheck.get("external_source")
    if not isinstance(source_name, str) or not source_name:
        return None
    source = external_facts.get(source_name)
    return source if isinstance(source, dict) else None

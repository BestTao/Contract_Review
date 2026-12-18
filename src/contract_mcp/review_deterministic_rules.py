from __future__ import annotations

from dataclasses import dataclass
import math
from typing import Any


DELIVERY_REFERENCE_RANGES: dict[tuple[str, str], tuple[float, float]] = {
    ("scb_epoxy", "10kv"): (25, 25),
    ("scb_epoxy", "20kv"): (25, 25),
    ("scb_epoxy", "35kv_or_nonstandard"): (30, 30),
    ("scb_standard", "10kv"): (27, 27),
    ("scb_standard", "20kv"): (27, 27),
    ("zpsg_frequency", "any"): (27, 27),
    ("csd_marine", "any"): (45, 50),
    ("oil_immersed", "10kv"): (25, 30),
    ("oil_immersed", "35kv"): (45, 50),
    ("oil_immersed", "110kv"): (60, 60),
    ("oil_immersed", "220kv"): (90, 90),
    ("oil_immersed", "special"): (90, 90),
    ("integrated", "switchgear"): (20, 20),
    ("integrated", "liquid_cooling_battery_cabinet"): (25, 25),
    ("integrated", "energy_storage_standard"): (30, 35),
    ("integrated", "energy_storage_export"): (40, 45),
    ("box_substation", "battery_container"): (45, 50),
}

DETERMINISTIC_RULE_INPUTS: dict[str, frozenset[str]] = {
    "sales_daily_penalty_with_amount": frozenset(
        {"rates", "semantic_high", "contract_amount_cny"}
    ),
    "sales_daily_penalty_rate": frozenset({"rates", "semantic_high"}),
    "small_contract_full_payment": frozenset(
        {"amount_cny", "full_payment_before_pickup"}
    ),
    "warranty_security_amount": frozenset(
        {"amount_cny", "arranged", "arrangement_tier"}
    ),
    "total_liability_cap": frozenset({"cap_present", "rates"}),
    "external_zero_value": frozenset({"value"}),
    "warranty_duration": frozenset(
        {"clause_present", "duration_months", "start_point_clear"}
    ),
    "delivery_reference": frozenset({"items"}),
    "daily_penalty_rate": frozenset({"rates", "semantic_high"}),
    "grace_period": frozenset({"periods"}),
    "additional_compensation": frozenset({"rates", "uncapped"}),
}

DETERMINISTIC_RULE_TIERS: dict[str, frozenset[str]] = {
    "sales_daily_penalty_with_amount": frozenset(
        {"passed", "high", "semantic_high", "excessive", "veto"}
    ),
    "sales_daily_penalty_rate": frozenset(
        {"passed", "high", "semantic_high", "excessive", "veto"}
    ),
    "small_contract_full_payment": frozenset({"hit", "not_applicable"}),
    "warranty_security_amount": frozenset({"passed", "partial", "severe", "veto"}),
    "total_liability_cap": frozenset({"passed", "veto"}),
    "external_zero_value": frozenset({"hit", "not_applicable"}),
    "warranty_duration": frozenset({"passed", "attention", "non_compliant"}),
    "delivery_reference": frozenset({"passed", "deviation", "severe"}),
    "daily_penalty_rate": frozenset(
        {"passed", "high", "semantic_high", "excessive"}
    ),
    "grace_period": frozenset({"passed", "short", "too_short"}),
    "additional_compensation": frozenset({"passed", "high", "excessive"}),
}

DETERMINISTIC_RULE_NULLABLE_INPUTS: dict[str, frozenset[str]] = {
    "sales_daily_penalty_with_amount": frozenset({"contract_amount_cny"}),
    "small_contract_full_payment": frozenset(
        {"amount_cny", "full_payment_before_pickup"}
    ),
    "warranty_security_amount": frozenset({"amount_cny"}),
    "warranty_duration": frozenset({"duration_months"}),
}


@dataclass(frozen=True)
class DeterministicTier:
    tier: str | None
    hint: str | None = None


def resolve_deterministic_tier(
    rule: dict[str, Any], facts: dict[str, Any]
) -> DeterministicTier:
    kind = rule["kind"]
    inputs = _selected_inputs(rule, facts)
    values = {name: _get_path(facts, path) for name, path in inputs.items()}
    if kind == "sales_daily_penalty_with_amount":
        return _sales_daily_penalty_with_amount(values)
    if kind == "sales_daily_penalty_rate":
        return _daily_penalty_rate(values, veto_threshold=0.01)
    if kind == "small_contract_full_payment":
        return _small_contract_full_payment(values)
    if kind == "warranty_security_amount":
        return _warranty_security_amount(values)
    if kind == "total_liability_cap":
        return _total_liability_cap(values)
    if kind == "external_zero_value":
        value = values.get("value")
        if not _is_number(value) or value < 0:
            return _uncertain("外部数值缺失或无效，本项不否决")
        return DeterministicTier("hit" if value == 0 else "not_applicable")
    if kind == "warranty_duration":
        return _warranty_duration(values)
    if kind == "delivery_reference":
        return _delivery_reference(values)
    if kind == "daily_penalty_rate":
        return _daily_penalty_rate(values)
    if kind == "grace_period":
        return _grace_period(values)
    if kind == "additional_compensation":
        return _additional_compensation(values)
    return DeterministicTier(None, "不支持的确定性判档规则")


def _selected_inputs(
    rule: dict[str, Any], facts: dict[str, Any]
) -> dict[str, str]:
    for override in rule.get("input_overrides", []):
        if _condition_matches(override["when"], facts):
            return override["inputs"]
    return rule["inputs"]


def _warranty_duration(values: dict[str, Any]) -> DeterministicTier:
    present = values.get("clause_present")
    months = values.get("duration_months")
    start_clear = values.get("start_point_clear")
    if not isinstance(present, bool):
        return _uncertain("质保条款是否存在不是布尔值")
    if present is False:
        return DeterministicTier("non_compliant")
    if months is None:
        return DeterministicTier("attention")
    if not _is_number(months) or months <= 0:
        return _uncertain("质保期限月数必须为正数或 null")
    if not isinstance(start_clear, bool):
        return _uncertain("质保起算点是否明确不是布尔值")
    if months > 60:
        return DeterministicTier("non_compliant")
    if months <= 24 and start_clear:
        return DeterministicTier("passed")
    return DeterministicTier("attention")


def _delivery_reference(values: dict[str, Any]) -> DeterministicTier:
    items = values.get("items")
    if not isinstance(items, list):
        return _uncertain("交货期明细必须为数组")
    if not items:
        return DeterministicTier("severe")
    covered_count = 0
    deviation_found = False
    for index, item in enumerate(items):
        if not isinstance(item, dict):
            return _uncertain(f"交货期明细第 {index + 1} 项必须为对象")
        days = item.get("delivery_days")
        if days is None:
            return DeterministicTier("severe")
        if not _is_number(days) or days <= 0:
            return _uncertain(f"交货期明细第 {index + 1} 项天数必须为正数")
        reference = _delivery_range(item)
        if reference is None:
            continue
        covered_count += 1
        minimum, maximum = reference
        if not minimum <= float(days) <= maximum:
            deviation_found = True
    if covered_count == 0:
        return _uncertain("货物类型或规格不在交货期参考表内")
    return DeterministicTier("deviation" if deviation_found else "passed")


def _delivery_range(item: dict[str, Any]) -> tuple[float, float] | None:
    product_type = item.get("product_type")
    specification = item.get("specification")
    if not isinstance(product_type, str) or not isinstance(specification, str):
        return None
    if product_type == "box_substation" and specification == "switchgear":
        quantity = item.get("quantity")
        if (
            not _is_number(quantity)
            or quantity <= 0
            or not float(quantity).is_integer()
        ):
            return None
        if quantity <= 5:
            return 30, 35
        if quantity <= 10:
            return 35, 40
        return 40, 45
    return DELIVERY_REFERENCE_RANGES.get((product_type, specification))


def _sales_daily_penalty_with_amount(values: dict[str, Any]) -> DeterministicTier:
    rates = values.get("rates")
    if not isinstance(rates, list):
        return _uncertain("日违约金明细必须为数组")
    converted = []
    for rate in rates:
        if not isinstance(rate, dict):
            return _uncertain("日违约金明细项必须为对象")
        if rate.get("unit") != "cny_per_day":
            converted.append(rate)
            continue
        amount = rate.get("value")
        if not _is_number(amount) or amount < 0:
            return _uncertain("每日固定违约金金额必须为非负有限数值")
        total = values.get("contract_amount_cny")
        if not _is_number(total) or total <= 0:
            return _uncertain("固定金额日违约金缺少有效合同总价，无法换算日费率，本项未自动扣分或否决")
        converted.append({"value": amount / total, "unit": "decimal"})
    return _daily_penalty_rate(
        {"rates": converted, "semantic_high": values.get("semantic_high")},
        veto_threshold=0.01,
    )


def _daily_penalty_rate(
    values: dict[str, Any], *, veto_threshold: float | None = None
) -> DeterministicTier:
    rates = values.get("rates")
    semantic_high = values.get("semantic_high")
    if not isinstance(rates, list) or not isinstance(semantic_high, bool):
        return _uncertain("日违约金费率明细或语义高风险标记格式错误")
    normalized = _normalized_rates(rates, allow_permyriad=True)
    if normalized is None:
        return _uncertain("日违约金费率明细格式错误")
    if not normalized:
        return DeterministicTier("semantic_high" if semantic_high else "passed")
    maximum = max(normalized)
    if veto_threshold is not None and maximum >= veto_threshold:
        return DeterministicTier("veto")
    if maximum <= 0.0005:
        return DeterministicTier("passed")
    if maximum < 0.005:
        return DeterministicTier("high")
    return DeterministicTier("excessive")


def _warranty_security_amount(values: dict[str, Any]) -> DeterministicTier:
    arranged = values.get("arranged")
    amount = values.get("amount_cny")
    if not isinstance(arranged, bool):
        return _uncertain("是否约定质保金或保函无法判定")
    if arranged:
        if not _is_number(amount) or amount < 0:
            return _uncertain("质保金人民币金额缺失或无效")
        if amount <= 10000:
            return DeterministicTier("veto")
    tier = values.get("arrangement_tier")
    if not isinstance(tier, str) or tier not in {"passed", "partial", "severe"}:
        return _uncertain("质保金安排档位缺失或无效")
    return DeterministicTier(tier)


def _small_contract_full_payment(values: dict[str, Any]) -> DeterministicTier:
    amount = values.get("amount_cny")
    prepaid = values.get("full_payment_before_pickup")
    if prepaid is True:
        return DeterministicTier("not_applicable")
    if not _is_number(amount) or amount < 0:
        return _uncertain("合同人民币金额缺失或无效")
    if amount > 100000:
        return DeterministicTier("not_applicable")
    if not isinstance(prepaid, bool):
        return _uncertain("是否全款提货无法判定")
    return DeterministicTier("hit")


def _total_liability_cap(values: dict[str, Any]) -> DeterministicTier:
    present = values.get("cap_present")
    if present is False:
        return DeterministicTier("veto")
    rates = values.get("rates")
    if present is not True or not isinstance(rates, list):
        return _uncertain("违约责任累计上限缺失或无效")
    normalized = _normalized_rates(rates, allow_permyriad=True)
    if not normalized:
        return _uncertain("无法确定违约责任累计上限比例")
    return DeterministicTier("veto" if max(normalized) > 0.25 else "passed")


def _grace_period(values: dict[str, Any]) -> DeterministicTier:
    periods = values.get("periods")
    if not isinstance(periods, list):
        return _uncertain("解除宽限期明细必须为数组")
    if not periods:
        return DeterministicTier("too_short")
    days: list[float] = []
    factors = {"day": 1, "week": 7, "month": 30}
    for period in periods:
        if not isinstance(period, dict):
            return _uncertain("解除宽限期明细项必须为对象")
        value = period.get("value")
        unit = period.get("unit")
        if (
            not _is_number(value) or value < 0
            or not isinstance(unit, str) or unit not in factors
        ):
            return _uncertain("解除宽限期数值或单位格式错误")
        days.append(float(value) * factors[unit])
    shortest = min(days)
    if shortest >= 30:
        return DeterministicTier("passed")
    if shortest >= 7:
        return DeterministicTier("short")
    return DeterministicTier("too_short")


def _additional_compensation(values: dict[str, Any]) -> DeterministicTier:
    rates = values.get("rates")
    uncapped = values.get("uncapped")
    if not isinstance(rates, list) or not isinstance(uncapped, bool):
        return _uncertain("解除另赔比例明细或无上限标记格式错误")
    if uncapped:
        return DeterministicTier("excessive")
    normalized = _normalized_rates(rates, allow_permyriad=False)
    if normalized is None:
        return _uncertain("解除另赔比例明细格式错误")
    if not normalized:
        return DeterministicTier("passed")
    maximum = max(normalized)
    if maximum <= 0.1:
        return DeterministicTier("passed")
    if maximum <= 0.2:
        return DeterministicTier("high")
    return DeterministicTier("excessive")


def _normalized_rates(
    rates: list[Any], *, allow_permyriad: bool
) -> list[float] | None:
    factors = {"decimal": 1, "percent": 0.01, "permille": 0.001}
    if allow_permyriad:
        factors["permyriad"] = 0.0001
    normalized: list[float] = []
    for rate in rates:
        if not isinstance(rate, dict):
            return None
        value = rate.get("value")
        unit = rate.get("unit")
        if (
            not _is_number(value) or value < 0
            or not isinstance(unit, str) or unit not in factors
        ):
            return None
        normalized.append(float(value) * factors[unit])
    return normalized


def _condition_matches(condition: dict[str, Any], facts: dict[str, Any]) -> bool:
    return _get_path(facts, condition["fact_path"]) == condition["equals"]


def _get_path(payload: dict[str, Any], path: Any) -> Any:
    if not isinstance(path, str) or not path:
        return None
    current: Any = payload
    for part in path.split("."):
        if not isinstance(current, dict) or part not in current:
            return None
        current = current[part]
    return current


def _is_number(value: Any) -> bool:
    return (
        not isinstance(value, bool)
        and isinstance(value, (int, float))
        and math.isfinite(value)
    )


def _uncertain(hint: str) -> DeterministicTier:
    return DeterministicTier(None, hint)

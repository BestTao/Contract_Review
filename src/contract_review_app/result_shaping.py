from __future__ import annotations

import copy
from typing import Any


def _num(value: Any, default: float = 0.0) -> float:
    try:
        if isinstance(value, bool):
            return default
        return float(value)
    except (TypeError, ValueError):
        return default


def _list(value: Any) -> list[Any]:
    return value if isinstance(value, list) else []


def _map(value: Any) -> dict[str, Any]:
    return value if isinstance(value, dict) else {}


def _iter_subchecks(raw: dict[str, Any]):
    for module in _list(raw.get("modules")):
        module = _map(module)
        for item in _list(module.get("items")):
            item = _map(item)
            for sub in _list(item.get("subchecks")):
                yield module, item, _map(sub)


def _status_display(status: Any) -> str:
    if status is None:
        return ""
    upper = str(status).upper()
    return {
        "SKIP": "不适用（未触发）",
        "AUTO": "已判定",
        "UNCERTAIN": "未判定",
    }.get(upper, str(status))


def item_level_adjustments(raw: dict[str, Any]) -> list[dict[str, Any]]:
    """Reproduce the original service's disclosure of item-level deductions."""
    out: list[dict[str, Any]] = []
    for module in _list(raw.get("modules")):
        module = _map(module)
        for item in _list(module.get("items")):
            item = _map(item)
            item_max = _num(item.get("max_score"))
            item_score = _num(item.get("score"))
            raw_deduct = item.get("deducted_score")
            item_deduct = item_max - item_score if raw_deduct is None else _num(raw_deduct)
            sub_sum = 0.0
            sub_max_sum = 0.0
            sub_ids: list[str] = []
            for sub in _list(item.get("subchecks")):
                sub = _map(sub)
                sub_sum += _num(sub.get("deducted_score"))
                sub_max_sum += _num(sub.get("max_score"))
                if sub.get("subcheck_id") is not None:
                    sub_ids.append(str(sub["subcheck_id"]))
            delta = item_deduct - sub_sum
            max_delta = item_max - sub_max_sum
            if abs(delta) <= 0.0001 and abs(max_delta) <= 0.0001:
                continue
            out.append(
                {
                    "module_id": module.get("module_id"),
                    "module_name": module.get("module_name"),
                    "item_id": item.get("item_id"),
                    "item_name": item.get("item_name"),
                    "item_deducted_score": item_deduct,
                    "subcheck_deduction_total": sub_sum,
                    "item_level_deduction": delta,
                    "item_max_score": item_max,
                    "subcheck_max_score_total": sub_max_sum,
                    "item_level_max_score": max_delta,
                    "subcheck_ids": sub_ids,
                    "source": "item_level",
                    "reason": (
                        "item-level deduction/max differs from the sum of its subchecks; "
                        "disclosed without changing any score"
                    ),
                }
            )
    return out


def derive_risk_findings(raw: dict[str, Any]) -> list[dict[str, Any]]:
    findings: list[dict[str, Any]] = []
    for module, item, sub in _iter_subchecks(raw):
        deducted = _num(sub.get("deducted_score"))
        veto = bool(sub.get("veto"))
        if deducted <= 0 and not veto:
            continue
        report_text = _map(sub.get("report_text"))
        findings.append(
            {
                "rule_id": sub.get("subcheck_id"),
                "rule_name": sub.get("subcheck_name"),
                "module_id": module.get("module_id"),
                "module": module.get("module_name"),
                "item_id": item.get("item_id"),
                "item": item.get("item_name"),
                "status": sub.get("status"),
                "risk_level": sub.get("risk_level"),
                "deducted_score": sub.get("deducted_score"),
                "deduction_tier": sub.get("deduction_tier"),
                "deduction_condition": sub.get("deduction_condition"),
                "veto": veto,
                "risk_text": report_text.get("risk"),
                "recommendation": report_text.get("recommendation"),
                "evidence": sub.get("evidence"),
            }
        )
    severity = {
        "极高": 5, "high": 4, "高": 3, "中": 2, "低": 1,
        "极高风险": 5, "高风险": 3, "需关注": 2, "中风险": 2, "低风险": 1,
    }
    findings.sort(
        key=lambda row: (
            _num(row.get("deducted_score")),
            severity.get(str(row.get("risk_level") or ""), 0),
        ),
        reverse=True,
    )
    return findings


def build_subcheck_appendix(raw: dict[str, Any]) -> list[dict[str, Any]]:
    adjustments = {
        (str(item.get("module_id") or ""), str(item.get("item_id") or "")): item
        for item in item_level_adjustments(raw)
    }
    out: list[dict[str, Any]] = []
    for module, item, sub in _iter_subchecks(raw):
        deducted = _num(sub.get("deducted_score"))
        veto = bool(sub.get("veto"))
        hit = deducted > 0 or veto
        report_text = _map(sub.get("report_text"))
        out.append(
            {
                "module_id": module.get("module_id"),
                "module_name": module.get("module_name"),
                "item_id": item.get("item_id"),
                "item_name": item.get("item_name"),
                "subcheck_id": sub.get("subcheck_id"),
                "subcheck_name": sub.get("subcheck_name"),
                "hit_tier": sub.get("deduction_tier") if hit else "--",
                "tier_condition": sub.get("deduction_condition") if hit else "--",
                "risk_level": sub.get("risk_level") if hit else "--",
                "deducted_score": sub.get("deducted_score"),
                "remaining_score": sub.get("score"),
                "max_score": sub.get("max_score"),
                "enabled": True,
                "status": sub.get("status"),
                "status_display": _status_display(sub.get("status")),
                "evidence": sub.get("evidence"),
                "risk_text": report_text.get("risk") if hit else None,
                "recommendation": report_text.get("recommendation") if hit else None,
                "veto": veto,
                "is_hit": hit,
                "row_type": "subcheck",
                "source": "subcheck",
            }
        )
        key = (str(module.get("module_id") or ""), str(item.get("item_id") or ""))
        adjustment = adjustments.get(key)
        if adjustment and abs(_num(adjustment.get("item_level_deduction"))) > 0.0001:
            deduction = _num(adjustment.get("item_level_deduction"))
            max_delta = _num(adjustment.get("item_level_max_score"))
            out.append(
                {
                    "module_id": module.get("module_id"),
                    "module_name": module.get("module_name"),
                    "item_id": item.get("item_id"),
                    "item_name": item.get("item_name"),
                    "subcheck_id": f"{item.get('item_id')}.item_level",
                    "subcheck_name": "分项级独立扣分（未拆分到子项）",
                    "hit_tier": "--",
                    "tier_condition": "--",
                    "risk_level": "--",
                    "deducted_score": deduction,
                    "remaining_score": max(0.0, max_delta - deduction),
                    "max_score": max_delta,
                    "enabled": True,
                    "status": "ITEM_LEVEL",
                    "status_display": "分项级独立扣分（非子项）",
                    "evidence": [],
                    "risk_text": None,
                    "recommendation": None,
                    "veto": False,
                    "is_hit": True,
                    "row_type": "item_level_deduction",
                    "source": "item_level",
                    "covered_subcheck_ids": adjustment.get("subcheck_ids", []),
                    "original_item_deducted_score": adjustment.get("item_deducted_score"),
                    "original_item_max_score": adjustment.get("item_max_score"),
                    "subcheck_deduction_total": adjustment.get("subcheck_deduction_total"),
                    "subcheck_max_score_total": adjustment.get("subcheck_max_score_total"),
                    "note": "分项级扣分未拆分到子项；单列披露，不进入风险发现清单，不改数值。",
                }
            )
    return out


def risk_finding_summary(
    raw: dict[str, Any], findings: list[dict[str, Any]]
) -> dict[str, Any]:
    finding_total = sum(_num(row.get("deducted_score")) for row in findings)
    module_total = 0.0
    for module in _list(raw.get("modules")):
        module = _map(module)
        if str(module.get("module_type") or "").lower() == "scoring":
            module_total += _num(module.get("max_score")) - _num(module.get("score"))
    max_score = _num(raw.get("max_score"))
    before_veto = raw.get("raw_score_before_veto")
    score_total = max_score - _num(before_veto if before_veto is not None else raw.get("score"))
    adjustments = item_level_adjustments(raw)
    deduction_adjustments = [
        row for row in adjustments if abs(_num(row.get("item_level_deduction"))) > 0.0001
    ]
    max_score_mismatches = [
        row
        for row in adjustments
        if abs(_num(row.get("item_level_max_score"))) > 0.0001
        and abs(_num(row.get("item_level_deduction"))) <= 0.0001
    ]
    item_level_total = sum(_num(row.get("item_level_deduction")) for row in deduction_adjustments)
    appendix_total = finding_total + item_level_total
    diff = module_total - finding_total
    appendix_diff = appendix_total - module_total
    mismatches = [dict(row, delta=row.get("item_level_deduction")) for row in deduction_adjustments]
    return {
        "finding_deduction_total": finding_total,
        "item_level_deduction_total": item_level_total,
        "appendix_deduction_total": appendix_total,
        "module_deduction_total": module_total,
        "score_deduction_total": score_total,
        "difference": diff,
        "appendix_difference": appendix_diff,
        "appendix_difference_score": appendix_total - score_total,
        "consistent": abs(diff) <= 0.0001 and abs(score_total - module_total) <= 0.0001,
        "appendix_consistent": abs(appendix_diff) <= 0.0001
        and abs(appendix_total - score_total) <= 0.0001,
        "item_level_deductions": deduction_adjustments,
        "deduction_mismatches": mismatches,
        "max_score_mismatches": max_score_mismatches,
        "finding_count": len(findings),
    }


def build_contract_metadata(manifest: dict[str, Any]) -> dict[str, Any]:
    documents = []
    for document in _list(manifest.get("documents")):
        document = _map(document)
        documents.append(
            {
                "document_id": document.get("document_id"),
                "file_name": document.get("file_name"),
                "document_type": document.get("document_type"),
                "title": document.get("title"),
                "summary": document.get("semantic_summary") or document.get("summary"),
                "topics": document.get("topics", []),
                "parties": document.get("parties", []),
            }
        )
    return {
        "contract_id": manifest.get("contract_id"),
        "documents": documents,
        "document_count": len(documents),
    }


def build_derived_fields(raw: dict[str, Any]) -> dict[str, Any]:
    findings = derive_risk_findings(raw)
    appendix = build_subcheck_appendix(raw)
    summary = risk_finding_summary(raw, findings)
    return {
        "risk_findings": findings,
        "subcheck_appendix": appendix,
        "risk_finding_summary": summary,
    }


def with_item_level_fields(raw: dict[str, Any]) -> dict[str, Any]:
    """Return a copy with the original service's additive item-level fields."""
    result = copy.deepcopy(raw)
    for adjustment in item_level_adjustments(result):
        for module in _list(result.get("modules")):
            if _map(module).get("module_id") != adjustment.get("module_id"):
                continue
            for item in _list(_map(module).get("items")):
                if _map(item).get("item_id") != adjustment.get("item_id"):
                    continue
                if abs(_num(adjustment.get("item_level_deduction"))) > 0.0001:
                    item["item_level_deduction"] = adjustment["item_level_deduction"]
                if abs(_num(adjustment.get("item_level_max_score"))) > 0.0001:
                    item["item_level_max_score"] = adjustment["item_level_max_score"]
                item["item_level_note"] = (
                    "上游分项级独立扣分未拆分到子项，详见 subcheck_appendix / risk_finding_summary。"
                )
    return result

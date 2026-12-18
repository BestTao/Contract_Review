from __future__ import annotations

from copy import deepcopy
from typing import Any

from contract_mcp.review_external_facts import AVAILABLE_EXTERNAL_STATUSES


DISPLAY_BINDING_KINDS = {
    "subcheck_projection",
    "external_records",
    "review_strategy",
    "checklist",
}


class ReviewDisplayComposer:
    """Materialize display modules after all scoring modules are available."""

    def __init__(
        self,
        spec: dict[str, Any],
        scored_modules: dict[str, dict[str, Any]],
        external_facts: dict[str, Any],
    ) -> None:
        self._spec = spec
        self._scored_modules = scored_modules
        self._external_facts = external_facts

    def compose_modules(self) -> list[dict[str, Any]]:
        modules = [
            self._scored_modules[module_spec["module_id"]]
            if module_spec["module_type"] == "scoring"
            else self._compose_display_module(module_spec)
            for module_spec in self._spec["modules"]
        ]
        self._attach_display_references(modules)
        return modules

    def _compose_display_module(self, module_spec: dict[str, Any]) -> dict[str, Any]:
        items = [self._compose_display_item(item) for item in module_spec["items"]]
        return {
            "module_id": module_spec["module_id"],
            "module_name": module_spec["module_name"],
            "module_type": "display",
            "score": 0.0,
            "max_score": 0.0,
            "risk_level": "合规",
            "report_visibility": module_spec.get("report_visibility", "default"),
            "score_credits": [],
            "report_groups": [],
            "items": items,
            "vetoes": [],
            "uncertain_subchecks": [],
        }

    def _compose_display_item(self, item_spec: dict[str, Any]) -> dict[str, Any]:
        subchecks = [
            self._compose_display_subcheck(subcheck)
            for subcheck in item_spec["subchecks"]
        ]
        return {
            "item_id": item_spec["item_id"],
            "item_name": item_spec["item_name"],
            "aggregation": item_spec["aggregation"],
            "report_group": item_spec.get("report_group"),
            "report_group_name": item_spec.get("report_group_name"),
            "score": 0.0,
            "earned_score": 0.0,
            "max_score": 0.0,
            "deducted_score": 0.0,
            "veto": False,
            "subchecks": subchecks,
        }

    def _compose_display_subcheck(self, subcheck_spec: dict[str, Any]) -> dict[str, Any]:
        binding = subcheck_spec.get("display_binding")
        if not isinstance(binding, dict):
            return _display_subcheck_result(
                subcheck_spec, "SKIP", "展示项未启用", None
            )
        kind = binding["kind"]
        if kind == "subcheck_projection":
            return self._projection_result(subcheck_spec, binding)
        if kind == "external_records":
            data, status, hint = self._external_records_data(binding)
            return _display_subcheck_result(subcheck_spec, status, hint, data)
        if kind == "review_strategy":
            return _display_subcheck_result(
                subcheck_spec, "AUTO", None, self._review_strategy_data()
            )
        if kind == "checklist":
            return _display_subcheck_result(
                subcheck_spec,
                "AUTO",
                None,
                {"rows": self._checklist_rows()},
            )
        return _display_subcheck_result(subcheck_spec, "SKIP", "展示项未启用", None)

    def _projection_result(
        self, subcheck_spec: dict[str, Any], binding: dict[str, Any]
    ) -> dict[str, Any]:
        source_id = binding["source_subcheck_id"]
        source = self._scored_subcheck(source_id)
        if source is None:
            return _display_subcheck_result(
                subcheck_spec,
                "SKIP",
                f"来源子项 {source_id} 不存在",
                {"source_subcheck_id": source_id, "status": "SKIP"},
            )
        data = {
            "source_subcheck_id": source_id,
            "status": source["status"],
            "tier": source.get("tier"),
            "deducted_score": source["deducted_score"],
            "deduction_tier": source.get("deduction_tier"),
            "deduction_condition": source.get("deduction_condition"),
            "veto": source["veto"],
            "hint": source.get("hint"),
            "evidence": deepcopy(source.get("evidence", [])),
        }
        return _display_subcheck_result(subcheck_spec, "AUTO", None, data)

    def _external_records_data(
        self, binding: dict[str, Any]
    ) -> tuple[dict[str, Any], str, str | None]:
        source_name = binding["external_source"]
        source = self._external_facts.get(source_name)
        raw_data = source.get("data") if isinstance(source, dict) else None
        data_fields = raw_data if isinstance(raw_data, dict) else {}
        if not isinstance(source, dict) or source.get("status") not in AVAILABLE_EXTERNAL_STATUSES:
            message = source.get("message") if isinstance(source, dict) else None
            return (
                {
                    "state": "unavailable",
                    "source_status": source.get("status") if isinstance(source, dict) else None,
                    "source": source.get("source") if isinstance(source, dict) else None,
                    "message": message,
                    "checked_at": data_fields.get("checked_at"),
                    "tier": None,
                    "hit": None,
                    "decision_basis": deepcopy(data_fields.get("decision_basis", [])),
                    "records": [],
                },
                "SKIP",
                "展示数据暂不可用",
            )
        facts = source.get("facts") if isinstance(source.get("facts"), dict) else {}
        if isinstance(raw_data, list):
            records = deepcopy(raw_data)
            data_fields = {}
        elif isinstance(raw_data, dict):
            raw_records = raw_data.get("records")
            records = deepcopy(raw_records) if isinstance(raw_records, list) else [deepcopy(raw_data)]
            data_fields = {
                key: deepcopy(value)
                for key, value in raw_data.items()
                if key != "records"
            }
        else:
            records = []
            data_fields = {}
        display_data = {
            "state": "records" if records else "empty",
            "source_status": source.get("status"),
            "source": source.get("source"),
            "message": source.get("message"),
            "checked_at": data_fields.get("checked_at"),
            "tier": facts.get("tier", facts.get("litigation_tier")),
            "hit": facts.get("hit"),
            "decision_basis": data_fields.get("decision_basis")
            or _default_external_decision_basis(source_name, facts),
            "records": records,
        }
        for key in ("page_complete", "unique_case_count_3y", "unique_case_count_5y"):
            if key in data_fields:
                display_data[key] = data_fields[key]
        return display_data, "AUTO", None

    def _review_strategy_data(self) -> dict[str, Any]:
        applies_to = self._spec["applies_to"]
        contract_type = applies_to["contract_type"]
        data: dict[str, Any] = {
            "contract_type": contract_type,
            "our_role": applies_to["our_role"],
            "external_check_target": applies_to["external_check_target"],
            "strategy_notes": self._strategy_credit_notes(),
        }
        if contract_type != "sales":
            return data
        payment_history = self._external_facts.get("erp_payment_history")
        customer_type = None
        if (
            isinstance(payment_history, dict)
            and payment_history.get("status") in AVAILABLE_EXTERNAL_STATUSES
            and isinstance(payment_history.get("facts"), dict)
            and payment_history["facts"].get("customer_type") in {"new", "old"}
        ):
            customer_type = payment_history["facts"]["customer_type"]
        data["customer_type"] = customer_type or "unknown"
        data["customer_type_source"] = (
            "erp_payment_history" if customer_type is not None else None
        )
        if customer_type == "new":
            data["strategy_notes"].append("新客户无履约数据，M3-03 视同 6/6")
        elif customer_type == "old":
            data["strategy_notes"].append("老客户按 ERP/CRM 履约与回款记录审查 M3-03")
        else:
            data["strategy_notes"].append("客户类型暂无法获取，M3-03 按现有事实状态处理")
        return data

    def _strategy_credit_notes(self) -> list[str]:
        return [
            f"{credit['credit_id']}：{float(credit['score'])} 分（{credit['reason']}）"
            for module in self._spec["modules"]
            if module["module_type"] == "scoring"
            for credit in module.get("score_credits", [])
            if credit.get("report_visibility", "strategy_only") != "hidden"
        ]

    def _checklist_rows(self) -> list[dict[str, Any]]:
        rows: list[dict[str, Any]] = []
        for module_spec in self._spec["modules"]:
            if module_spec["module_type"] != "scoring":
                continue
            module = self._scored_modules[module_spec["module_id"]]
            item_results = {item["item_id"]: item for item in module["items"]}
            for item_spec in module_spec["items"]:
                item_result = item_results[item_spec["item_id"]]
                subcheck_results = {
                    subcheck["subcheck_id"]: subcheck
                    for subcheck in item_result["subchecks"]
                }
                for subcheck_spec in item_spec["subchecks"]:
                    if not subcheck_spec.get("include_in_z6", True):
                        continue
                    subcheck = subcheck_results.get(subcheck_spec["subcheck_id"])
                    rows.append(
                        _checklist_scoring_row(
                            module_spec,
                            item_spec,
                            item_result,
                            subcheck_spec,
                            subcheck,
                        )
                    )
        rows.extend(self._checklist_display_rows())
        return rows

    def _checklist_display_rows(self) -> list[dict[str, Any]]:
        rows: list[dict[str, Any]] = []
        for module_spec in self._spec["modules"]:
            if module_spec["module_type"] != "display":
                continue
            for item_spec in module_spec["items"]:
                for subcheck_spec in item_spec["subchecks"]:
                    binding = subcheck_spec.get("display_binding")
                    if not isinstance(binding, dict) or binding.get("kind") != "external_records":
                        continue
                    if not binding.get("include_in_z6", False):
                        continue
                    data, status, hint = self._external_records_data(binding)
                    rows.append(
                        {
                            "kind": "display_reference",
                            "module_id": module_spec["module_id"],
                            "item_id": item_spec["item_id"],
                            "item_name": item_spec["item_name"],
                            "subcheck_id": subcheck_spec["subcheck_id"],
                            "subcheck_name": subcheck_spec["subcheck_name"],
                            "status": status,
                            "tier": None,
                            "deduction_tier": None,
                            "deduction_condition": None,
                            "item_score": 0.0,
                            "item_max_score": 0.0,
                            "deducted_score": 0.0,
                            "veto": False,
                            "hint": hint,
                            "display_state": data["state"],
                        }
                    )
        return rows

    def _attach_display_references(self, modules: list[dict[str, Any]]) -> None:
        for module_spec in self._spec["modules"]:
            if module_spec["module_type"] != "display":
                continue
            for item_spec in module_spec["items"]:
                for subcheck_spec in item_spec["subchecks"]:
                    binding = subcheck_spec.get("display_binding")
                    if not isinstance(binding, dict) or binding.get("kind") != "external_records":
                        continue
                    target_id = binding.get("embed_target_subcheck_id")
                    if not isinstance(target_id, str):
                        continue
                    target = _result_subcheck(modules, target_id)
                    if target is None:
                        continue
                    data, status, hint = self._external_records_data(binding)
                    target.setdefault("display_references", []).append(
                        {
                            "item_id": item_spec["item_id"],
                            "item_name": item_spec["item_name"],
                            "subcheck_id": subcheck_spec["subcheck_id"],
                            "subcheck_name": subcheck_spec["subcheck_name"],
                            "status": status,
                            "hint": hint,
                            "display_data": data,
                        }
                    )

    def _scored_subcheck(self, subcheck_id: str) -> dict[str, Any] | None:
        return _result_subcheck(list(self._scored_modules.values()), subcheck_id)


def _display_subcheck_result(
    subcheck_spec: dict[str, Any],
    status: str,
    hint: str | None,
    display_data: Any,
) -> dict[str, Any]:
    return {
        "subcheck_id": subcheck_spec["subcheck_id"],
        "subcheck_name": subcheck_spec["subcheck_name"],
        "score_mode": "display_only",
        "rule_type": subcheck_spec["rule_type"],
        "status": status,
        "tier": None,
        "confidence": 1.0 if status == "AUTO" else None,
        "score": 0.0,
        "max_score": 0.0,
        "deducted_score": 0.0,
        "deduction_tier": None,
        "deduction_condition": None,
        "veto": False,
        "risk_level": "none",
        "hint": hint,
        "evidence": [],
        "report_text": subcheck_spec.get("report_text", {}),
        "show_when_zero": False,
        "include_in_z6": bool(subcheck_spec.get("include_in_z6", False)),
        "display_data": display_data,
    }


def _default_external_decision_basis(
    source_name: str, facts: dict[str, Any]
) -> list[str]:
    if source_name == "enforcement_records":
        return {
            "none": ["全量查询后无可计分被执行记录"],
            "historical": ["仅存在历史已结案被执行记录"],
            "current": ["存在当前执行中或未结清被执行记录"],
        }.get(facts.get("tier"), [])
    if source_name == "dishonesty_records":
        return (
            ["存在当前有效失信被执行人记录"]
            if facts.get("hit") is True
            else ["全量查询后无当前有效失信记录"]
        )
    if source_name == "judgments":
        return {
            "none": ["近5年无涉诉记录"],
            "P1": ["存在重大或频繁涉诉情形"],
            "P2": ["涉诉记录均已结案、小额且无重大案由"],
            "fallback": ["存在涉诉记录，但分类字段不足或未满足 P1/P2"],
        }.get(facts.get("litigation_tier"), [])
    return []


def _checklist_scoring_row(
    module_spec: dict[str, Any],
    item_spec: dict[str, Any],
    item_result: dict[str, Any],
    subcheck_spec: dict[str, Any],
    subcheck: dict[str, Any] | None,
) -> dict[str, Any]:
    return {
        "kind": "scoring",
        "module_id": module_spec["module_id"],
        "item_id": item_spec["item_id"],
        "item_name": item_spec["item_name"],
        "subcheck_id": subcheck_spec["subcheck_id"],
        "subcheck_name": subcheck_spec["subcheck_name"],
        "status": subcheck["status"] if subcheck is not None else "SKIP",
        "tier": subcheck.get("tier") if subcheck is not None else None,
        "deduction_tier": (
            subcheck.get("deduction_tier") if subcheck is not None else None
        ),
        "deduction_condition": (
            subcheck.get("deduction_condition") if subcheck is not None else None
        ),
        "item_score": item_result["score"],
        "item_max_score": item_result["max_score"],
        "deducted_score": subcheck["deducted_score"] if subcheck is not None else 0.0,
        "veto": subcheck["veto"] if subcheck is not None else False,
        "hint": (
            subcheck.get("hint")
            if subcheck is not None
            else "同分项一票否决后未继续判定"
        ),
    }


def _result_subcheck(
    modules: list[dict[str, Any]], subcheck_id: str
) -> dict[str, Any] | None:
    for module in modules:
        for item in module["items"]:
            for subcheck in item["subchecks"]:
                if subcheck["subcheck_id"] == subcheck_id:
                    return subcheck
    return None

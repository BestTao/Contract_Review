from pathlib import Path
from typing import Any
from uuid import uuid4

from contract_mcp.errors import ValidationError
from contract_mcp.atomic_io import atomic_write_text
from contract_mcp.project_paths import workspace_root
from contract_mcp.review_context import resolve_review_path


class ContractReviewReportService:
    def __init__(self, workspace: Path | None = None) -> None:
        self._workspace = (workspace or workspace_root()).resolve()

    def render(self, arguments: dict[str, Any]) -> dict[str, Any]:
        result_path = resolve_review_path(
            arguments.get("result_path"), self._workspace, "result_path"
        )
        result = _load_result(result_path)
        markdown = _render_markdown(result)
        output_dir = self._workspace / "contract-review-mcp" / "review-report" / f"job_{uuid4().hex}"
        output_dir.mkdir(parents=True, exist_ok=False)
        report_path = output_dir / "合同审查报告.md"
        try:
            atomic_write_text(report_path, markdown)
        except Exception:
            output_dir.rmdir()
            raise
        return {
            "report_path": str(report_path),
            "format": "markdown",
            "summary": result["summary"],
        }


def _render_markdown(result: dict[str, Any]) -> str:
    lines = [
        "# 合同审查报告",
        "",
        "## 一、审查概况",
        "",
        f"- 合同标识：{result['contract_id']}",
        f"- 规则名称：{result.get('spec_display_name') or result['spec_name']}",
        f"- 审查状态：{result['status']}",
        f"- 综合得分：{result['score']}/{result['max_score']}",
        f"- 风险等级：{result['risk_level']}",
        f"- 是否最终评分：{'是' if result['score_is_final'] else '否'}",
        "",
        "## 二、审查策略",
        "",
    ]
    strategy = _display_subcheck_data(result, "Z5-01")
    applies_to = result.get("spec_applies_to")
    if isinstance(strategy, dict):
        lines.extend(
            [
                f"- 合同类型：{strategy.get('contract_type', '')}",
                f"- 我方角色：{strategy.get('our_role', '')}",
                f"- 外部核查对象：{strategy.get('external_check_target', '')}",
            ]
        )
        if "customer_type" in strategy:
            lines.append(f"- 客户类型：{strategy['customer_type']}")
        notes = strategy.get("strategy_notes")
        if isinstance(notes, list) and notes:
            lines.append("- 审查策略：")
            for note in notes:
                lines.append(f"  - {note}")
    else:
        if isinstance(applies_to, dict):
            lines.extend(
                [
                    f"- 合同类型：{applies_to.get('contract_type', '')}",
                    f"- 我方角色：{applies_to.get('our_role', '')}",
                    f"- 外部核查对象：{applies_to.get('external_check_target', '')}",
                ]
            )
        credits = [
            credit
            for module in result["modules"]
            for credit in module.get("score_credits", [])
            if credit.get("report_visibility") != "hidden"
        ]
        if credits:
            lines.append("- 固定计分项：")
            for credit in credits:
                lines.append(
                    f"  - {credit['credit_id']}：{credit['score']} 分（{credit['reason']}）"
                )
        else:
            lines.append("- 固定计分项：无")

    lines.extend([
        "",
        "## 三、模块得分",
        "",
        "| 模块 | 类型 | 得分 | 满分 |",
        "| --- | --- | ---: | ---: |",
    ])
    for module in result["modules"]:
        if module.get("report_visibility") == "hidden":
            continue
        lines.append(
            f"| {module['module_id']} {module['module_name']} | {module['module_type']} | "
            f"{module['score']} | {module['max_score']} |"
        )

    report_groups = [
        (module, group)
        for module in result["modules"]
        for group in module.get("report_groups", [])
    ]
    if report_groups:
        lines.extend(
            [
                "",
                "## 四、业务分组得分",
                "",
                "| 模块 | 分组 | 得分 | 满分 |",
                "| --- | --- | ---: | ---: |",
            ]
        )
        for module, group in report_groups:
            lines.append(
                f"| {module['module_id']} | {group['group_id']} {group['group_name']} | "
                f"{group['score']} | {group['max_score']} |"
            )

    lines.extend(["", "## 五、扣分及意见明细", ""])
    for module in result["modules"]:
        if module["module_type"] != "scoring":
            continue
        reference_lines = []
        lines.extend(["", f"### {module['module_id']} {module['module_name']}", ""])
        lines.extend([
            "| 分项 | 子项 | 状态 | 扣分档位 | 档位条件 | 扣分 | 否决 | 提示 | 整改建议 |",
            "| --- | --- | --- | --- | --- | ---: | --- | --- | --- |",
        ])
        for item in module["items"]:
            for subcheck in item["subchecks"]:
                if (
                    subcheck["deducted_score"] == 0
                    and not subcheck["veto"]
                    and subcheck["status"] == "AUTO"
                    and not subcheck.get("show_when_zero")
                ):
                    continue
                lines.append(
                    f"| {item['item_id']} {item['item_name']} | "
                    f"{subcheck['subcheck_id']} {subcheck['subcheck_name']} | "
                    f"{subcheck['status']} | {subcheck.get('deduction_tier') or ''} | "
                    f"{subcheck.get('deduction_condition') or ''} | "
                    f"{subcheck['deducted_score']} | {'是' if subcheck['veto'] else '否'} | "
                    f"{_hint_text(subcheck)} | {_recommendation_text(subcheck)} |"
                )
                for reference in subcheck.get("display_references", []):
                    reference_lines.append(
                        f"- {subcheck['subcheck_id']} 参考信息 · "
                        f"{reference['item_name']}：{_display_reference_text(reference)}"
                    )
        if reference_lines:
            lines.extend(["", *reference_lines])

    lines.extend(["", "## 六、一票否决项", ""])
    if result["vetoes"]:
        for veto in result["vetoes"]:
            lines.append(f"- {veto['subcheck_id']}：{veto['reason']}")
    else:
        lines.append("- 无")

    lines.extend(["", "## 七、无法自动判定提示", ""])
    if result["uncertain_subchecks"] or result["fact_gaps"]:
        for item in result["uncertain_subchecks"]:
            lines.append(f"- {item['subcheck_id']}：{item.get('hint') or '本项未自动扣分'}")
        for gap in result["fact_gaps"]:
            lines.append(f"- {_fact_gap_label(gap)}：{gap.get('reason', '事实缺口')}")
    else:
        lines.append("- 无")

    lines.extend(["", "## 八、展示项", ""])
    display_lines = []
    for module in result["modules"]:
        if (
            module["module_type"] != "display"
            or module.get("report_visibility") == "hidden"
        ):
            continue
        for item in module["items"]:
            if item["item_id"] in {"Z5", "Z6"}:
                continue
            for subcheck in item["subchecks"]:
                display_lines.extend(_display_subcheck_lines(item, subcheck))
    lines.extend(display_lines or ["- 无"])

    lines.extend(
        [
            "",
            "## 九、评分项全量核查清单",
            "",
            "| 分项 | 子项 | 状态 | 扣分档位 | 档位条件 | 扣分 |",
            "| --- | --- | --- | --- | --- | ---: |",
        ]
    )
    z6_data = _display_subcheck_data(result, "Z6-01")
    z6_rows = 0
    if isinstance(z6_data, dict) and isinstance(z6_data.get("rows"), list):
        for row in z6_data["rows"]:
            lines.append(
                f"| {row['item_id']} {row['item_name']} | "
                f"{row['subcheck_id']} {row['subcheck_name']} | "
                f"{row['status']} | {row.get('deduction_tier') or ''} | "
                f"{row.get('deduction_condition') or ''} | "
                f"{row['deducted_score']} |"
            )
            z6_rows += 1
    else:
        for module in result["modules"]:
            if module["module_type"] != "scoring":
                continue
            for item in module["items"]:
                for subcheck in item["subchecks"]:
                    if not subcheck.get("include_in_z6", True):
                        continue
                    lines.append(
                        f"| {item['item_id']} {item['item_name']} | "
                        f"{subcheck['subcheck_id']} {subcheck['subcheck_name']} | "
                        f"{subcheck['status']} | "
                        f"{subcheck.get('deduction_tier') or ''} | "
                        f"{subcheck.get('deduction_condition') or ''} | "
                        f"{subcheck['deducted_score']} |"
                    )
                    z6_rows += 1
    if z6_rows == 0:
        lines.append("| — | — | — | — | — | 0 |")

    lines.extend(["", "## 十、证据摘录", ""])
    evidence_lines = []
    seen_quotes: set[str] = set()
    for module in result["modules"]:
        if module.get("report_visibility") == "hidden":
            continue
        for item in module["items"]:
            for subcheck in item["subchecks"]:
                for evidence in subcheck.get("evidence", []):
                    quote = evidence.get("quote")
                    if isinstance(quote, str) and quote and quote not in seen_quotes:
                        seen_quotes.add(quote)
                        evidence_lines.append(f"- {quote}")
    lines.extend(evidence_lines or ["- 无"])
    return "\n".join(lines) + "\n"


def _hint_text(subcheck: dict[str, Any]) -> str:
    if subcheck.get("hint"):
        return str(subcheck["hint"])
    report_text = subcheck.get("report_text")
    if isinstance(report_text, dict) and isinstance(report_text.get("risk"), str):
        return report_text["risk"]
    return ""


def _recommendation_text(subcheck: dict[str, Any]) -> str:
    report_text = subcheck.get("report_text")
    if isinstance(report_text, dict) and isinstance(report_text.get("recommendation"), str):
        return report_text["recommendation"]
    return ""


def _display_data_text(value: Any) -> str:
    import json

    text = json.dumps(value, ensure_ascii=False, separators=(",", ":"))
    return text if len(text) <= 500 else text[:497] + "..."


def _display_subcheck_data(result: dict[str, Any], subcheck_id: str) -> Any:
    for module in result["modules"]:
        for item in module["items"]:
            for subcheck in item["subchecks"]:
                if subcheck["subcheck_id"] == subcheck_id:
                    return subcheck.get("display_data")
    return None


def _display_subcheck_lines(
    item: dict[str, Any], subcheck: dict[str, Any]
) -> list[str]:
    data = subcheck.get("display_data")
    if item["item_id"] == "Z4" and isinstance(data, list):
        if not data:
            return ["- Z4 行政处罚记录：未查询到"]
        return [
            "- Z4 行政处罚记录：",
            *[f"  - {_display_data_text(record)}" for record in data],
        ]
    if not isinstance(data, dict):
        return [f"- {item['item_id']} {item['item_name']}：{subcheck.get('hint') or '无'}"]
    if item["item_id"] == "Z1":
        summary = data.get("hint") or (
            "主体一致" if data.get("deducted_score") == 0 else "存在主体不一致风险"
        )
        return [
            f"- Z1 合同主体不一致风险：{summary}"
            f"（状态 {data.get('status', '')}，档位 {data.get('tier') or '无'}）"
        ]
    if item["item_id"] == "Z4":
        state = data.get("state")
        if state == "unavailable":
            return ["- Z4 行政处罚记录：暂无法获取"]
        records = data.get("records") if isinstance(data.get("records"), list) else []
        if not records:
            return ["- Z4 行政处罚记录：未查询到"]
        return [
            "- Z4 行政处罚记录：",
            *[f"  - {_display_data_text(record)}" for record in records],
        ]
    if item["item_id"] == "Z3":
        if data.get("state") == "unavailable":
            return [
                f"- Z3 {subcheck['subcheck_name']}：暂无法获取"
                f"（状态 {data.get('source_status') or 'unknown'}，"
                f"查询时间 {data.get('checked_at') or '未提供'}，"
                f"原因 {data.get('message') or '外部数据不可用'}）"
            ]
        lines = [
            f"- Z3 {subcheck['subcheck_name']}：状态 {data.get('source_status') or 'unknown'}，"
            f"查询时间 {data.get('checked_at') or '未提供'}，档位 {data.get('tier') or '无'}"
        ]
        if data.get("hit") is not None:
            lines[0] += f"，命中 {data['hit']}"
        count_3y = data.get("unique_case_count_3y")
        count_5y = data.get("unique_case_count_5y")
        if count_3y is not None or count_5y is not None:
            lines.append(
                f"  - 唯一案件数：近3年 {count_3y if count_3y is not None else '未提供'}，"
                f"近5年 {count_5y if count_5y is not None else '未提供'}"
            )
        basis = data.get("decision_basis")
        if isinstance(basis, list) and basis:
            lines.append(f"  - 判档依据：{'；'.join(str(item) for item in basis)}")
        records = data.get("records") if isinstance(data.get("records"), list) else []
        if not records:
            has_aggregate_hit = (
                data.get("tier") not in {None, "none"}
                or data.get("hit") is True
                or (isinstance(count_5y, int) and count_5y > 0)
            )
            lines.append(
                "  - 命中明细：上游未提供逐案明细"
                if has_aggregate_hit
                else "  - 命中明细：未查询到"
            )
        else:
            lines.append("  - 命中明细：")
            lines.extend(f"    - {_display_data_text(record)}" for record in records)
        return lines
    return [f"- {item['item_id']} {item['item_name']}：{_display_data_text(data)}"]


def _display_reference_text(reference: dict[str, Any]) -> str:
    data = reference.get("display_data")
    if not isinstance(data, dict) or data.get("state") == "unavailable":
        return "暂无法获取"
    records = data.get("records") if isinstance(data.get("records"), list) else []
    if not records:
        if (
            data.get("tier") not in {None, "none"}
            or data.get("hit") is True
            or (
                isinstance(data.get("unique_case_count_5y"), int)
                and data["unique_case_count_5y"] > 0
            )
        ):
            return "命中聚合判档，上游未提供逐案明细"
        return "未查询到"
    return "；".join(_display_data_text(record) for record in records)


def _fact_gap_label(gap: dict[str, Any]) -> str:
    domain = gap.get("domain") or "unknown_domain"
    task_id = gap.get("task_id") or "fact_gap"
    subcheck_ids = gap.get("subcheck_ids")
    if isinstance(subcheck_ids, list) and subcheck_ids:
        return f"{domain}/{task_id}（{', '.join(str(item) for item in subcheck_ids)}）"
    return f"{domain}/{task_id}"


def _load_result(path: Path) -> dict[str, Any]:
    import json

    try:
        result = json.loads(path.read_text(encoding="utf-8"))
    except json.JSONDecodeError as exc:
        raise ValidationError(f"review result must contain valid JSON: {path}") from exc
    if not isinstance(result, dict):
        raise ValidationError("review result must contain a JSON object.")
    if result.get("schema_version") != "3.1":
        raise ValidationError("review result must use schema_version 3.1.")
    required = {
        "contract_id",
        "spec_name",
        "status",
        "score",
        "max_score",
        "score_is_final",
        "risk_level",
        "vetoes",
        "uncertain_subchecks",
        "modules",
        "summary",
    }
    missing = required - set(result)
    if missing:
        raise ValidationError(f"review result is missing fields: {sorted(missing)}")
    return result

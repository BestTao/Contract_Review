from __future__ import annotations

import html
import re
import textwrap
from typing import Any


def compose_markdown_report(
    raw_report: str,
    *,
    contract_id: str,
    spec_name: str,
    decision_label: str,
    score: float,
    max_score: float,
    score_is_final: bool,
    veto_count: int,
    uncertain_count: int,
    fact_gap_count: int,
    reasons: list[str],
) -> str:
    details = re.sub(r"^\s*#\s*合同审查报告\s*\n", "", raw_report, count=1).lstrip()
    lines = [
        "# 合同审查报告",
        "",
        f"> **结论：{decision_label}**",
        "> 这是规则引擎预筛结果，不是法务终审意见。",
        "",
        "## 结论摘要",
        "",
        f"- 合同标识：{contract_id}",
        f"- 规则：{spec_name}",
        f"- 状态：{'最终' if score_is_final else '非最终'}",
        f"- 否决 {veto_count} 项；未判定 {uncertain_count} 项；事实缺口 {fact_gap_count} 项",
    ]
    if not score_is_final:
        lines.append(
            f"- 候选分（非最终，不能视为通过）：{score:g} / {max_score:g}"
        )
    if reasons:
        lines.append("- 阻断原因：" + ", ".join(reasons))
    if not score_is_final:
        lines.extend(
            [
                "",
                "> 注意：下方“规则引擎明细”里的“综合得分/风险等级”是规则引擎基于已提交事实计算的明细字段；"
                "存在未判定或事实缺口时，不能单独引用为审查通过结论。",
            ]
        )
    lines.extend(["", "## 规则引擎明细", "", details])
    return "\n".join(lines)


def _esc(value: Any) -> str:
    return html.escape(str(value if value is not None else ""), quote=True)


def _evidence_text(evidence: Any) -> str:
    if not isinstance(evidence, list):
        return ""
    quotes: list[str] = []
    for item in evidence[:3]:
        if isinstance(item, dict) and item.get("quote"):
            quote = str(item["quote"]).replace("\n", " ")
            if len(quote) > 160:
                quote = quote[:157] + "..."
            quotes.append(quote)
    return " / ".join(quotes)


def render_html_report(
    raw_result: dict[str, Any],
    *,
    job_id: str,
    contract_id: str,
    spec_name: str,
    decision: str,
    decision_label: str,
    reasons: list[str],
    score: float,
    max_score: float,
    score_is_final: bool,
    veto_count: int,
    uncertain_count: int,
    fact_gap_count: int,
    sensitive_word_scan: dict[str, Any] | None = None,
) -> str:
    """Render a standalone, dependency-free HTML report from the raw result."""
    modules = raw_result.get("modules") if isinstance(raw_result.get("modules"), list) else []
    vetoes = raw_result.get("vetoes") if isinstance(raw_result.get("vetoes"), list) else []
    fact_gaps = raw_result.get("fact_gaps") if isinstance(raw_result.get("fact_gaps"), list) else []
    status_class = (
        "rejected" if decision == "rejected_by_rules"
        else "cleared" if decision == "rule_check_cleared"
        else "review"
    )
    score_text = (
        f"{score:g} / {max_score:g}（最终）" if score_is_final
        else f"{score:g} / {max_score:g}（候选分，非最终）"
    )
    rows: list[str] = []
    for module in modules:
        if not isinstance(module, dict):
            continue
        rows.append(
            f"<h2>{_esc(module.get('module_id'))} · {_esc(module.get('module_name'))}"
            f" <span class='muted'>得分 {_esc(module.get('score'))} / {_esc(module.get('max_score'))}</span></h2>"
        )
        rows.append(
            "<table><thead><tr><th>分项</th><th>子项</th><th>状态</th><th>档位</th>"
            "<th>扣分</th><th>否决</th><th>证据 / 提示</th></tr></thead><tbody>"
        )
        for item in module.get("items", []):
            if not isinstance(item, dict):
                continue
            for sub in item.get("subchecks", []):
                if not isinstance(sub, dict):
                    continue
                evidence = _evidence_text(sub.get("evidence"))
                hint = sub.get("hint") or ""
                detail = " ".join(x for x in [evidence, str(hint)] if x)
                veto = "是" if sub.get("veto") else "否"
                rows.append(
                    "<tr>"
                    f"<td>{_esc(item.get('item_name'))}</td>"
                    f"<td>{_esc(sub.get('subcheck_name'))}</td>"
                    f"<td>{_esc(sub.get('status'))}</td>"
                    f"<td>{_esc(sub.get('tier') or '--')}</td>"
                    f"<td class='num'>{_esc(sub.get('deducted_score'))}</td>"
                    f"<td>{veto}</td>"
                    f"<td>{_esc(detail)}</td>"
                    "</tr>"
                )
        rows.append("</tbody></table>")
    veto_html = "".join(
        f"<li>{_esc(v.get('subcheck_id') if isinstance(v, dict) else v)}</li>"
        for v in vetoes
    ) or "<li>无</li>"
    gaps_html = "".join(
        "<tr>"
        f"<td>{_esc(g.get('subcheck_id') or g.get('fact_path') or '')}</td>"
        f"<td>{_esc(g.get('fact_path') or '')}</td>"
        f"<td>{_esc(g.get('reason') or g.get('message') or '')}</td>"
        "</tr>"
        for g in fact_gaps
        if isinstance(g, dict)
    ) or "<tr><td colspan='3'>无</td></tr>"
    reasons_html = "".join(f"<li>{_esc(item)}</li>" for item in reasons) or "<li>无</li>"
    sensitive = sensitive_word_scan or {}
    sensitive_text = (
        f"{_esc(sensitive.get('status', 'UNKNOWN'))} / 命中 {_esc(sensitive.get('hit_count', 0))}"
    )
    body = "\n".join(rows) or "<p>没有可展示的模块。</p>"
    return f"""<!doctype html>
<html lang="zh-CN">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>合同审查报告 · {_esc(contract_id)}</title>
<style>
:root {{ color-scheme: light; font-family: "Microsoft YaHei", "PingFang SC", Arial, sans-serif; }}
body {{ margin: 0; background: #f5f6f7; color: #1f2328; line-height: 1.55; }}
main {{ max-width: 1280px; margin: 24px auto; padding: 0 20px 40px; }}
.card {{ background: white; border: 1px solid #d8dee4; border-radius: 8px; padding: 20px; margin: 16px 0; }}
h1 {{ margin-top: 0; font-size: 26px; }}
h2 {{ font-size: 19px; margin: 26px 0 8px; }}
.banner {{ padding: 16px 20px; border-radius: 8px; font-weight: 700; border: 1px solid; }}
.banner.review {{ background: #fff8db; border-color: #d4a72c; }}
.banner.rejected {{ background: #ffebe9; border-color: #cf222e; }}
.banner.cleared {{ background: #dafbe1; border-color: #2da44e; }}
.grid {{ display: grid; grid-template-columns: repeat(auto-fit, minmax(160px, 1fr)); gap: 12px; }}
.metric {{ border: 1px solid #d8dee4; border-radius: 6px; padding: 12px; background: #fafbfc; }}
.metric b {{ display: block; font-size: 22px; }}
.muted {{ color: #656d76; font-size: 13px; font-weight: 400; }}
table {{ width: 100%; border-collapse: collapse; background: white; font-size: 13px; }}
th, td {{ border: 1px solid #d8dee4; padding: 7px 8px; vertical-align: top; text-align: left; }}
th {{ background: #f0f3f6; }}
td.num {{ text-align: right; white-space: nowrap; }}
ul {{ margin: 8px 0 0 20px; }}
code {{ background: #f0f3f6; padding: 1px 4px; border-radius: 3px; }}
@media print {{ body {{ background: white; }} main {{ max-width: none; margin: 0; }} .card {{ border: 0; }} }}
</style>
</head>
<body>
<main>
  <div class="card">
    <h1>合同审查报告</h1>
    <p>合同标识：{_esc(contract_id)}　规则：{_esc(spec_name)}　任务：{_esc(job_id)}</p>
    <div class="banner {status_class}">结论：{_esc(decision_label)}</div>
    <p class="muted">这是规则引擎预筛结果，不构成法务终审意见。请结合证据原文和人工复核使用。</p>
  </div>
  <div class="card">
    <h2>结论摘要</h2>
    <div class="grid">
      <div class="metric">候选/最终得分<b>{_esc(score_text)}</b></div>
      <div class="metric">否决项<b>{veto_count}</b></div>
      <div class="metric">未判定<b>{uncertain_count}</b></div>
      <div class="metric">事实缺口<b>{fact_gap_count}</b></div>
      <div class="metric">敏感词扫描<b>{sensitive_text}</b></div>
    </div>
    <h3>阻断原因</h3><ul>{reasons_html}</ul>
    <h3>否决项</h3><ul>{veto_html}</ul>
    <h3>事实缺口</h3>
    <table><thead><tr><th>子项 / 路径</th><th>事实路径</th><th>原因</th></tr></thead>
    <tbody>{gaps_html}</tbody></table>
  </div>
  <div class="card">
    {body}
  </div>
</main>
</body>
</html>
"""


def derive_risk_findings(raw_result: dict[str, Any]) -> list[dict[str, Any]]:
    findings: list[dict[str, Any]] = []
    for module in raw_result.get("modules", []):
        if not isinstance(module, dict):
            continue
        for item in module.get("items", []):
            if not isinstance(item, dict):
                continue
            for sub in item.get("subchecks", []):
                if not isinstance(sub, dict):
                    continue
                if float(sub.get("deducted_score") or 0) > 0 or sub.get("veto"):
                    findings.append(
                        {
                            "module_id": module.get("module_id"),
                            "module_name": module.get("module_name"),
                            "item_id": item.get("item_id"),
                            "item_name": item.get("item_name"),
                            **sub,
                        }
                    )
    return findings


def build_subcheck_appendix(raw_result: dict[str, Any]) -> list[dict[str, Any]]:
    rows: list[dict[str, Any]] = []
    for module in raw_result.get("modules", []):
        if not isinstance(module, dict):
            continue
        for item in module.get("items", []):
            if not isinstance(item, dict):
                continue
            for sub in item.get("subchecks", []):
                if not isinstance(sub, dict):
                    continue
                rows.append(
                    {
                        "module_id": module.get("module_id"),
                        "module_name": module.get("module_name"),
                        "item_id": item.get("item_id"),
                        "item_name": item.get("item_name"),
                        "subcheck_id": sub.get("subcheck_id"),
                        "subcheck_name": sub.get("subcheck_name"),
                        "status": sub.get("status"),
                        "tier": sub.get("tier"),
                        "deducted_score": sub.get("deducted_score"),
                        "score": sub.get("score"),
                        "max_score": sub.get("max_score"),
                        "veto": sub.get("veto"),
                        "risk_level": sub.get("risk_level"),
                        "evidence": sub.get("evidence", []),
                        "hint": sub.get("hint"),
                    }
                )
    return rows


def write_docx_report(markdown_text: str, output_path: Any) -> None:
    """Export the composed Markdown report to a simple, readable Word document."""
    from docx import Document
    from docx.shared import Pt

    document = Document()
    styles = document.styles
    for name in ("Normal",):
        try:
            styles[name].font.name = "Microsoft YaHei"
            styles[name].font.size = Pt(10.5)
        except Exception:
            pass
    for line in markdown_text.splitlines():
        stripped = line.strip()
        if not stripped:
            continue
        if stripped.startswith("### "):
            document.add_heading(stripped[4:], level=3)
        elif stripped.startswith("## "):
            document.add_heading(stripped[3:], level=2)
        elif stripped.startswith("# "):
            document.add_heading(stripped[2:], level=1)
        elif stripped.startswith("- "):
            document.add_paragraph(stripped[2:], style="List Bullet")
        elif stripped.startswith("> "):
            paragraph = document.add_paragraph(stripped[2:])
            for run in paragraph.runs:
                run.italic = True
        else:
            document.add_paragraph(stripped)
    document.save(str(output_path))


def _pdf_lines(markdown_text: str) -> list[str]:
    plain = markdown_text.replace("**", "").replace("__", "")
    lines: list[str] = []
    for raw_line in plain.splitlines():
        line = raw_line.strip()
        if not line:
            lines.append("")
            continue
        if line.startswith("#"):
            line = line.lstrip("#").strip()
        if line.startswith("- "):
            line = "• " + line[2:]
        for part in textwrap.wrap(line, width=58, break_long_words=True, replace_whitespace=False):
            lines.append(part)
    return lines


def write_pdf_report(markdown_text: str, output_path: Any) -> None:
    """Export a simple Chinese-text PDF using PyMuPDF's built-in CJK font."""
    import fitz

    document = fitz.open()
    try:
        lines = _pdf_lines(markdown_text)
        per_page = 52
        for start in range(0, max(1, len(lines)), per_page):
            page = document.new_page(width=595, height=842)
            chunk = "\n".join(lines[start : start + per_page])
            if not chunk:
                chunk = "（空）"
            page.insert_textbox(
                fitz.Rect(36, 36, 559, 806),
                chunk,
                fontname="china-s",
                fontsize=9,
                lineheight=1.2,
            )
        document.save(str(output_path))
    finally:
        document.close()

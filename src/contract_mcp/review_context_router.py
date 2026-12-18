from __future__ import annotations

import re
from typing import Any

from contract_mcp.errors import ValidationError


WORD_PATTERN = re.compile(r"[A-Za-z0-9_]+|[\u4e00-\u9fff]{2,}")
SUPPORTED_CONTEXT_STRATEGIES = {
    "full_document",
    "candidate_blocks",
    "global_inventory",
    "cross_document_fields",
    "auto",
}

# High-signal domain phrases. Prefer multi-character Chinese terms over single broad words.
DOMAIN_CONTEXT_TERMS: dict[str, tuple[str, ...]] = {
    "basic_info": (
        "合同名称",
        "合同编号",
        "签订日期",
        "签约日期",
        "有效期",
        "统一社会信用代码",
        "项目名称",
        "附件",
        "授权代表",
        "法定代表",
        "合同金额",
        "含税总价",
    ),
    "party_consistency": (
        "统一社会信用代码",
        "授权代表",
        "法定代表",
        "合同专用章",
        "盖章",
        "签字",
        "签署页",
    ),
    "payment_acceptance": (
        "付款方式",
        "付款时间",
        "质保金",
        "质量保证金",
        "背靠背",
        "业主付款",
        "视为验收",
        "自动验收",
        "保函",
        "开具发票",
        "专用发票",
    ),
    "delivery_warranty": (
        "交货期",
        "日历天",
        "质保期",
        "保修期",
        "维保服务",
        "免费维护",
        "维护期",
        "质保运维",
        "上线试运行",
        "到货",
    ),
    "liability_termination": (
        "违约金",
        "逾期一天",
        "责任上限",
        "知识产权",
        "单方解除",
        "解除合同",
        "宽限期",
        "惩罚性",
        "质量责任",
        "LPR",
    ),
    "fees_dispute": (
        "卸货费",
        "安装费",
        "培训服务",
        "争议解决",
        "提起诉讼",
        "仲裁",
        "管辖",
        "人民法院",
        "鉴定费",
    ),
}

# Map fact_path prefixes / leaves to extra search phrases.
FACT_PATH_CONTEXT_TERMS: dict[str, tuple[str, ...]] = {
    "basic_information": ("合同名称", "合同编号", "签约日期", "有效期", "项目名称"),
    "name_missing": ("合同名称", "项目名称"),
    "parties_missing": ("统一社会信用代码", "委托方", "开发方"),
    "subject_matter_missing": ("项目内容", "服务范围"),
    "signing_date_missing": ("签约日期", "签订之日"),
    "number_missing": ("合同编号",),
    "validity_period_missing": ("有效期",),
    "document_format": ("盖章", "签字或盖章", "授权代表"),
    "section_markers_missing": ("第一条", "第二条"),
    "signature_block_missing": ("盖章", "签字或盖章", "授权代表", "签约日期"),
    "attachments": ("附件", "补充协议"),
    "party_consistency": ("统一社会信用代码", "盖章", "签字或盖章"),
    "payment_terms": ("付款方式", "付款时间"),
    "back_to_back": ("背靠背", "业主付款", "付款到账"),
    "acceptance_terms": ("视为验收", "自动验收", "验收条件"),
    "warranty_security": ("质保金", "质量保证金", "保函"),
    "warranty_terms": ("质保期", "保修期", "维保", "维护期", "免费维护"),
    "delivery_terms": ("交货期", "开发工期", "日历天", "上线试运行"),
    "seller_delivery_penalty": ("逾期一天", "偿付违约金", "违约金"),
    "punitive_penalty": ("假一罚十", "惩罚性"),
    "ip_compensation": ("知识产权", "专利权", "商标权"),
    "quality_liability": ("质量要求", "不合格", "缺陷修复"),
    "buyer_payment_liability": ("逾期付款", "迟延支付"),
    "liability_cap": ("责任上限", "累计赔偿", "总责任"),
    "termination": ("单方解除", "中止或终止", "解除合同"),
    "grace_periods": ("宽限期",),
    "additional_compensation": ("额外赔偿", "补偿损失"),
    "fees": ("卸货费", "安装费"),
    "training_terms": ("技术培训", "培训服务"),
    "dispute_resolution": ("争议解决", "提起诉讼", "人民法院"),
}

# Signature / identity anchors used only inside the document head/tail windows.
STRUCTURAL_TAIL_TERMS = (
    "盖章",
    "签字",
    "授权代表",
    "法定代表",
    "签约日期",
    "合同专用章",
)
STRUCTURAL_HEAD_TERMS = (
    "统一社会信用代码",
    "合同编号",
    "项目名称",
    "委托方",
    "开发方",
)


def build_document_inventory(
    manifest: dict[str, Any],
    tasks: list[dict[str, Any]],
    task_subchecks: dict[str, list[dict[str, Any]]],
) -> dict[str, Any]:
    domain_terms = _domain_inventory_terms(tasks, task_subchecks)
    task_terms = {
        task["task_id"]: _task_search_terms(task, task_subchecks.get(task["task_id"], []))
        for task in tasks
    }
    documents = []
    for document in manifest["documents"]:
        blocks = document["blocks"]
        candidate_index: dict[str, list[str]] = {}
        clause_presence: dict[str, bool] = {}
        for domain, terms in domain_terms.items():
            matching_ids = [
                block["block_id"]
                for block in blocks
                if _matches_terms(block.get("markdown", ""), terms)
            ]
            candidate_index[domain] = matching_ids
            clause_presence[domain] = bool(matching_ids)
        task_candidate_index = {
            task_id: [
                block["block_id"]
                for block in blocks
                if _matches_terms(block.get("markdown", ""), terms)
            ]
            for task_id, terms in task_terms.items()
        }
        documents.append(
            {
                "document_id": document["document_id"],
                "file_name": document["file_name"],
                "source_format": document.get("source_format"),
                "parse_quality": document.get("parse_quality"),
                "sections": [
                    {
                        "block_id": block["block_id"],
                        "source_order": block["source_order"],
                        "type": block["type"],
                    }
                    for block in blocks
                ],
                "entities": {
                    "parties": list(document.get("parties", [])),
                    "title": document.get("title"),
                },
                "clause_presence": clause_presence,
                "candidate_block_index": candidate_index,
                "task_candidate_block_index": task_candidate_index,
                "all_block_ids": [block["block_id"] for block in blocks],
            }
        )
    return {
        "schema_version": "1.1",
        "method": "task_scoped_phrase_block_index",
        "documents": documents,
    }


def route_task_context(
    manifest: dict[str, Any],
    task: dict[str, Any],
    subchecks: list[dict[str, Any]],
    inventory: dict[str, Any],
    requested_strategy: str,
    max_adjacent_blocks: int = 1,
) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    if requested_strategy not in SUPPORTED_CONTEXT_STRATEGIES:
        raise ValidationError(f"unsupported context strategy: {requested_strategy}")
    strategy = _resolve_strategy(requested_strategy, subchecks)
    requires_evidence = any(
        subcheck.get("evidence_required") is True for subcheck in subchecks
    )

    if strategy == "full_document":
        return _full_document_context(manifest, requested_strategy, None)

    # Empty-body inventory strategies cannot support quote evidence.
    if strategy in {"global_inventory", "cross_document_fields"}:
        if requires_evidence:
            return _focused_block_context(
                manifest,
                task,
                subchecks,
                inventory,
                max_adjacent_blocks,
                requested_strategy=requested_strategy,
            )
        return _inventory_context(manifest, strategy, inventory)

    return _focused_block_context(
        manifest,
        task,
        subchecks,
        inventory,
        max_adjacent_blocks,
        requested_strategy=requested_strategy,
    )


def context_strategy_summary(tasks: list[dict[str, Any]]) -> dict[str, Any]:
    strategy_counts: dict[str, int] = {}
    fallback_count = 0
    for task in tasks:
        strategy = task.get("context_strategy", "full_document")
        strategy_counts[strategy] = strategy_counts.get(strategy, 0) + 1
        diagnostics = task.get("context_diagnostics")
        if isinstance(diagnostics, dict) and diagnostics.get("fallback"):
            fallback_count += 1
    return {
        "strategy_counts": strategy_counts,
        "fallback_count": fallback_count,
    }


def _resolve_strategy(requested: str, subchecks: list[dict[str, Any]]) -> str:
    if requested != "auto":
        return requested
    # auto: always focused body text (candidate_blocks path). Presence / cross-clause
    # completeness is handled by structural anchors and multi-phrase seeds, not by
    # emptying document bodies.
    if any(subcheck.get("rule_type") == "cross_clause_consistency" for subcheck in subchecks):
        return "candidate_blocks"
    if any(subcheck.get("rule_type") == "missing_or_presence" for subcheck in subchecks):
        return "candidate_blocks"
    return "candidate_blocks"


def _full_document_context(
    manifest: dict[str, Any], strategy: str, fallback: str | None
) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    diagnostics = {
        "requested_strategy": strategy,
        "strategy": "full_document",
        "fallback": fallback,
        "document_count": len(manifest["documents"]),
        "block_count": sum(len(document["blocks"]) for document in manifest["documents"]),
    }
    return list(manifest["documents"]), diagnostics


def _inventory_context(
    manifest: dict[str, Any],
    strategy: str,
    inventory: dict[str, Any],
) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    documents = []
    for document in manifest["documents"]:
        documents.append({**document, "blocks": []})
    return documents, {
        "requested_strategy": strategy,
        "strategy": strategy,
        "fallback": None,
        "document_count": len(documents),
        "block_count": 0,
        "inventory_document_count": len(inventory.get("documents", [])),
    }


def _focused_block_context(
    manifest: dict[str, Any],
    task: dict[str, Any],
    subchecks: list[dict[str, Any]],
    inventory: dict[str, Any],
    max_adjacent_blocks: int,
    requested_strategy: str,
) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    inventory_by_id = {
        document["document_id"]: document
        for document in inventory.get("documents", [])
    }
    terms = _task_search_terms(task, subchecks)
    need_structural = _needs_structural_frame(task, subchecks)
    routed_documents = []
    selected_count = 0
    seed_count = 0

    for document in manifest["documents"]:
        blocks = document["blocks"]
        inventory_document = inventory_by_id.get(document["document_id"], {})
        seed_ids = list(
            inventory_document.get("task_candidate_block_index", {}).get(task["task_id"], [])
        )
        if not seed_ids:
            seed_ids = [
                block["block_id"]
                for block in blocks
                if _matches_terms(block.get("markdown", ""), terms)
            ]
        # Domain index as recall backfill only when task seeds found nothing.
        if not seed_ids:
            domain_ids = inventory_document.get("candidate_block_index", {}).get(
                task.get("domain"), []
            )
            seed_ids = list(domain_ids)

        seed_count += len(seed_ids)
        selected_ids = _expand_selected_blocks(
            blocks,
            seed_ids,
            max_adjacent_blocks=max_adjacent_blocks,
            include_structural=need_structural,
        )
        if not selected_ids:
            return _full_document_context(
                manifest,
                requested_strategy,
                "candidate_block_index_empty",
            )
        selected_count += len(selected_ids)
        selected_set = set(selected_ids)
        routed_documents.append(
            {
                **document,
                "blocks": [
                    block for block in blocks if block["block_id"] in selected_set
                ],
            }
        )

    total_blocks = sum(len(document["blocks"]) for document in manifest["documents"])
    # If almost everything matched, keep selection but note low trim gain.
    return routed_documents, {
        "requested_strategy": requested_strategy,
        "strategy": "candidate_blocks",
        "fallback": None,
        "document_count": len(routed_documents),
        "block_count": selected_count,
        "seed_block_count": seed_count,
        "total_block_count": total_blocks,
        "term_count": len(terms),
        "structural_frame": need_structural,
    }


def _expand_selected_blocks(
    blocks: list[dict[str, Any]],
    seed_ids: list[str],
    max_adjacent_blocks: int,
    include_structural: bool,
) -> list[str]:
    if not blocks:
        return []
    selected: set[str] = set(
        _with_adjacent_blocks(blocks, seed_ids, max_adjacent_blocks)
    )
    selected.update(_section_blocks_for_seeds(blocks, seed_ids))
    if include_structural:
        selected.update(_structural_block_ids(blocks))
    # Keep tables only when structural frame is on, or a seed already sits in/near a table
    # section (section expansion handles that). Avoid attaching every table to every task.
    if include_structural:
        selected.update(
            block["block_id"] for block in blocks if block.get("type") == "table"
        )
    return [block["block_id"] for block in blocks if block["block_id"] in selected]


def _section_blocks_for_seeds(
    blocks: list[dict[str, Any]], seed_ids: list[str]
) -> list[str]:
    if not seed_ids:
        return []
    by_id = {block["block_id"]: index for index, block in enumerate(blocks)}
    heading_indices = [
        index
        for index, block in enumerate(blocks)
        if block.get("type") == "heading"
        or _looks_like_heading(block.get("markdown", ""))
    ]
    # Without headings, section expansion would become the whole document — skip it.
    if not heading_indices:
        return []
    selected: set[str] = set()
    for seed_id in seed_ids:
        index = by_id.get(seed_id)
        if index is None:
            continue
        section_start = 0
        for heading_index in heading_indices:
            if heading_index <= index:
                section_start = heading_index
            else:
                break
        section_end = len(blocks)
        for heading_index in heading_indices:
            if heading_index > index:
                section_end = heading_index
                break
        for block in blocks[section_start:section_end]:
            selected.add(block["block_id"])
    return list(selected)


def _structural_block_ids(blocks: list[dict[str, Any]]) -> list[str]:
    if not blocks:
        return []
    head_n = min(14, len(blocks))
    tail_n = min(8, len(blocks))
    head = blocks[:head_n]
    tail = blocks[-tail_n:]
    selected = {block["block_id"] for block in head}
    selected.update(block["block_id"] for block in tail)
    # Only scan head/tail windows for identity/signature cues — never the whole body.
    selected.update(
        block["block_id"]
        for block in head
        if _matches_terms(block.get("markdown", ""), set(STRUCTURAL_HEAD_TERMS))
    )
    selected.update(
        block["block_id"]
        for block in tail
        if _matches_terms(block.get("markdown", ""), set(STRUCTURAL_TAIL_TERMS))
    )
    selected.update(
        block["block_id"] for block in blocks if block.get("type") == "table"
    )
    return list(selected)


def _needs_structural_frame(task: dict[str, Any], subchecks: list[dict[str, Any]]) -> bool:
    return any(
        subcheck.get("rule_type")
        in {
            "missing_or_presence",
            "structured_format",
            "cross_clause_consistency",
        }
        for subcheck in subchecks
    )


def _task_search_terms(task: dict[str, Any], subchecks: list[dict[str, Any]]) -> set[str]:
    terms: set[str] = set()
    domain = task.get("domain")
    if isinstance(domain, str):
        terms.update(DOMAIN_CONTEXT_TERMS.get(domain, ()))
    # Coverage is a coarse domain blurb — keep only comma-delimited chunks, no n-gram blast.
    terms.update(_split_label_phrases(task.get("coverage", "")))
    for fact_path in task.get("fact_paths", []):
        terms.update(_terms_for_fact_path(str(fact_path)))
    for subcheck in subchecks:
        name = str(subcheck.get("subcheck_name") or "").strip()
        if 2 <= len(_normalize(name)) <= 24:
            terms.add(name)
        terms.update(_split_label_phrases(name))
        if isinstance(subcheck.get("fact_path"), str):
            terms.update(_terms_for_fact_path(subcheck["fact_path"]))
        for path in subcheck.get("fact_paths") or []:
            terms.update(_terms_for_fact_path(str(path)))
        for term in subcheck.get("context_terms") or []:
            if isinstance(term, str) and term.strip():
                terms.add(term.strip())
    # Drop ultra-short 2-char seeds unless they came from explicit context_terms / lexicons
    # by requiring normalized length >= 2 still, but prefer precision via lexicons above.
    return {term for term in terms if len(_normalize(term)) >= 2}


def _domain_inventory_terms(
    tasks: list[dict[str, Any]],
    task_subchecks: dict[str, list[dict[str, Any]]],
) -> dict[str, set[str]]:
    terms: dict[str, set[str]] = {}
    for task in tasks:
        domain = task["domain"]
        domain_terms = terms.setdefault(domain, set(DOMAIN_CONTEXT_TERMS.get(domain, ())))
        domain_terms.update(_task_search_terms(task, task_subchecks.get(task["task_id"], [])))
    return terms


def _terms_for_fact_path(fact_path: str) -> set[str]:
    terms: set[str] = set()
    parts = [part for part in fact_path.split(".") if part]
    for part in parts:
        terms.update(FACT_PATH_CONTEXT_TERMS.get(part, ()))
    if parts:
        terms.update(FACT_PATH_CONTEXT_TERMS.get(parts[0], ()))
    return terms


def _split_label_phrases(value: Any) -> set[str]:
    """Split labels on punctuation; do not explode every Chinese n-gram."""
    text = str(value or "").strip()
    if not text:
        return set()
    parts = re.split(r"[\s,，、；;：:。|/]+", text)
    terms: set[str] = set()
    for part in parts:
        cleaned = part.strip()
        if 2 <= len(_normalize(cleaned)) <= 16:
            terms.add(cleaned)
    return terms


def _with_adjacent_blocks(
    blocks: list[dict[str, Any]], candidate_ids: list[str], adjacent: int
) -> list[str]:
    by_id = {block["block_id"]: index for index, block in enumerate(blocks)}
    selected: set[str] = set()
    for block_id in candidate_ids:
        index = by_id.get(block_id)
        if index is None:
            continue
        start = max(0, index - adjacent)
        end = min(len(blocks), index + adjacent + 1)
        selected.update(block["block_id"] for block in blocks[start:end])
    return [block["block_id"] for block in blocks if block["block_id"] in selected]


def _matches_terms(text: str, terms: set[str]) -> bool:
    if not terms:
        return False
    normalized = _normalize(text)
    if not normalized:
        return False
    return any(
        _normalize(term) in normalized
        for term in terms
        if len(_normalize(term)) >= 2
    )


def _looks_like_heading(text: str) -> bool:
    stripped = str(text or "").strip()
    if stripped.startswith("#"):
        return True
    return bool(re.match(r"^第[一二三四五六七八九十百千0-9]+条", stripped))


def _ordered_unique(values: list[str]) -> list[str]:
    result: list[str] = []
    for value in values:
        if value not in result:
            result.append(value)
    return result


def _normalize(value: Any) -> str:
    return re.sub(r"\s+", "", str(value)).lower()

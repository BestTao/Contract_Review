from contract_mcp.review_context import ContractReviewContextService
from contract_mcp.review_context_estimator import DEFAULT_PLANNING_OPTIONS
from contract_mcp.review_facts import ContractReviewFactsService
from contract_mcp.review_report import ContractReviewReportService
from contract_mcp.review_scoring import ContractReviewScoringService
from contract_mcp.review_sensitive_words import ContractSensitiveWordReviewService
from contract_mcp.review_spec_store import ReviewSpecStore
from contract_mcp.server_cli import parse_server_args
from contract_mcp.server_core import JsonRpcMcpServer, ToolDefinition
from contract_mcp.sse_transport import run_sse_server


DEFAULT_PORT = 18103
BUILD_CONTEXT_SCHEMA = {
    "type": "object",
    "properties": {
        "contract_id": {"type": "string", "description": "合同审查任务标识。"},
        "document_paths": {
            "type": "array",
            "minItems": 1,
            "items": {"type": "string"},
            "description": "解析工具产出的 companion JSON 本地路径数组。",
        },
    },
    "required": ["contract_id", "document_paths"],
    "additionalProperties": False,
}
ASSEMBLE_MANIFEST_SCHEMA = {
    "type": "object",
    "properties": {
        "context_path": {"type": "string", "description": "合同审查上下文路径。"},
        "metadata_results": {
            "type": "array",
            "items": {"type": "object"},
            "description": "数组 LLM 返回的逐文件语义元信息；allow_partial=true 时可为空。",
        },
        "allow_partial": {"type": "boolean"},
    },
    "required": ["context_path", "metadata_results"],
    "additionalProperties": False,
}
BUILD_EXTRACTION_INPUTS_SCHEMA = {
    "type": "object",
    "properties": {
        "manifest_path": {"type": "string", "description": "合同文件清单路径。"},
        "spec_name": {
            "type": "string",
            "description": "已通过 import_review_spec 持久化的 ReviewSpec 名称。",
        },
        "planner_mode": {
            "type": "string",
            "enum": ["domain_v1", "budget_v2"],
            "description": "事实抽取规划器；默认 budget_v2，可切回 domain_v1。",
        },
        "planning_options": {
            "type": "object",
            "properties": {
                "max_input_tokens": {
                    "type": "integer", "minimum": 1, "maximum": 200000,
                    "default": DEFAULT_PLANNING_OPTIONS["max_input_tokens"],
                    "description": "单个抽取任务的最大输入 token 数。",
                },
                "reserved_output_tokens": {
                    "type": "integer", "minimum": 1, "maximum": 50000,
                    "default": DEFAULT_PLANNING_OPTIONS["reserved_output_tokens"],
                    "description": "为单个抽取任务输出保留的 token 数。",
                },
                "max_fact_paths_per_task": {
                    "type": "integer", "minimum": 1, "maximum": 100,
                    "default": DEFAULT_PLANNING_OPTIONS["max_fact_paths_per_task"],
                    "description": "单个任务最多包含的事实路径数。",
                },
                "max_subchecks_per_task": {
                    "type": "integer", "minimum": 1, "maximum": 200,
                    "default": DEFAULT_PLANNING_OPTIONS["max_subchecks_per_task"],
                    "description": "单个任务最多包含的子检查数。",
                },
                "max_evidence_items_per_fact": {
                    "type": "integer", "minimum": 1, "maximum": 20,
                    "default": DEFAULT_PLANNING_OPTIONS["max_evidence_items_per_fact"],
                    "description": "每条事实最多要求返回的证据数。",
                },
                "target_input_token_ratio": {
                    "type": "number", "exclusiveMinimum": 0, "maximum": 1,
                    "default": DEFAULT_PLANNING_OPTIONS["target_input_token_ratio"],
                    "description": "上下文窗口中目标输入占比。",
                },
                "reserved_output_token_ratio": {
                    "type": "number", "exclusiveMinimum": 0, "maximum": 1,
                    "default": DEFAULT_PLANNING_OPTIONS["reserved_output_token_ratio"],
                    "description": "上下文窗口中保留给输出的占比。",
                },
                "context_window_tokens": {"type": "integer", "minimum": 1, "maximum": 300000},
                "context_strategy": {
                    "type": "string",
                    "enum": [
                        "full_document",
                        "candidate_blocks",
                        "global_inventory",
                        "cross_document_fields",
                        "auto",
                    ],
                    "default": DEFAULT_PLANNING_OPTIONS["context_strategy"],
                    "description": "任务上下文路由策略。",
                },
                "max_adjacent_blocks": {
                    "type": "integer", "minimum": 0, "maximum": 20,
                    "default": DEFAULT_PLANNING_OPTIONS["max_adjacent_blocks"],
                    "description": "候选块策略包含的相邻块数量。",
                },
            },
            "additionalProperties": False,
        },
        "retry_task_ids": {
            "type": "array",
            "minItems": 1,
            "items": {"type": "string"},
            "description": "仅重新生成指定失败或缺失 shard 的 extraction input；fact plan 仍包含全部 task。",
        },
    }, 
    "required": ["manifest_path", "spec_name"],
    "additionalProperties": False,
}
ASSEMBLE_FACTS_SCHEMA = {
    "type": "object",
    "properties": {
        "fact_plan_path": {"type": "string", "description": "事实抽取计划路径。"},
        "extraction_outputs": {
            "type": "array",
            "items": {"type": "object"},
            "description": "数组 LLM 返回的业务域事实抽取结果。",
        },
        "external_facts": {
            "type": "object",
            "description": "可选的外部事实。M3-03 使用 erp_payment_history，值为调用方已取得的 ERP 回款查询响应；服务不会调用 ERP 接口。",
        },
        "allow_partial": {"type": "boolean"},
    },
    "required": ["fact_plan_path", "extraction_outputs"],
    "additionalProperties": False,
}
SCORE_FACTS_SCHEMA = {
    "type": "object",
    "properties": {
        "review_facts_path": {"type": "string", "description": "事实汇总结果路径。"},
        "spec_name": {
            "type": "string",
            "description": "ReviewSpec 名称；默认使用 facts 中记录的 spec_name。",
        },
    },
    "required": ["review_facts_path"],
    "additionalProperties": False,
}
SPEC_INPUT_SCHEMA = {
    "type": "object",
    "properties": {
        "spec_path": {"type": "string", "description": "ReviewSpec JSON 文件路径。"},
        "spec_json": {
            "description": "ReviewSpec JSON 对象，或 JSON 字符串。",
            "oneOf": [{"type": "object"}, {"type": "string"}],
        },
    },
    "additionalProperties": False,
}
IMPORT_SPEC_SCHEMA = {
    "type": "object",
    "properties": {
        **SPEC_INPUT_SCHEMA["properties"],
        "overwrite": {
            "type": "boolean",
            "description": "同名 spec 已存在时是否覆盖；默认 false。",
        },
    },
    "additionalProperties": False,
}
LIST_SPECS_SCHEMA = {
    "type": "object",
    "properties": {},
    "additionalProperties": False,
}
RENDER_REPORT_SCHEMA = {
    "type": "object",
    "properties": {
        "result_path": {"type": "string", "description": "score_contract_review_facts 生成的审查结果路径。"},
        "format": {
            "type": "string",
            "enum": ["markdown"],
            "description": "报告格式；当前仅支持 markdown。",
        },
    },
    "required": ["result_path"],
    "additionalProperties": False,
}
SCAN_SENSITIVE_WORDS_SCHEMA = {
    "type": "object",
    "properties": {
        "context_path": {
            "type": "string",
            "description": "build_contract_review_context 返回的审查上下文路径。",
        },
    },
    "required": ["context_path"],
    "additionalProperties": False,
}


def build_server(
    context_service: ContractReviewContextService | None = None,
    facts_service: ContractReviewFactsService | None = None,
    scoring_service: ContractReviewScoringService | None = None,
    report_service: ContractReviewReportService | None = None,
    spec_store: ReviewSpecStore | None = None,
    sensitive_words_service: ContractSensitiveWordReviewService | None = None,
) -> JsonRpcMcpServer:
    review_specs = spec_store or ReviewSpecStore()
    review_context = context_service or ContractReviewContextService(spec_store=review_specs)
    review_facts = facts_service or ContractReviewFactsService()
    review_scoring = scoring_service or ContractReviewScoringService(spec_store=review_specs)
    review_report = report_service or ContractReviewReportService()
    review_sensitive_words = sensitive_words_service or ContractSensitiveWordReviewService()
    return JsonRpcMcpServer(
        server_name="contract-review-mcp",
        tools=[
            ToolDefinition(
                name="validate_review_spec",
                description="校验 ReviewSpec v3 JSON；不写入持久化存储。",
                input_schema=SPEC_INPUT_SCHEMA,
                handler=review_specs.validate_spec,
            ),
            ToolDefinition(
                name="import_review_spec",
                description="校验并持久化 ReviewSpec v3 JSON，返回后续工具使用的 spec_name。",
                input_schema=IMPORT_SPEC_SCHEMA,
                handler=review_specs.import_spec,
            ),
            ToolDefinition(
                name="list_review_specs",
                description="列出已导入的 ReviewSpec。",
                input_schema=LIST_SPECS_SCHEMA,
                handler=review_specs.list_specs,
            ),
            ToolDefinition(
                name="build_contract_review_context",
                description="读取多个解析结果，构建合同审查上下文并生成逐文件元信息 LLM 输入。",
                input_schema=BUILD_CONTEXT_SCHEMA,
                handler=review_context.build_context,
            ),
            ToolDefinition(
                name="assemble_contract_manifest",
                description="校验逐文件语义元信息并生成合同文件清单。",
                input_schema=ASSEMBLE_MANIFEST_SCHEMA,
                handler=review_context.assemble_manifest,
            ),
            ToolDefinition(
                name="build_review_extraction_inputs",
                description="根据合同清单和 ReviewSpec 生成按 FactGroup 与预算分片的事实抽取 LLM 输入。",
                input_schema=BUILD_EXTRACTION_INPUTS_SCHEMA,
                handler=review_context.build_review_extraction_inputs,
            ),
            ToolDefinition(
                name="assemble_review_facts",
                description="校验业务域事实抽取结果和证据回指，生成统一 review-facts.json。",
                input_schema=ASSEMBLE_FACTS_SCHEMA,
                handler=review_facts.assemble_facts,
            ),
            ToolDefinition(
                name="score_contract_review_facts",
                description="读取 review-facts.json 和 ReviewSpec，确定性生成新版审查结果。",
                input_schema=SCORE_FACTS_SCHEMA,
                handler=review_scoring.score,
            ),
            ToolDefinition(
                name="scan_contract_sensitive_words",
                description=(
                    "基于 REVIEW 敏感词词库扫描审查上下文 block 原文，"
                    "返回独立敏感词审查结果并持久化。"
                ),
                input_schema=SCAN_SENSITIVE_WORDS_SCHEMA,
                handler=review_sensitive_words.scan,
            ),
            ToolDefinition(
                name="render_contract_review_report",
                description="读取结构化审查结果并生成 Markdown 合同审查报告。",
                input_schema=RENDER_REPORT_SCHEMA,
                handler=review_report.render,
            ),
        ],
    )


def main() -> None:
    args = parse_server_args(DEFAULT_PORT)
    run_sse_server(build_server(), args.host, args.port)


if __name__ == "__main__":
    main()

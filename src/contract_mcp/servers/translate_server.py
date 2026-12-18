from contract_mcp.server_cli import parse_server_args
from contract_mcp.server_core import JsonRpcMcpServer, ToolDefinition
from contract_mcp.sse_transport import run_sse_server
from contract_mcp.translation_context import TranslationContextService
from contract_mcp.translation_output import TranslationOutputService


DEFAULT_PORT = 18102
BUILD_TRANSLATION_CONTEXT_SCHEMA = {
    "type": "object",
    "properties": {
        "batch_id": {"type": "string", "description": "翻译批次 ID。"},
        "file_task_id": {"type": "string", "description": "文件任务 ID。"},
        "source_language": {"type": "string", "description": "源语言，如 zh-CN。"},
        "target_language": {"type": "string", "description": "目标语言，如 en-US。"},
        "translation_scene": {"type": "string", "description": "翻译场景，默认 CONTRACT。"},
        "skip_glossary": {
            "type": "boolean",
            "description": "为 true 时强制跳过词库同步和匹配，使用空词库。",
        },
        "document_path": {
            "type": "string",
            "description": "推荐：extract_docx_markdown 或 assemble_ocr_image_markdown 返回的 document_path。",
        },
        "document_paths": {
            "type": "array",
            "minItems": 1,
            "description": "推荐：多个解析结果 JSON 文件路径。",
            "items": {"type": "string"},
        },
        "documents": {
            "type": "array",
            "minItems": 1,
            "description": "兼容旧流程：由 extract_docx_markdown 或等价解析流程产出的文档结构数组。",
            "items": {"type": "object"},
        },
    },
    "additionalProperties": True,
}
BUILD_PARALLEL_TRANSLATION_INPUTS_SCHEMA = {
    "type": "object",
    "properties": {
        "context_path": {
            "type": "string",
            "description": "build_translation_context 返回的上下文 JSON 文件路径。",
        },
        "start_index": {
            "type": "integer",
            "minimum": 0,
            "description": "可选，按 unit 切片的起始下标；切片后再打包成 LLM 任务。",
        },
        "limit": {
            "type": "integer",
            "minimum": 1,
            "description": "可选，最多纳入多少个 unit；切片后再打包成 LLM 任务。",
        },
        "batch_size": {
            "type": "integer",
            "minimum": 1,
            "description": "同一文档内连续短单元的合并上限，默认 8；为 1 时保持一 unit 一任务。表格和超长单元始终单独成任务。",
        },
    },
    "required": ["context_path"],
    "additionalProperties": False,
}
ASSEMBLE_TRANSLATION_OUTPUT_SCHEMA = {
    "type": "object",
    "properties": {
        "context": {
            "type": "object",
            "description": "兼容旧流程：完整上下文对象。",
        },
        "context_path": {
            "type": "string",
            "description": "推荐：build_translation_context 返回的上下文 JSON 文件路径。",
        },
        "translations": {
            "type": "array",
            "description": "LLM 返回的翻译结果，按 unit_id/unitId 关联；缺失或空译文会在输出状态中标记为失败。",
            "items": {"type": "object"},
        },
    },
    "required": ["translations"],
    "additionalProperties": False,
}


def build_server(
    context_service: TranslationContextService | None = None,
    output_service: TranslationOutputService | None = None,
) -> JsonRpcMcpServer:
    translation_context = context_service or TranslationContextService()
    translation_output = output_service or TranslationOutputService()
    return JsonRpcMcpServer(
        server_name="contract-translate-mcp",
        tools=[
            ToolDefinition(
                name="build_translation_context",
                description="基于解析后的翻译单元构建翻译上下文，写入 workspace，并返回 context_path 和摘要。",
                input_schema=BUILD_TRANSLATION_CONTEXT_SCHEMA,
                handler=translation_context.build_context,
            ),
            ToolDefinition(
                name="build_parallel_translation_inputs",
                description="读取 context_path，将连续短翻译单元合并为可并行送入 LLM 的任务字符串；表格和超长单元单独成任务。",
                input_schema=BUILD_PARALLEL_TRANSLATION_INPUTS_SCHEMA,
                handler=translation_context.build_parallel_translation_inputs,
            ),
            ToolDefinition(
                name="assemble_translation_output",
                description="汇总本次翻译上下文和 LLM 翻译结果，输出完整 Markdown、块、句子和术语命中统计。",
                input_schema=ASSEMBLE_TRANSLATION_OUTPUT_SCHEMA,
                handler=translation_output.assemble_output,
            ),
        ],
    )


def main() -> None:
    args = parse_server_args(DEFAULT_PORT)
    run_sse_server(build_server(), args.host, args.port)


if __name__ == "__main__":
    main()

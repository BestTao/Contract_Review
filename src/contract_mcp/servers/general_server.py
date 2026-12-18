from contract_mcp.docx_markdown import DocxMarkdownService
from contract_mcp.errors import ConfigurationError
from contract_mcp.minio_storage import MinioObjectStorage
from contract_mcp.ocr_markdown import OcrOutputService, OcrTaskService
from contract_mcp.server_cli import parse_server_args
from contract_mcp.server_core import JsonRpcMcpServer, ToolDefinition
from contract_mcp.sse_transport import run_sse_server
from contract_mcp.workspace import WorkspaceDownloader
from contract_mcp.workspace_file import WorkspaceTextFileReader


DEFAULT_PORT = 18101
DOWNLOAD_OSS_FILES_SCHEMA = {
    "type": "object",
    "properties": {
        "oss_urls": {
            "type": "array",
            "items": {"type": "string"},
            "minItems": 1,
            "description": "OSS 文件的 HTTP/HTTPS 下载链接列表。",
        },
        "allow_partial": {
            "type": "boolean",
            "description": "为 true 时保留成功下载并返回失败清单；默认 false，任一失败整组回滚。",
        },
    },
    "required": ["oss_urls"],
    "additionalProperties": False,
}
EXTRACT_DOCX_MARKDOWN_SCHEMA = {
    "type": "object",
    "properties": {
        "local_path": {
            "type": "string",
            "description": "已挂载 workspace 中待提取的 DOC、DOCX 或 PDF 文件绝对路径。",
        },
        "include_json": {
            "type": "boolean",
            "description": "可选，调试兼容用。为 true 时在响应中包含完整 JSON；默认仅返回 document_path。",
        },
    },
    "required": ["local_path"],
    "additionalProperties": False,
}
BUILD_OCR_IMAGE_TASKS_SCHEMA = {
    "type": "object",
    "properties": {
        "local_path": {
            "type": "string",
            "description": "已挂载 workspace 中待 OCR 的图片或扫描件 PDF 绝对路径。",
        }
    },
    "required": ["local_path"],
    "additionalProperties": False,
}
ASSEMBLE_OCR_IMAGE_MARKDOWN_SCHEMA = {
    "type": "object",
    "properties": {
        "context_path": {
            "type": "string",
            "description": "build_ocr_image_tasks 返回的 OCR 上下文 JSON 文件路径。",
        },
        "responses": {
            "type": "array",
            "description": (
                "外部视觉 LLM 批处理结果，数组位置必须与 build 返回的 urls/instructions 一致。"
                "每项为对象，使用 content 或 output 之一存放模型原文。"
            ),
            "items": {"type": "object"},
        },
        "include_json": {
            "type": "boolean",
            "description": "可选，调试兼容用。为 true 时在响应中包含完整 JSON；默认仅返回 document_path。",
        },
    },
    "required": ["context_path", "responses"],
    "additionalProperties": False,
}
READ_WORKSPACE_TEXT_FILE_SCHEMA = {
    "type": "object",
    "properties": {
        "file_path": {
            "type": "string",
            "description": "已挂载 workspace 中待读取的 Markdown 或 JSON 文件绝对路径。",
        }
    },
    "required": ["file_path"],
    "additionalProperties": False,
}
READ_WORKSPACE_TEXT_FILE_EDGES_SCHEMA = {
    "type": "object",
    "properties": {
        "file_path": {
            "type": "string",
            "description": "已挂载 workspace 中待读取的 Markdown 或 JSON 文件绝对路径。",
        },
        "head_percent": {
            "type": "number",
            "minimum": 0,
            "maximum": 100,
            "description": "读取文件开头部分的百分比，范围 0 到 100。",
        },
        "tail_percent": {
            "type": "number",
            "minimum": 0,
            "maximum": 100,
            "description": "读取文件末尾部分的百分比，范围 0 到 100。",
        },
    },
    "required": ["file_path", "head_percent", "tail_percent"],
    "additionalProperties": False,
}


def build_server(
    downloader: WorkspaceDownloader | None = None,
    docx_markdown_service: DocxMarkdownService | None = None,
    ocr_task_service: OcrTaskService | None = None,
    ocr_output_service: OcrOutputService | None = None,
    text_file_reader: WorkspaceTextFileReader | None = None,
) -> JsonRpcMcpServer:
    workspace_downloader = downloader or WorkspaceDownloader()
    docx_service = docx_markdown_service or DocxMarkdownService()
    if ocr_task_service is None or ocr_output_service is None:
        storage = MinioObjectStorage.from_env()
        storage.startup_probe()
        task_service = ocr_task_service or OcrTaskService(storage)
        output_service = ocr_output_service or OcrOutputService()
    else:
        task_service = ocr_task_service
        output_service = ocr_output_service
    file_reader = text_file_reader or WorkspaceTextFileReader()
    return JsonRpcMcpServer(
        server_name="contract-general-mcp",
        tools=[
            ToolDefinition(
                name="download_oss_files",
                description="从一组 OSS 链接下载文件到已挂载的 workspace，并返回文件元信息。",
                input_schema=DOWNLOAD_OSS_FILES_SCHEMA,
                handler=lambda arguments: (
                    workspace_downloader.download_oss_files(
                        arguments.get("oss_urls"), True
                    )
                    if arguments.get("allow_partial", False)
                    else workspace_downloader.download_oss_files(arguments.get("oss_urls"))
                ),
            ),
            ToolDefinition(
                name="extract_docx_markdown",
                description="将 workspace 中的 DOC、DOCX 或 PDF 提取为 Markdown 和 companion JSON，并返回摘要及 document_path。",
                input_schema=EXTRACT_DOCX_MARKDOWN_SCHEMA,
                handler=lambda arguments: docx_service.extract(
                    arguments.get("local_path"),
                    arguments.get("include_json", False),
                ),
            ),
            ToolDefinition(
                name="build_ocr_image_tasks",
                description="将图片或扫描件 PDF 拆页上传到 MinIO，生成外部视觉 LLM 可消费的 url/instruction tasks。",
                input_schema=BUILD_OCR_IMAGE_TASKS_SCHEMA,
                handler=lambda arguments: task_service.build_tasks(arguments.get("local_path")),
            ),
            ToolDefinition(
                name="assemble_ocr_image_markdown",
                description="解析外部视觉 LLM 节点响应，按 OCR 上下文汇总 Markdown 和 companion JSON。",
                input_schema=ASSEMBLE_OCR_IMAGE_MARKDOWN_SCHEMA,
                handler=output_service.assemble_output,
            ),
            ToolDefinition(
                name="read_workspace_text_file",
                description="读取 workspace 中的 Markdown 或 JSON 文件原文，直接返回字符串。",
                input_schema=READ_WORKSPACE_TEXT_FILE_SCHEMA,
                handler=lambda arguments: file_reader.read_text_file(arguments.get("file_path")),
            ),
            ToolDefinition(
                name="read_workspace_text_file_edges",
                description="读取 workspace 中 Markdown 或 JSON 文件的开头百分比和末尾百分比；当两者合计达到或超过 100 时返回全文。",
                input_schema=READ_WORKSPACE_TEXT_FILE_EDGES_SCHEMA,
                handler=lambda arguments: file_reader.read_text_file_edges(
                    arguments.get("file_path"),
                    arguments.get("head_percent"),
                    arguments.get("tail_percent"),
                ),
            ),
        ],
    )


def main() -> None:
    args = parse_server_args(DEFAULT_PORT)
    try:
        server = build_server()
    except ConfigurationError as exc:
        raise SystemExit(f"general MCP startup failed: {exc}") from exc
    run_sse_server(server, args.host, args.port)


if __name__ == "__main__":
    main()

import hashlib
import json
import logging
import os
import shutil
import time
from dataclasses import dataclass
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, Protocol
from uuid import uuid4

from contract_mcp.atomic_io import atomic_write_json, atomic_write_new_bundle
from contract_mcp.docx_markdown import IdFactory, make_translation_unit, render_markdown
from contract_mcp.errors import ConfigurationError, ValidationError
from contract_mcp.json_output import parse_json_output
from contract_mcp.minio_storage import ObjectStorage
from contract_mcp.project_paths import workspace_root
from contract_mcp.text_processing import normalize_inline_text, normalize_text, split_sentence_text


logger = logging.getLogger(__name__)
SUPPORTED_IMAGE_EXTENSIONS = {".png", ".jpg", ".jpeg", ".webp", ".bmp", ".tif", ".tiff"}
SUPPORTED_OCR_EXTENSIONS = SUPPORTED_IMAGE_EXTENSIONS | {".pdf"}
DEFAULT_OCR_PDF_DPI = 200
DEFAULT_OCR_PDF_IMAGE_FORMAT = "jpeg"
DEFAULT_OCR_PDF_JPEG_QUALITY = 85
PDF_IMAGE_FORMAT_ENV = "CONTRACT_OCR_PDF_IMAGE_FORMAT"
CONTEXT_VERSION = 1
INSTRUCTION_VERSION = "ocr-blocks-v1"

IMAGE_MIME_TYPES = {
    ".png": "image/png",
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".webp": "image/webp",
    ".bmp": "image/bmp",
    ".tif": "image/tiff",
    ".tiff": "image/tiff",
}

OCR_INSTRUCTION = """You are an OCR engine for scanned contract documents.
Return only strict JSON with this shape:
{"blocks":[{"type":"paragraph|heading|list_item|table","markdown":"...","level":1,"list_type":"ordered|unordered"}]}

Rules:
- Preserve the original reading order.
- Use Markdown headings only when the image clearly shows a heading.
- Use Markdown tables for recognizable tables.
- Keep stamps, signatures, handwritten notes, and illegible text as concise paragraphs when readable.
- Do not translate or summarize.
- Do not include explanations, code fences, or fields outside blocks.
- level is optional and only applies to heading or list_item.
- list_type is optional and only applies to list_item.
"""


@dataclass(frozen=True)
class RenderedPage:
    page_index: int
    image_bytes: bytes
    mime_type: str
    extension: str = ".png"


class PdfRenderer(Protocol):
    def render(self, source_path: Path) -> list[RenderedPage]: ...


class PyMuPdfRenderer:
    def __init__(self, dpi: int | None = None, image_format: str | None = None) -> None:
        self._dpi = dpi or _positive_int_env("CONTRACT_OCR_PDF_DPI", DEFAULT_OCR_PDF_DPI)
        self._image_format = _pdf_image_format(image_format)
        self.last_render_seconds = 0.0
        self.last_encode_seconds = 0.0

    def render(self, source_path: Path) -> list[RenderedPage]:
        try:
            import fitz
        except ImportError as exc:
            raise ConfigurationError("PDF OCR requires pymupdf to be installed.") from exc
        pages: list[RenderedPage] = []
        render_seconds = 0.0
        encode_seconds = 0.0
        mime_type, extension = _pdf_image_payload(self._image_format)
        with fitz.open(source_path) as document:
            for page_index, page in enumerate(document):
                started = time.perf_counter()
                pixmap = page.get_pixmap(dpi=self._dpi, alpha=False)
                render_seconds += time.perf_counter() - started
                started = time.perf_counter()
                if self._image_format == "jpeg":
                    image_bytes = pixmap.tobytes("jpeg", jpg_quality=DEFAULT_OCR_PDF_JPEG_QUALITY)
                else:
                    image_bytes = pixmap.tobytes("png")
                encode_seconds += time.perf_counter() - started
                pages.append(RenderedPage(page_index, image_bytes, mime_type, extension))
        if not pages:
            raise ValidationError(f"PDF did not contain renderable pages: {source_path}")
        self.last_render_seconds = render_seconds
        self.last_encode_seconds = encode_seconds
        return pages


class OcrTaskService:
    def __init__(
        self,
        storage: ObjectStorage,
        workspace: Path | None = None,
        pdf_renderer: PdfRenderer | None = None,
    ) -> None:
        self._storage = storage
        self._workspace = (workspace or workspace_root()).resolve()
        self._pdf_renderer = pdf_renderer

    def build_tasks(self, local_path: str) -> dict[str, Any]:
        source = _resolve_supported_file(local_path, self._workspace)
        source_size = source.stat().st_size
        source_format = source.suffix.lower().lstrip(".")
        job_id = f"job_{uuid4().hex}"
        created_at = datetime.now().astimezone()
        expires_at = created_at + timedelta(seconds=self._storage.ttl_seconds)
        uploaded_keys: list[str] = []
        context_dir = source.parent / "ocr-image-tasks" / job_id
        hash_seconds = render_seconds = encode_seconds = 0.0
        upload_seconds = presign_seconds = write_seconds = 0.0
        output_bytes = page_count = 0
        status = "FAILED"
        total_started = time.perf_counter()
        try:
            started = time.perf_counter()
            source_sha256 = _sha256_file(source)
            hash_seconds = time.perf_counter() - started
            pages, render_seconds, encode_seconds = self._render_pages(source)
            page_count = len(pages)
            output_bytes = sum(len(page.image_bytes) for page in pages)
            tasks = []
            for page in pages:
                page_number = page.page_index + 1
                object_key = (
                    f"{self._storage.prefix}/{job_id}/page_{page_number:06d}{page.extension}"
                )
                started = time.perf_counter()
                self._storage.upload(object_key, page.image_bytes, page.mime_type)
                upload_seconds += time.perf_counter() - started
                uploaded_keys.append(object_key)
                started = time.perf_counter()
                url = self._storage.presign_get(object_key)
                presign_seconds += time.perf_counter() - started
                tasks.append(
                    {
                        "page_index": page.page_index,
                        "url": url,
                        "instruction": f"{OCR_INSTRUCTION}\nPage index: {page.page_index}",
                        "mime_type": page.mime_type,
                        "expires_at": expires_at.isoformat(timespec="seconds"),
                        "bucket": self._storage.bucket,
                        "object_key": object_key,
                    }
                )
            context = {
                "context_version": CONTEXT_VERSION,
                "instruction_version": INSTRUCTION_VERSION,
                "job_id": job_id,
                "created_at": created_at.isoformat(timespec="seconds"),
                "source": {
                    "path": str(source),
                    "file_name": source.name,
                    "format": source_format,
                    "size_bytes": source_size,
                    "sha256": source_sha256,
                },
                "tasks": tasks,
                "summary": {"page_count": len(pages), "task_count": len(tasks)},
            }
            context_path = context_dir / "context.json"
            started = time.perf_counter()
            atomic_write_json(context_path, context)
            write_seconds = time.perf_counter() - started
            status = "SUCCESS"
            return {
                "status": "SUCCESS",
                "context_path": str(context_path),
                "urls": [task["url"] for task in tasks],
                "instructions": [task["instruction"] for task in tasks],
                "summary": {
                    "source_format": source_format,
                    "page_count": len(pages),
                    "task_count": len(tasks),
                    "presigned_ttl_seconds": self._storage.ttl_seconds,
                },
            }
        except Exception:
            for object_key in reversed(uploaded_keys):
                try:
                    self._storage.delete(object_key)
                except Exception:
                    logger.warning(
                        "OCR object rollback failed bucket=%s object_key=%s",
                        self._storage.bucket,
                        object_key,
                    )
            shutil.rmtree(context_dir, ignore_errors=True)
            raise
        finally:
            logger.info(
                "OCR build_tasks status=%s job_id=%s source_format=%s pages=%s "
                "output_bytes=%s hash=%.3fs render=%.3fs encode=%.3fs "
                "upload=%.3fs presign=%.3fs write=%.3fs total=%.3fs",
                status,
                job_id,
                source_format,
                page_count,
                output_bytes,
                hash_seconds,
                render_seconds,
                encode_seconds,
                upload_seconds,
                presign_seconds,
                write_seconds,
                time.perf_counter() - total_started,
            )

    def _render_pages(self, source: Path) -> tuple[list[RenderedPage], float, float]:
        extension = source.suffix.lower()
        if extension != ".pdf":
            started = time.perf_counter()
            pages = [
                RenderedPage(
                    0,
                    source.read_bytes(),
                    IMAGE_MIME_TYPES[extension],
                    extension,
                )
            ]
            return pages, time.perf_counter() - started, 0.0
        renderer = self._pdf_renderer or PyMuPdfRenderer()
        started = time.perf_counter()
        pages = renderer.render(source)
        wall_seconds = time.perf_counter() - started
        render_seconds = getattr(renderer, "last_render_seconds", None)
        encode_seconds = getattr(renderer, "last_encode_seconds", None)
        if isinstance(render_seconds, (int, float)) and isinstance(encode_seconds, (int, float)):
            return pages, float(render_seconds), float(encode_seconds)
        return pages, wall_seconds, 0.0


class OcrOutputService:
    def __init__(self, workspace: Path | None = None) -> None:
        self._workspace = (workspace or workspace_root()).resolve()

    def assemble_output(self, arguments: dict[str, Any]) -> dict[str, Any]:
        include_json = arguments.get("include_json", False)
        if not isinstance(include_json, bool):
            raise ValidationError("include_json must be a boolean when provided.")
        context = self._load_context(arguments.get("context_path"))
        responses = _normalize_responses(
            arguments.get("responses"), context["summary"]["task_count"]
        )
        page_blocks: list[tuple[int, list[dict[str, Any]]]] = []
        skipped_empty = 0
        tasks = sorted(context["tasks"], key=lambda item: item["page_index"])
        for index, (task, content) in enumerate(zip(tasks, responses)):
            raw_blocks = _response_blocks(content, index)
            normalized_blocks = []
            for raw_block in raw_blocks:
                block = _validate_and_normalize_raw_block(raw_block, index)
                if block is None:
                    skipped_empty += 1
                else:
                    normalized_blocks.append(block)
            page_blocks.append((task["page_index"], normalized_blocks))
        return _write_outputs(
            context,
            page_blocks,
            skipped_empty,
            include_json,
        )

    def _load_context(self, value: Any) -> dict[str, Any]:
        path = _resolve_workspace_path(value, self._workspace, "context_path", must_exist=True)
        try:
            context = json.loads(path.read_text(encoding="utf-8"))
        except json.JSONDecodeError as exc:
            raise ValidationError(f"context_path must contain valid JSON: {path}") from exc
        _validate_context(context, self._workspace)
        return context


def _normalize_responses(value: Any, task_count: int) -> list[str]:
    if not isinstance(value, list):
        raise ValidationError("responses must be an array.")
    if len(value) != task_count:
        raise ValidationError(
            f"responses must contain exactly {task_count} item(s) in task order."
        )
    responses: list[str] = []
    for index, item in enumerate(value):
        if isinstance(item, str):
            content = item
        elif isinstance(item, dict):
            result_fields = [name for name in ("content", "output") if name in item]
            if len(result_fields) != 1:
                raise ValidationError(
                    f"responses[{index}] must contain exactly one of content or output."
                )
            content = item[result_fields[0]]
        else:
            raise ValidationError(f"responses[{index}] must be a string or object.")
        if not isinstance(content, str) or not content.strip():
            raise ValidationError(
                f"responses[{index}] output must be a non-empty string."
            )
        responses.append(content)
    return responses


def _response_blocks(content: str, index: int) -> list[Any]:
    parsed = parse_json_output(content, f"responses[{index}]")
    if not isinstance(parsed, dict) or not isinstance(parsed.get("blocks"), list):
        raise ValidationError(f"responses[{index}] must contain a blocks array.")
    return parsed["blocks"]


def _validate_and_normalize_raw_block(raw_block: Any, response_index: int) -> dict[str, Any] | None:
    name = f"responses[{response_index}] block"
    if not isinstance(raw_block, dict):
        raise ValidationError(f"{name} must be an object.")
    block_type = raw_block.get("type")
    if block_type not in {"paragraph", "heading", "list_item", "table"}:
        raise ValidationError(f"{name} has unsupported type: {block_type}")
    raw_markdown = raw_block.get("markdown")
    if not isinstance(raw_markdown, str):
        raise ValidationError(f"{name} markdown must be a string.")
    if block_type == "heading" and "level" in raw_block:
        level = raw_block["level"]
        if not isinstance(level, int) or isinstance(level, bool) or not 1 <= level <= 6:
            raise ValidationError(f"{name} heading level must be between 1 and 6.")
    if block_type == "list_item" and "level" in raw_block:
        level = raw_block["level"]
        if not isinstance(level, int) or isinstance(level, bool) or level < 0:
            raise ValidationError(f"{name} list item level must be non-negative.")
    if block_type == "list_item" and "list_type" in raw_block:
        if raw_block["list_type"] not in {"ordered", "unordered"}:
            raise ValidationError(f"{name} list_type must be ordered or unordered.")
    markdown = normalize_text(raw_markdown).strip()
    if block_type != "table":
        markdown = normalize_inline_text(markdown)
    if not markdown:
        return None
    block: dict[str, Any] = {"type": block_type, "markdown": markdown}
    if block_type in {"heading", "list_item"} and "level" in raw_block:
        block["level"] = raw_block["level"]
    if block_type == "list_item" and "list_type" in raw_block:
        block["list_type"] = raw_block["list_type"]
    return block


def _write_outputs(
    context: dict[str, Any],
    page_blocks: list[tuple[int, list[dict[str, Any]]]],
    skipped_empty: int,
    include_json: bool,
) -> dict[str, Any]:
    source = Path(context["source"]["path"])
    output_dir = source.parent / "ocr-markdown" / f"job_{uuid4().hex}"
    markdown_path = output_dir / f"{source.stem}.md"
    json_path = output_dir / f"{source.stem}.json"
    block_ids = IdFactory()
    unit_ids = IdFactory()
    blocks: list[dict[str, Any]] = []
    translation_units: list[dict[str, Any]] = []
    successes = dict(page_blocks)
    for page_index in range(context["summary"]["page_count"]):
        for raw_block in successes.get(page_index, []):
            block = dict(raw_block)
            block.update(
                {
                    "block_id": block_ids.next("b"),
                    "source_order": len(blocks),
                    "page_index": page_index,
                }
            )
            blocks.append(block)
            source_text = _translation_source_text(block)
            sentences = [source_text] if block["type"] == "table" else split_sentence_text(source_text)
            for sentence_index, sentence in enumerate(sentences):
                translation_units.append(
                    make_translation_unit(
                        unit_ids,
                        block,
                        len(translation_units),
                        sentence_index,
                        sentence,
                    )
                )
    status = "SUCCESS" if blocks else "FAILED"
    markdown = render_markdown(blocks) if blocks else ""
    diagnostics = {
        "page_count": context["summary"]["page_count"],
        "successful_page_count": context["summary"]["page_count"],
        "failed_page_count": 0,
        "failed_pages": [],
        "skipped_empty_block_count": skipped_empty,
        "ignored_image_count": 0,
        "ignored_text_box_count": 0,
    }
    if not blocks:
        diagnostics["document_reason"] = "no_ocr_text"
    summary = {
        "mode": "markdown",
        "json_output_path": str(json_path),
        "markdown_output_path": str(markdown_path),
        "block_count": len(blocks),
        "translation_unit_count": len(translation_units),
        "table_count": sum(block["type"] == "table" for block in blocks),
        "skipped_empty_block_count": skipped_empty,
        "ignored_image_count": 0,
        "ignored_text_box_count": 0,
        "page_count": context["summary"]["page_count"],
        "successful_page_count": context["summary"]["page_count"],
        "failed_page_count": 0,
    }
    data = {
        "document": {
            "source_path": context["source"]["path"],
            "source_format": context["source"]["format"],
            "route": "ocr_markdown_extraction",
            "fidelity_level": "ocr_markdown",
            "created_at": datetime.now().astimezone().isoformat(timespec="seconds"),
        },
        "markdown_path": str(markdown_path),
        "blocks": blocks,
        "translation_units": translation_units,
        "diagnostics": diagnostics,
        "summary": summary,
    }
    atomic_write_new_bundle(
        output_dir,
        {
            markdown_path.name: markdown,
            json_path.name: json.dumps(data, ensure_ascii=False, indent=2),
        },
    )
    result: dict[str, Any] = {"status": status, "summary": summary, "document_path": str(json_path)}
    if include_json:
        result["json"] = data
    return result


def _validate_context(context: Any, workspace: Path) -> None:
    if not isinstance(context, dict):
        raise ValidationError("OCR context must contain an object.")
    if context.get("context_version") != CONTEXT_VERSION:
        raise ValidationError("unsupported OCR context_version.")
    if context.get("instruction_version") != INSTRUCTION_VERSION:
        raise ValidationError("unsupported OCR instruction_version.")
    source = context.get("source")
    tasks = context.get("tasks")
    summary = context.get("summary")
    if not isinstance(source, dict) or not isinstance(tasks, list) or not isinstance(summary, dict):
        raise ValidationError("OCR context source, tasks, and summary are required.")
    source_string_fields = ("path", "file_name", "format", "sha256")
    if any(
        not isinstance(source.get(name), str) or not source[name].strip()
        for name in source_string_fields
    ):
        raise ValidationError("OCR context source identity is incomplete.")
    if not isinstance(source.get("size_bytes"), int) or source["size_bytes"] < 0:
        raise ValidationError("OCR context source size_bytes must be non-negative.")
    _resolve_workspace_path(source.get("path"), workspace, "context source path", must_exist=False)
    page_count = summary.get("page_count")
    task_count = summary.get("task_count")
    if not isinstance(page_count, int) or page_count < 1 or task_count != page_count or len(tasks) != page_count:
        raise ValidationError("OCR context page/task counts are inconsistent.")
    page_indexes: set[int] = set()
    required = {
        "page_index",
        "url",
        "instruction",
        "mime_type",
        "expires_at",
        "bucket",
        "object_key",
    }
    for task in tasks:
        if not isinstance(task, dict) or not required.issubset(task):
            raise ValidationError("OCR context contains an invalid task.")
        page_index = task["page_index"]
        if not isinstance(page_index, int) or isinstance(page_index, bool) or page_index in page_indexes:
            raise ValidationError("OCR context page indexes must be unique integers.")
        for name in required - {"page_index"}:
            if not isinstance(task[name], str) or not task[name].strip():
                raise ValidationError(f"OCR context task {name} must be a non-empty string.")
        page_indexes.add(page_index)
    if page_indexes != set(range(page_count)):
        raise ValidationError("OCR context page indexes must be continuous from zero.")


def _resolve_supported_file(local_path: Any, workspace: Path) -> Path:
    source = _resolve_workspace_path(local_path, workspace, "local_path", must_exist=True)
    if not source.is_file():
        raise ValidationError(f"local_path does not point to an existing file: {source}")
    if source.suffix.lower() not in SUPPORTED_OCR_EXTENSIONS:
        raise ValidationError(f"local_path must point to an image or .pdf file: {source}")
    return source


def _resolve_workspace_path(value: Any, workspace: Path, name: str, must_exist: bool) -> Path:
    if not isinstance(value, str) or not value.strip():
        raise ValidationError(f"{name} must be a non-empty string.")
    path = Path(value).expanduser().resolve()
    if not path.is_relative_to(workspace):
        raise ValidationError(f"{name} must be inside workspace: {workspace}")
    if must_exist and not path.exists():
        raise ValidationError(f"{name} does not point to an existing path: {path}")
    return path


def _translation_source_text(block: dict[str, Any]) -> str:
    markdown = str(block["markdown"])
    if block["type"] == "table":
        return markdown
    if block["type"] == "heading":
        return markdown.lstrip("#").strip()
    if block["type"] == "list_item":
        for marker in ("- ", "* ", "+ "):
            if markdown.startswith(marker):
                return markdown[len(marker) :].strip()
        if ". " in markdown[:5]:
            return markdown.split(". ", 1)[1].strip()
    return markdown


def _pdf_image_format(value: str | None = None) -> str:
    if value is None:
        raw = os.getenv(PDF_IMAGE_FORMAT_ENV, "").strip()
        if not raw:
            return DEFAULT_OCR_PDF_IMAGE_FORMAT
        source = PDF_IMAGE_FORMAT_ENV
        candidate = raw
    else:
        source = "image_format"
        candidate = value
    normalized = candidate.strip().lower()
    if normalized in {"jpeg", "jpg"}:
        return "jpeg"
    if normalized == "png":
        return "png"
    raise ConfigurationError(f"{source} must be jpeg or png.")


def _pdf_image_payload(image_format: str) -> tuple[str, str]:
    if image_format == "jpeg":
        return "image/jpeg", ".jpg"
    return "image/png", ".png"


def _sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as file_obj:
        for chunk in iter(lambda: file_obj.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _positive_int_env(name: str, default: int) -> int:
    raw = os.getenv(name, "").strip()
    if not raw:
        return default
    try:
        value = int(raw)
    except ValueError as exc:
        raise ConfigurationError(f"{name} must be a positive integer.") from exc
    if value <= 0:
        raise ConfigurationError(f"{name} must be a positive integer.")
    return value

import json
import re
import shutil
import subprocess
from collections import Counter, defaultdict
from datetime import datetime
from math import atan2, degrees
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Any, Callable
from uuid import uuid4

import fitz
from docx import Document
from docx.oxml.ns import qn
from docx.oxml.table import CT_Tbl
from docx.oxml.text.paragraph import CT_P
from docx.table import Table, _Cell
from docx.text.paragraph import Paragraph
from pypdf import PdfReader

from contract_mcp.errors import ConfigurationError, ValidationError
from contract_mcp.atomic_io import atomic_write_new_bundle
from contract_mcp.project_paths import workspace_root
from contract_mcp.text_processing import normalize_inline_text, normalize_text, split_sentence_text


HEADING_STYLE = re.compile(r"(?:heading|标题)\s*(\d+)", re.IGNORECASE)
LIST_LEVEL_SUFFIX = re.compile(r"\s+(\d+)$")
LIST_STYLE_HINTS = ("list", "bullet", "number", "项目符号", "编号")
CHINESE_NUMBER = "零〇一二三四五六七八九十百千万两壹贰叁肆伍陆柒捌玖拾佰仟"
VISIBLE_SECTION_NUMBER = re.compile(
    rf"^\s*(?:"
    rf"第[\d{CHINESE_NUMBER}]+[章节条款项]|"
    rf"\d+(?:\.\d+)+(?=\s|$|[^\d.])|"
    rf"\d+、\s*|"
    rf"\d+[.)）](?=\s|$)|"
    rf"[（(]\d+[）)]\s*|"
    rf"[{CHINESE_NUMBER}]+、\s*"
    rf")"
)
ORDERED_NUMBER_FORMATS = {
    "decimal",
    "decimalEnclosedCircle",
    "decimalEnclosedFullstop",
    "decimalEnclosedParen",
    "decimalZero",
    "lowerLetter",
    "lowerRoman",
    "upperLetter",
    "upperRoman",
}
DRAWING_BLIP = "{http://schemas.openxmlformats.org/drawingml/2006/main}blip"
VML_IMAGE_DATA = "{urn:schemas-microsoft-com:vml}imagedata"
W_TXBX_CONTENT = "{http://schemas.openxmlformats.org/wordprocessingml/2006/main}txbxContent"
W_PARAGRAPH = "{http://schemas.openxmlformats.org/wordprocessingml/2006/main}p"
W_TEXT = "{http://schemas.openxmlformats.org/wordprocessingml/2006/main}t"
W_TAB = "{http://schemas.openxmlformats.org/wordprocessingml/2006/main}tab"
W_BREAK = "{http://schemas.openxmlformats.org/wordprocessingml/2006/main}br"
W_CARRIAGE_RETURN = "{http://schemas.openxmlformats.org/wordprocessingml/2006/main}cr"
MC_ALTERNATE_CONTENT = "{http://schemas.openxmlformats.org/markup-compatibility/2006}AlternateContent"
MC_CHOICE = "{http://schemas.openxmlformats.org/markup-compatibility/2006}Choice"
MC_FALLBACK = "{http://schemas.openxmlformats.org/markup-compatibility/2006}Fallback"
SUPPORTED_EXTENSIONS = {".doc", ".docx", ".pdf"}
DOC_CONVERSION_TIMEOUT_SECONDS = 120
WATERMARK_MIN_STYLE_OCCURRENCES = 3
WATERMARK_MIN_TEXT_REPETITIONS = 2
WATERMARK_MIN_ROTATION_DEGREES = 5.0
WATERMARK_ANGLE_BUCKET_DEGREES = 5
PDF_STRONG_LINE_END = re.compile(r"""(?:[。？！!?]|(?<!\d)\.)[”’"']*$""")
PDF_TOC_DOT_LEADER = re.compile(r"\.{3,}\s*\d+\s*$")
PDF_SHORT_SECTION_MAX_LENGTH = 40


class IdFactory:
    def __init__(self) -> None:
        self._counters: dict[str, int] = {}

    def next(self, prefix: str) -> str:
        self._counters[prefix] = self._counters.get(prefix, 0) + 1
        return f"{prefix}{self._counters[prefix]:06d}"


class TextBoxContent:
    def __init__(self, element: Any) -> None:
        self.element = element


def _selected_alternate_content_branch(element: Any) -> bool:
    for ancestor in element.iterancestors():
        if ancestor.tag not in {MC_CHOICE, MC_FALLBACK}:
            continue
        alternate_content = ancestor.getparent()
        if alternate_content is None or alternate_content.tag != MC_ALTERNATE_CONTENT:
            continue
        branches = [
            branch
            for branch in alternate_content
            if branch.tag in {MC_CHOICE, MC_FALLBACK}
        ]
        selected = next(
            (
                branch
                for branch in branches
                if branch.tag == MC_CHOICE
                and any(descendant.tag == W_TXBX_CONTENT for descendant in branch.iter())
            ),
            None,
        )
        if selected is None:
            selected = next(
                (branch for branch in branches if branch.tag == MC_FALLBACK),
                None,
            )
        if ancestor is not selected:
            return False
    return True


def iter_text_box_contents(container: Any) -> list[TextBoxContent]:
    contents: list[TextBoxContent] = []
    for element in container.iter(W_TXBX_CONTENT):
        if any(ancestor.tag == W_TXBX_CONTENT for ancestor in element.iterancestors()):
            continue
        if _selected_alternate_content_branch(element):
            contents.append(TextBoxContent(element))
    return contents


def iter_body_items(document: Any) -> list[Paragraph | Table | TextBoxContent]:
    items: list[Paragraph | Table | TextBoxContent] = []
    for child in document.element.body.iterchildren():
        if isinstance(child, CT_P):
            items.append(Paragraph(child, document))
        elif isinstance(child, CT_Tbl):
            items.append(Table(child, document))
        items.extend(iter_text_box_contents(child))
    return items


def _belongs_to_text_box(element: Any, text_box: Any) -> bool:
    return next(
        (
            ancestor
            for ancestor in element.iterancestors()
            if ancestor.tag == W_TXBX_CONTENT
        ),
        None,
    ) is text_box


def text_box_text(text_box: TextBoxContent) -> str:
    paragraphs: list[str] = []
    for paragraph in text_box.element.iter(W_PARAGRAPH):
        pieces: list[str] = []
        for element in paragraph.iter():
            if not _belongs_to_text_box(element, text_box.element):
                continue
            if element.tag == W_TEXT and element.text:
                pieces.append(element.text)
            elif element.tag == W_TAB:
                pieces.append("\t")
            elif element.tag in {W_BREAK, W_CARRIAGE_RETURN}:
                pieces.append("\n")
        text = normalize_inline_text("".join(pieces))
        if text:
            paragraphs.append(text)
    return normalize_text("\n".join(paragraphs)).strip()


def heading_level(paragraph: Paragraph) -> int | None:
    style = paragraph.style
    style_id = style.style_id if style is not None else ""
    style_name = style.name if style is not None else ""
    match = HEADING_STYLE.search(style_id) or HEADING_STYLE.search(style_name)
    if match is None:
        return None
    return max(1, min(int(match.group(1)), 6))


def child_value(element: Any, child_tag: str) -> str | None:
    if element is None:
        return None
    child = element.find(qn(child_tag))
    return child.get(qn("w:val")) if child is not None else None


def direct_paragraph_num_pr(paragraph: Paragraph) -> Any | None:
    paragraph_properties = paragraph._p.pPr
    if paragraph_properties is not None and paragraph_properties.numPr is not None:
        return paragraph_properties.numPr
    return None


def style_num_pr(paragraph: Paragraph) -> Any | None:
    style = paragraph.style
    style_properties = style._element.pPr if style is not None else None
    return style_properties.numPr if style_properties is not None else None


def numbering_format(paragraph: Paragraph, num_id: str, level: int) -> str | None:
    numbering = paragraph.part.numbering_part.element
    abstract_num_id: str | None = None
    for num in numbering.findall(qn("w:num")):
        if num.get(qn("w:numId")) == num_id:
            abstract_num_id = child_value(num, "w:abstractNumId")
            break
    if abstract_num_id is None:
        return None
    for abstract_num in numbering.findall(qn("w:abstractNum")):
        if abstract_num.get(qn("w:abstractNumId")) != abstract_num_id:
            continue
        levels = abstract_num.findall(qn("w:lvl"))
        selected = next((item for item in levels if item.get(qn("w:ilvl")) == str(level)), None)
        if selected is None and levels:
            selected = levels[0]
        return child_value(selected, "w:numFmt")
    return None


def has_visible_section_number(text: str) -> bool:
    return VISIBLE_SECTION_NUMBER.match(text) is not None


def style_has_list_hint(paragraph: Paragraph) -> bool:
    style = paragraph.style
    style_name = style.name if style is not None else ""
    style_id = style.style_id if style is not None else ""
    candidates = (style_name, style_id, style_name.lower(), style_id.lower())
    return any(hint in candidate for hint in LIST_STYLE_HINTS for candidate in candidates)


def list_metadata(paragraph: Paragraph) -> dict[str, Any] | None:
    style_name = paragraph.style.name if paragraph.style is not None else ""
    lowered_style = style_name.lower()
    has_list_style = style_has_list_hint(paragraph)
    num_pr = direct_paragraph_num_pr(paragraph) or (style_num_pr(paragraph) if has_list_style else None)
    num_id = child_value(num_pr, "w:numId")
    level_value = child_value(num_pr, "w:ilvl")
    if num_id is None and not has_list_style:
        return None
    if level_value is not None and level_value.isdigit():
        level = int(level_value)
    else:
        suffix = LIST_LEVEL_SUFFIX.search(style_name)
        level = max(int(suffix.group(1)) - 1, 0) if suffix else 0
    if "bullet" in lowered_style or "项目符号" in style_name:
        list_type = "unordered"
    elif "number" in lowered_style or "编号" in style_name:
        list_type = "ordered"
    elif num_id is not None:
        num_format = numbering_format(paragraph, num_id, level)
        if num_format == "bullet":
            list_type = "unordered"
        elif num_format in ORDERED_NUMBER_FORMATS:
            list_type = "ordered"
        else:
            return None
    else:
        list_type = "unordered"
    return {"level": level, "list_type": list_type}


def markdown_list_item(text: str, level: int, list_type: str) -> str:
    marker = "-" if list_type == "unordered" else "1."
    return f"{'  ' * level}{marker} {text}"


def is_vertical_merge_continuation(cell: _Cell) -> bool:
    vertical_merge = cell._tc.tcPr.find(qn("w:vMerge"))
    if vertical_merge is None:
        return False
    return vertical_merge.get(qn("w:val")) != "restart"


def markdown_cell_text(cell: _Cell) -> str:
    text = normalize_text("\n".join(paragraph.text for paragraph in cell.paragraphs)).strip()
    return text.replace("|", "\\|").replace("\n", "<br>")


def table_matrix(table: Table) -> list[list[str]]:
    rows: list[list[str]] = []
    column_count = max((len(row.cells) for row in table.rows), default=0)
    for row in table.rows:
        seen_cells: set[int] = set()
        values: list[str] = []
        for cell in row.cells:
            cell_key = id(cell._tc)
            if cell_key in seen_cells or is_vertical_merge_continuation(cell):
                values.append("")
            else:
                values.append(markdown_cell_text(cell))
                seen_cells.add(cell_key)
        values.extend([""] * (column_count - len(values)))
        rows.append(values)
    return rows


def markdown_table(rows: list[list[str]]) -> str:
    if not rows:
        return ""
    column_count = max(len(row) for row in rows)
    normalized_rows = [row + [""] * (column_count - len(row)) for row in rows]

    def row_text(row: list[str]) -> str:
        return f"| {' | '.join(row)} |"

    return "\n".join(
        [row_text(normalized_rows[0]), row_text(["---"] * column_count)]
        + [row_text(row) for row in normalized_rows[1:]]
    )


def render_markdown(blocks: list[dict[str, Any]]) -> str:
    rendered = ""
    previous_type: str | None = None
    for block in blocks:
        separator = "\n" if previous_type == "list_item" and block["type"] == "list_item" else "\n\n"
        if not rendered:
            separator = ""
        rendered += separator + block["markdown"]
        previous_type = block["type"]
    return rendered.rstrip() + "\n" if rendered else ""


def make_translation_unit(
    ids: IdFactory,
    block: dict[str, Any],
    source_order: int,
    sentence_index: int,
    source_text: str,
) -> dict[str, Any]:
    return {
        "unit_id": ids.next("tu"),
        "source_order": source_order,
        "block_id": block["block_id"],
        "block_type": block["type"],
        "sentence_index": sentence_index,
        "source_text": source_text,
        "target_text": "",
        "status": "pending_translation",
    }


def document_diagnostics(
    document: Any,
    text_box_count: int = 0,
    ignored_text_box_count: int | None = None,
) -> dict[str, int]:
    body = document.element.body
    detected_text_box_count = len(iter_text_box_contents(body))
    return {
        "ignored_image_count": len(body.findall(f".//{DRAWING_BLIP}"))
        + len(body.findall(f".//{VML_IMAGE_DATA}")),
        "text_box_count": text_box_count,
        "ignored_text_box_count": (
            detected_text_box_count - text_box_count
            if ignored_text_box_count is None
            else ignored_text_box_count
        ),
    }


def empty_diagnostics() -> dict[str, int]:
    return {
        "ignored_image_count": 0,
        "text_box_count": 0,
        "ignored_text_box_count": 0,
    }


def _document_data(
    source_path: Path,
    markdown_path: Path,
    source_format: str,
    blocks: list[dict[str, Any]],
    translation_units: list[dict[str, Any]],
    diagnostics: dict[str, int],
    created_at: str | None = None,
) -> dict[str, Any]:
    return {
        "document": {
            "source_path": str(source_path),
            "source_format": source_format,
            "route": "docx_markdown_extraction",
            "fidelity_level": "markdown",
            "created_at": created_at or datetime.now().astimezone().isoformat(timespec="seconds"),
        },
        "markdown_path": str(markdown_path),
        "blocks": blocks,
        "translation_units": translation_units,
        "diagnostics": diagnostics,
        "summary": {},
    }


def _extract_word_markdown(
    document: Any,
    source_path: Path,
    markdown_path: Path,
    source_format: str,
    created_at: str | None = None,
) -> tuple[str, dict[str, Any]]:
    block_ids = IdFactory()
    unit_ids = IdFactory()
    blocks: list[dict[str, Any]] = []
    translation_units: list[dict[str, Any]] = []
    text_box_count = 0
    ignored_text_box_count = 0
    for item in iter_body_items(document):
        if isinstance(item, TextBoxContent):
            text = text_box_text(item)
            if not text:
                ignored_text_box_count += 1
                continue
            block = {
                "block_id": block_ids.next("b"),
                "source_order": len(blocks),
                "type": "text_box",
                "markdown": text,
            }
            blocks.append(block)
            translation_units.append(
                make_translation_unit(unit_ids, block, len(translation_units), 0, text)
            )
            text_box_count += 1
            continue
        if isinstance(item, Table):
            table_markdown = markdown_table(table_matrix(item))
            if not table_markdown:
                continue
            block = {
                "block_id": block_ids.next("b"),
                "source_order": len(blocks),
                "type": "table",
                "markdown": table_markdown,
            }
            blocks.append(block)
            translation_units.append(
                make_translation_unit(unit_ids, block, len(translation_units), 0, table_markdown)
            )
            continue
        text = normalize_inline_text(item.text)
        if not text:
            continue
        level = heading_level(item)
        list_info = None if has_visible_section_number(text) else list_metadata(item)
        block = {
            "block_id": block_ids.next("b"),
            "source_order": len(blocks),
            "type": "paragraph",
            "markdown": text,
        }
        if level is not None:
            block.update({"type": "heading", "level": level, "markdown": f"{'#' * level} {text}"})
        elif list_info is not None:
            block.update(
                {
                    "type": "list_item",
                    "level": list_info["level"],
                    "list_type": list_info["list_type"],
                    "markdown": markdown_list_item(text, list_info["level"], list_info["list_type"]),
                }
            )
        blocks.append(block)
        for sentence_index, sentence in enumerate(split_sentence_text(text)):
            translation_units.append(
                make_translation_unit(unit_ids, block, len(translation_units), sentence_index, sentence)
            )
    markdown = render_markdown(blocks)
    data = _document_data(
        source_path,
        markdown_path,
        source_format,
        blocks,
        translation_units,
        document_diagnostics(document, text_box_count, ignored_text_box_count),
        created_at,
    )
    return markdown, data


def extract_docx_markdown(
    source_path: Path,
    markdown_path: Path,
    created_at: str | None = None,
) -> tuple[str, dict[str, Any]]:
    document = Document(source_path)
    markdown, data = _extract_word_markdown(document, source_path, markdown_path, "docx", created_at)
    return markdown, data


def _paragraph_chunks(text: str) -> list[str]:
    normalized = normalize_text(text)
    chunks = re.split(r"\n\s*\n+", normalized)
    paragraphs: list[str] = []
    for chunk in chunks:
        paragraph = normalize_inline_text(chunk)
        if paragraph:
            paragraphs.append(paragraph)
    return paragraphs


def _pdf_paragraph_chunks(text: str) -> list[str]:
    paragraphs: list[str] = []
    buffered_lines: list[str] = []

    def flush_buffer() -> None:
        if not buffered_lines:
            return
        paragraph = normalize_inline_text("\n".join(buffered_lines))
        if paragraph:
            paragraphs.append(paragraph)
        buffered_lines.clear()

    for raw_line in normalize_text(text).splitlines():
        line = normalize_inline_text(raw_line)
        if not line:
            flush_buffer()
            continue
        if PDF_TOC_DOT_LEADER.search(line):
            flush_buffer()
            paragraphs.append(line)
            continue

        starts_section = VISIBLE_SECTION_NUMBER.match(line) is not None
        if starts_section:
            flush_buffer()
            if len(line) <= PDF_SHORT_SECTION_MAX_LENGTH and not PDF_STRONG_LINE_END.search(line):
                paragraphs.append(line)
                continue

        buffered_lines.append(line)
        if PDF_STRONG_LINE_END.search(line):
            flush_buffer()

    flush_buffer()
    return paragraphs


def _pdf_line_text(line: dict[str, Any]) -> str:
    return normalize_inline_text(
        "".join(str(span.get("text", "")) for span in line.get("spans", []))
    )


def _rotated_pdf_line_style(line: dict[str, Any]) -> tuple[Any, ...] | None:
    direction = line.get("dir")
    if not isinstance(direction, (list, tuple)) or len(direction) != 2:
        return None
    angle = degrees(atan2(float(direction[1]), float(direction[0])))
    if abs(angle) < WATERMARK_MIN_ROTATION_DEGREES:
        return None

    spans = line.get("spans", [])
    if not spans:
        return None
    angle_bucket = (
        round(angle / WATERMARK_ANGLE_BUCKET_DEGREES) * WATERMARK_ANGLE_BUCKET_DEGREES
    )
    fonts = tuple(sorted({str(span.get("font", "")) for span in spans}))
    sizes = tuple(sorted({round(float(span.get("size", 0.0)), 1) for span in spans}))
    colors = tuple(sorted({int(span.get("color", 0)) for span in spans}))
    return angle_bucket, fonts, sizes, colors


def _detect_tiled_watermark_texts(source_path: Path) -> list[set[str]]:
    page_candidates: list[set[str]] = []
    try:
        with fitz.open(source_path) as document:
            for page in document:
                style_lines: dict[tuple[Any, ...], list[str]] = defaultdict(list)
                for block in page.get_text("dict").get("blocks", []):
                    for line in block.get("lines", []):
                        text = _pdf_line_text(line)
                        style = _rotated_pdf_line_style(line)
                        if text and style is not None:
                            style_lines[style].append(text)

                candidates: set[str] = set()
                for texts in style_lines.values():
                    if len(texts) < WATERMARK_MIN_STYLE_OCCURRENCES:
                        continue
                    if Counter(texts).most_common(1)[0][1] < WATERMARK_MIN_TEXT_REPETITIONS:
                        continue
                    candidates.update(texts)
                page_candidates.append(candidates)
    except (RuntimeError, ValueError):
        return []
    return page_candidates


def _remove_detected_watermark_lines(text: str, candidates: set[str]) -> tuple[str, int]:
    if not candidates:
        return text, 0
    kept_lines: list[str] = []
    removed_count = 0
    for line in text.splitlines():
        if normalize_inline_text(line) in candidates:
            removed_count += 1
        else:
            kept_lines.append(line)
    return "\n".join(kept_lines), removed_count


def extract_pdf_markdown(
    source_path: Path,
    markdown_path: Path,
    created_at: str | None = None,
) -> tuple[str, dict[str, Any]]:
    reader = PdfReader(str(source_path))
    watermark_texts = _detect_tiled_watermark_texts(source_path)
    block_ids = IdFactory()
    unit_ids = IdFactory()
    blocks: list[dict[str, Any]] = []
    translation_units: list[dict[str, Any]] = []
    removed_watermark_line_count = 0
    watermark_affected_page_count = 0
    for page_index, page in enumerate(reader.pages):
        candidates = watermark_texts[page_index] if page_index < len(watermark_texts) else set()
        page_text, removed_count = _remove_detected_watermark_lines(page.extract_text() or "", candidates)
        removed_watermark_line_count += removed_count
        if removed_count:
            watermark_affected_page_count += 1
        for text in _pdf_paragraph_chunks(page_text):
            block = {
                "block_id": block_ids.next("b"),
                "source_order": len(blocks),
                "type": "paragraph",
                "markdown": text,
            }
            blocks.append(block)
            for sentence_index, sentence in enumerate(split_sentence_text(text)):
                translation_units.append(
                    make_translation_unit(unit_ids, block, len(translation_units), sentence_index, sentence)
                )
    if not blocks:
        raise ValidationError(f"PDF did not contain extractable text: {source_path}")
    markdown = render_markdown(blocks)
    diagnostics = empty_diagnostics()
    diagnostics.update(
        {
            "removed_watermark_line_count": removed_watermark_line_count,
            "watermark_affected_page_count": watermark_affected_page_count,
        }
    )
    data = _document_data(
        source_path,
        markdown_path,
        "pdf",
        blocks,
        translation_units,
        diagnostics,
        created_at,
    )
    return markdown, data


def find_doc_converter() -> str:
    converter = shutil.which("soffice") or shutil.which("libreoffice")
    if converter is None:
        raise ConfigurationError("DOC extraction requires LibreOffice/soffice on PATH.")
    return converter


def convert_doc_to_docx(source_path: Path, output_dir: Path) -> Path:
    converter = find_doc_converter()
    profile_dir = output_dir / "lo-profile"
    profile_dir.mkdir(parents=True, exist_ok=True)
    completed = subprocess.run(
        [
            converter,
            f"-env:UserInstallation={profile_dir.as_uri()}",
            "--headless",
            "--convert-to",
            "docx",
            "--outdir",
            str(output_dir),
            str(source_path),
        ],
        check=False,
        capture_output=True,
        text=True,
        timeout=DOC_CONVERSION_TIMEOUT_SECONDS,
    )
    converted_path = output_dir / f"{source_path.stem}.docx"
    if completed.returncode != 0 or not converted_path.exists():
        detail = (completed.stderr or completed.stdout or "").strip()
        suffix = f": {detail}" if detail else ""
        raise ValidationError(f"failed to convert DOC to DOCX: {source_path}{suffix}")
    return converted_path


def extract_doc_markdown(
    source_path: Path,
    markdown_path: Path,
    converter: Callable[[Path, Path], Path] = convert_doc_to_docx,
    created_at: str | None = None,
) -> tuple[str, dict[str, Any]]:
    with TemporaryDirectory() as temp_dir:
        converted_path = converter(source_path, Path(temp_dir))
        document = Document(converted_path)
        return _extract_word_markdown(document, source_path, markdown_path, "doc", created_at)


def extract_document_markdown(
    source_path: Path,
    markdown_path: Path,
    doc_converter: Callable[[Path, Path], Path] = convert_doc_to_docx,
) -> tuple[str, dict[str, Any]]:
    extension = source_path.suffix.lower()
    if extension == ".docx":
        return extract_docx_markdown(source_path, markdown_path)
    if extension == ".pdf":
        return extract_pdf_markdown(source_path, markdown_path)
    if extension == ".doc":
        return extract_doc_markdown(source_path, markdown_path, doc_converter)
    raise ValidationError(f"local_path must point to a .doc, .docx, or .pdf file: {source_path}")


def write_docx_markdown_outputs(
    source_path: Path,
    output_dir: Path,
    doc_converter: Callable[[Path, Path], Path] = convert_doc_to_docx,
    include_json: bool = False,
) -> dict[str, Any]:
    if not isinstance(include_json, bool):
        raise ValidationError("include_json must be a boolean when provided.")
    output_path = output_dir / f"{source_path.stem}.json"
    markdown_path = output_dir / f"{source_path.stem}.md"
    markdown, data = extract_document_markdown(source_path, markdown_path, doc_converter)
    diagnostics = data["diagnostics"]
    summary = {
        "mode": "markdown",
        "json_output_path": str(output_path),
        "markdown_output_path": str(markdown_path),
        "block_count": len(data["blocks"]),
        "translation_unit_count": len(data["translation_units"]),
        "table_count": sum(block["type"] == "table" for block in data["blocks"]),
        "text_box_count": diagnostics["text_box_count"],
        "ignored_image_count": diagnostics["ignored_image_count"],
        "ignored_text_box_count": diagnostics["ignored_text_box_count"],
    }
    data["summary"] = summary
    atomic_write_new_bundle(
        output_dir,
        {
            markdown_path.name: markdown,
            output_path.name: json.dumps(data, ensure_ascii=False, indent=2),
        },
    )
    result: dict[str, Any] = {"summary": summary, "document_path": str(output_path)}
    if include_json:
        result["json"] = data
    return result


class DocxMarkdownService:
    def __init__(
        self,
        workspace: Path | None = None,
        doc_converter: Callable[[Path, Path], Path] = convert_doc_to_docx,
    ) -> None:
        self._workspace = (workspace or workspace_root()).resolve()
        self._doc_converter = doc_converter

    def extract(self, local_path: str, include_json: bool = False) -> dict[str, Any]:
        source = self._resolve_supported_file(local_path)
        output_dir = source.parent / "docx-markdown" / f"job_{uuid4().hex}"
        return write_docx_markdown_outputs(source, output_dir, self._doc_converter, include_json)

    def _resolve_supported_file(self, local_path: str) -> Path:
        if not isinstance(local_path, str) or not local_path.strip():
            raise ValidationError("local_path must be a non-empty string.")
        source = Path(local_path).expanduser().resolve()
        if not source.is_relative_to(self._workspace):
            raise ValidationError(f"local_path must be inside workspace: {self._workspace}")
        if not source.exists() or not source.is_file():
            raise ValidationError(f"local_path does not point to an existing file: {source}")
        if source.suffix.lower() not in SUPPORTED_EXTENSIONS:
            raise ValidationError(f"local_path must point to a .doc, .docx, or .pdf file: {source}")
        return source

"""Sensitive-word review branch: scan contract context blocks against a REVIEW catalog."""

from __future__ import annotations

import json
from collections import deque
from pathlib import Path
from typing import Any, Protocol
from uuid import uuid4

from contract_mcp.atomic_io import atomic_write_json
from contract_mcp.errors import ValidationError
from contract_mcp.project_paths import workspace_root
from contract_mcp.review_context import resolve_review_path
from contract_mcp.review_glossary import ReviewSensitiveWordCatalog


SENSITIVE_WORD_REVIEW_DIR = "sensitive-word-review"
RESULT_FILE_NAME = "sensitive-word-review.json"
SCHEMA_VERSION = "1.0"
STATUS_SUCCESS = "SUCCESS"
STATUS_PARTIAL = "PARTIAL"
STATUS_UNKNOWN = "UNKNOWN"
PERSISTENCE_FAILED_WARNING = "RESULT_PERSISTENCE_FAILED"


class SensitiveWordCatalog(Protocol):
    """Provides merged detection items and glossary completeness metadata."""

    def load(self) -> dict[str, Any]:
        """Return catalog payload used by the scanner.

        Expected keys:
        - status: SUCCESS | PARTIAL | UNKNOWN (glossary completeness for scan)
        - source: str (e.g. live, cache, none)
        - degraded: bool
        - catalog_version: str | None
        - warnings: list
        - dictionary_count: int
        - source_rule_count: int
        - merged_keyword_count: int
        - detection_items: list of {keywords, sources[{glossary_id, glossary_name, risk_type}]}
        """


class FixedSensitiveWordCatalog:
    """Injectable catalog for tests and DI without live platform HTTP."""

    def __init__(self, payload: dict[str, Any]) -> None:
        self._payload = payload

    def load(self) -> dict[str, Any]:
        return dict(self._payload)


def merge_sensitive_rules(dictionaries: list[dict[str, Any]]) -> dict[str, Any]:
    """Merge multi-dictionary REVIEW rules into one catalog payload.

    Merge key is exact ``keywords`` string equality. Each input term is a source
    rule (including same-dictionary duplicates). Priority and other platform
    fields are ignored and never drop sources.

    Returns a FixedSensitiveWordCatalog-ready payload with detection_items and
    summary counts. Completeness metadata defaults to SUCCESS / merged.
    """
    if not isinstance(dictionaries, list):
        raise ValidationError("dictionaries must be an array.")

    # keywords -> list of sources in input order (stable sort later)
    grouped: dict[str, list[dict[str, Any]]] = {}
    keyword_order: list[str] = []
    source_rule_count = 0

    for dict_index, dictionary in enumerate(dictionaries):
        if not isinstance(dictionary, dict):
            raise ValidationError(f"dictionaries[{dict_index}] must be an object.")
        glossary_id = dictionary.get("glossary_id")
        if not isinstance(glossary_id, int) or isinstance(glossary_id, bool):
            raise ValidationError(
                f"dictionaries[{dict_index}].glossary_id must be an integer."
            )
        glossary_name = dictionary.get("glossary_name")
        if not isinstance(glossary_name, str) or not glossary_name.strip():
            raise ValidationError(
                f"dictionaries[{dict_index}].glossary_name must be a non-empty string."
            )
        glossary_name = glossary_name.strip()
        terms = dictionary.get("sensitive_terms", [])
        if not isinstance(terms, list):
            raise ValidationError(
                f"dictionaries[{dict_index}].sensitive_terms must be an array."
            )
        for term_index, term in enumerate(terms):
            if not isinstance(term, dict):
                raise ValidationError(
                    f"dictionaries[{dict_index}].sensitive_terms[{term_index}] "
                    "must be an object."
                )
            keywords = term.get("keywords")
            if not isinstance(keywords, str) or not keywords:
                raise ValidationError(
                    f"dictionaries[{dict_index}].sensitive_terms[{term_index}].keywords "
                    "must be a non-empty string."
                )
            risk_type = term.get("risk_type")
            if not isinstance(risk_type, str) or not risk_type.strip():
                raise ValidationError(
                    f"dictionaries[{dict_index}].sensitive_terms[{term_index}].risk_type "
                    "must be a non-empty string."
                )
            source = {
                "glossary_id": glossary_id,
                "glossary_name": glossary_name,
                "risk_type": risk_type.strip(),
            }
            if keywords not in grouped:
                grouped[keywords] = []
                keyword_order.append(keywords)
            grouped[keywords].append(source)
            source_rule_count += 1

    detection_items: list[dict[str, Any]] = []
    for keywords in keyword_order:
        sources = list(grouped[keywords])
        # Stable sort: equal keys keep input relative order.
        sources.sort(
            key=lambda item: (
                item["glossary_id"],
                item["risk_type"],
                item["glossary_name"],
            )
        )
        detection_items.append({"keywords": keywords, "sources": sources})

    return {
        "status": STATUS_SUCCESS,
        "source": "merged",
        "degraded": False,
        "catalog_version": None,
        "warnings": [],
        "dictionary_count": len(dictionaries),
        "source_rule_count": source_rule_count,
        "merged_keyword_count": len(detection_items),
        "detection_items": detection_items,
    }


class MultiDictionaryCatalog:
    """Catalog that merges platform-like dictionary payloads then serves them."""

    def __init__(
        self,
        dictionaries: list[dict[str, Any]],
        *,
        status: str = STATUS_SUCCESS,
        source: str = "merged",
        degraded: bool = False,
        catalog_version: str | None = None,
        warnings: list[Any] | None = None,
    ) -> None:
        payload = merge_sensitive_rules(dictionaries)
        payload["status"] = status
        payload["source"] = source
        payload["degraded"] = degraded
        payload["catalog_version"] = catalog_version
        payload["warnings"] = list(warnings or [])
        self._payload = payload

    def load(self) -> dict[str, Any]:
        return dict(self._payload)


class UnavailableSensitiveWordCatalog:
    """Default catalog when REVIEW sync is not configured (ticket 12)."""

    def load(self) -> dict[str, Any]:
        return {
            "status": STATUS_UNKNOWN,
            "source": "none",
            "degraded": False,
            "catalog_version": None,
            "warnings": ["REVIEW sensitive-word catalog is not configured."],
            "dictionary_count": 0,
            "source_rule_count": 0,
            "merged_keyword_count": 0,
            "detection_items": [],
        }


class ContractSensitiveWordReviewService:
    def __init__(
        self,
        workspace: Path | None = None,
        catalog: SensitiveWordCatalog | None = None,
        max_result_bytes: int | None = None,
    ) -> None:
        self._workspace = (workspace or workspace_root()).resolve()
        # Default: REVIEW catalog from env (ticket 12). Inject Fixed/Unavailable for tests.
        self._catalog = catalog if catalog is not None else ReviewSensitiveWordCatalog.from_env()
        # None: no size cap. When set, oversized payloads fail explicitly (no silent truncation).
        self._max_result_bytes = max_result_bytes

    def scan(self, arguments: dict[str, Any]) -> dict[str, Any]:
        context_path = resolve_review_path(
            arguments.get("context_path"), self._workspace, "context_path"
        )
        context = _load_json_object(context_path, "review context")
        contract_id = _non_empty_string(context.get("contract_id"), "contract_id")
        documents = _normalized_context_documents(context)

        catalog = _normalize_catalog(self._catalog.load())
        catalog_status = catalog["status"]
        detection_items = catalog["detection_items"]

        hit_documents: list[dict[str, Any]] = []
        scanned_block_count = 0
        hit_count = 0
        matched_block_count = 0

        if catalog_status != STATUS_UNKNOWN:
            for document in documents:
                scanned_block_count += len(document["blocks"])
                hit_blocks = _scan_document_blocks(document["blocks"], detection_items)
                if not hit_blocks:
                    continue
                matched_block_count += len(hit_blocks)
                hit_count += sum(len(block["matches"]) for block in hit_blocks)
                hit_documents.append(
                    {
                        "document_id": document["document_id"],
                        "file_name": document["file_name"],
                        "blocks": hit_blocks,
                    }
                )

        if catalog_status == STATUS_UNKNOWN:
            status = STATUS_UNKNOWN
            scanned_block_count = sum(len(document["blocks"]) for document in documents)
        else:
            status = catalog_status

        warnings = list(catalog["warnings"])
        result: dict[str, Any] = {
            "schema_version": SCHEMA_VERSION,
            "status": status,
            "contract_id": contract_id,
            "result_path": None,
            "glossary": {
                "source": catalog["source"],
                "degraded": catalog["degraded"],
                "catalog_version": catalog["catalog_version"],
                "warnings": list(catalog["warnings"]),
            },
            "summary": {
                "document_count": len(documents),
                "scanned_block_count": scanned_block_count,
                "dictionary_count": catalog["dictionary_count"],
                "source_rule_count": catalog["source_rule_count"],
                "merged_keyword_count": catalog["merged_keyword_count"],
                "matched_document_count": len(hit_documents),
                "matched_block_count": matched_block_count,
                "hit_count": hit_count,
            },
            "documents": hit_documents,
            "warnings": warnings,
        }
        _reject_oversized_result(result, self._max_result_bytes)

        result_path = _prepare_result_path(self._workspace)
        if result_path is None:
            result["result_path"] = None
            if PERSISTENCE_FAILED_WARNING not in result["warnings"]:
                result["warnings"].append(PERSISTENCE_FAILED_WARNING)
            return result

        result["result_path"] = str(result_path)
        try:
            atomic_write_json(result_path, result)
        except Exception:
            result["result_path"] = None
            if PERSISTENCE_FAILED_WARNING not in result["warnings"]:
                result["warnings"].append(PERSISTENCE_FAILED_WARNING)
            _cleanup_result_dir(result_path.parent)

        return result


def _scan_document_blocks(
    blocks: list[dict[str, Any]],
    detection_items: list[dict[str, Any]],
) -> list[dict[str, Any]]:
    matcher = _AhoCorasickMatcher.from_detection_items(detection_items)
    hit_blocks: list[dict[str, Any]] = []
    for block in blocks:
        markdown = block["markdown"]
        matches: list[dict[str, Any]] = []
        for start, end, keyword in matcher.find_all(markdown):
            matched_text = markdown[start:end]
            matches.append(
                {
                    "keywords": keyword,
                    "matched_text": matched_text,
                    "start": start,
                    "end": end,
                    "sources": matcher.sources_for(keyword),
                }
            )
        if not matches:
            continue
        matches.sort(key=lambda match: (match["start"], match["end"], match["keywords"]))
        hit_block: dict[str, Any] = {
            "block_id": block["block_id"],
            "source_order": block["source_order"],
            "block_markdown": markdown,
            "matches": matches,
        }
        if "page_index" in block:
            hit_block["page_index"] = block["page_index"]
        hit_blocks.append(hit_block)
    hit_blocks.sort(key=lambda item: item["source_order"])
    return hit_blocks


class _AhoCorasickMatcher:
    """Pure-Python multi-pattern automaton for high-recall literal matching.

    Reports every occurrence of every distinct keywords string, including:
    - contained keywords (short and long both hit)
    - overlapping distinct keywords
    - repeated occurrences
    - self-overlapping keywords (e.g. ``aaa`` in ``aaaa`` at starts 0 and 1)

    Identical keywords from multiple detection items are merged into one pattern
    (sources combined and sorted) so each keywords string is scanned once.
    Matching is case-sensitive original-string equality with no normalization.
    """

    def __init__(self, keyword_to_sources: dict[str, list[dict[str, Any]]]) -> None:
        self._keyword_to_sources = keyword_to_sources
        self.pattern_count = len(keyword_to_sources)
        self._goto: list[dict[str, int]] = [{}]
        self._fail: list[int] = [0]
        self._out: list[list[str]] = [[]]
        for keyword in keyword_to_sources:
            self._insert(keyword)
        self._build_failure_links()

    @classmethod
    def from_detection_items(
        cls, detection_items: list[dict[str, Any]]
    ) -> "_AhoCorasickMatcher":
        """Build matcher; merge duplicate keywords into one pattern with combined sources."""
        merged: dict[str, list[dict[str, Any]]] = {}
        for item in detection_items:
            keyword = item["keywords"]
            if not keyword:
                continue
            bucket = merged.setdefault(keyword, [])
            # Keep every source rule (no content-based dedup); stable-sort later.
            for source in item["sources"]:
                bucket.append(dict(source))
        for keyword, sources in merged.items():
            sources.sort(
                key=lambda item: (
                    item["glossary_id"],
                    item["risk_type"],
                    item["glossary_name"],
                )
            )
        return cls(merged)

    def sources_for(self, keyword: str) -> list[dict[str, Any]]:
        return list(self._keyword_to_sources[keyword])

    def find_all(self, text: str) -> list[tuple[int, int, str]]:
        """Return (start, end, keyword) for every hit, including overlaps/self-overlaps."""
        if not self._keyword_to_sources or not text:
            return []
        results: list[tuple[int, int, str]] = []
        state = 0
        for index, char in enumerate(text):
            while state != 0 and char not in self._goto[state]:
                state = self._fail[state]
            state = self._goto[state].get(char, 0)
            for keyword in self._out[state]:
                end = index + 1
                start = end - len(keyword)
                results.append((start, end, keyword))
        return results

    def _insert(self, keyword: str) -> None:
        state = 0
        for char in keyword:
            nxt = self._goto[state].get(char)
            if nxt is None:
                nxt = len(self._goto)
                self._goto[state][char] = nxt
                self._goto.append({})
                self._fail.append(0)
                self._out.append([])
            state = nxt
        if keyword not in self._out[state]:
            self._out[state].append(keyword)

    def _build_failure_links(self) -> None:
        queue: deque[int] = deque()
        for nxt in self._goto[0].values():
            self._fail[nxt] = 0
            queue.append(nxt)
        while queue:
            state = queue.popleft()
            for char, nxt in self._goto[state].items():
                queue.append(nxt)
                fail_state = self._fail[state]
                while fail_state != 0 and char not in self._goto[fail_state]:
                    fail_state = self._fail[fail_state]
                self._fail[nxt] = self._goto[fail_state].get(char, 0)
                # Propagate output links so nested/suffix keywords also fire.
                if self._out[self._fail[nxt]]:
                    self._out[nxt] = list(self._out[nxt]) + list(
                        self._out[self._fail[nxt]]
                    )


def _find_literal_occurrences(text: str, keyword: str) -> list[tuple[int, int]]:
    """Case-sensitive original-string finds; next search starts at start+1 (self-overlap ok).

    Kept as a single-keyword reference; multi-keyword scanning uses `_AhoCorasickMatcher`.
    """
    occurrences: list[tuple[int, int]] = []
    start = 0
    length = len(keyword)
    while True:
        index = text.find(keyword, start)
        if index < 0:
            break
        occurrences.append((index, index + length))
        start = index + 1
    return occurrences


def _normalize_catalog(payload: dict[str, Any]) -> dict[str, Any]:
    if not isinstance(payload, dict):
        raise ValidationError("sensitive-word catalog must be an object.")
    status = payload.get("status", STATUS_UNKNOWN)
    if status not in {STATUS_SUCCESS, STATUS_PARTIAL, STATUS_UNKNOWN}:
        raise ValidationError(
            f"sensitive-word catalog status must be {STATUS_SUCCESS}, "
            f"{STATUS_PARTIAL}, or {STATUS_UNKNOWN}."
        )
    raw_items = payload.get("detection_items", [])
    if not isinstance(raw_items, list):
        raise ValidationError("sensitive-word catalog detection_items must be an array.")
    detection_items: list[dict[str, Any]] = []
    for index, item in enumerate(raw_items):
        if not isinstance(item, dict):
            raise ValidationError(f"detection_items[{index}] must be an object.")
        keywords = item.get("keywords")
        if not isinstance(keywords, str) or not keywords:
            raise ValidationError(
                f"detection_items[{index}].keywords must be a non-empty string."
            )
        sources = _normalize_sources(item.get("sources"), index)
        detection_items.append({"keywords": keywords, "sources": sources})

    warnings = payload.get("warnings", [])
    if not isinstance(warnings, list):
        raise ValidationError("sensitive-word catalog warnings must be an array.")

    return {
        "status": status,
        "source": payload.get("source") if isinstance(payload.get("source"), str) else "none",
        "degraded": bool(payload.get("degraded", False)),
        "catalog_version": payload.get("catalog_version"),
        "warnings": list(warnings),
        "dictionary_count": _non_negative_int(
            payload.get("dictionary_count", 0), "dictionary_count"
        ),
        "source_rule_count": _non_negative_int(
            payload.get("source_rule_count", 0), "source_rule_count"
        ),
        "merged_keyword_count": _non_negative_int(
            payload.get("merged_keyword_count", len(detection_items)),
            "merged_keyword_count",
        ),
        "detection_items": detection_items,
    }


def _normalize_sources(value: Any, item_index: int) -> list[dict[str, Any]]:
    if not isinstance(value, list) or not value:
        raise ValidationError(
            f"detection_items[{item_index}].sources must be a non-empty array."
        )
    sources: list[dict[str, Any]] = []
    for source_index, source in enumerate(value):
        if not isinstance(source, dict):
            raise ValidationError(
                f"detection_items[{item_index}].sources[{source_index}] must be an object."
            )
        glossary_id = source.get("glossary_id")
        if not isinstance(glossary_id, int):
            raise ValidationError(
                f"detection_items[{item_index}].sources[{source_index}].glossary_id "
                "must be an integer."
            )
        glossary_name = source.get("glossary_name")
        if not isinstance(glossary_name, str) or not glossary_name.strip():
            raise ValidationError(
                f"detection_items[{item_index}].sources[{source_index}].glossary_name "
                "must be a non-empty string."
            )
        risk_type = source.get("risk_type")
        if not isinstance(risk_type, str) or not risk_type.strip():
            raise ValidationError(
                f"detection_items[{item_index}].sources[{source_index}].risk_type "
                "must be a non-empty string."
            )
        sources.append(
            {
                "glossary_id": glossary_id,
                "glossary_name": glossary_name.strip(),
                "risk_type": risk_type.strip(),
            }
        )
    sources.sort(
        key=lambda item: (item["glossary_id"], item["risk_type"], item["glossary_name"])
    )
    return sources


def _normalized_context_documents(context: dict[str, Any]) -> list[dict[str, Any]]:
    documents = context.get("documents")
    if not isinstance(documents, list) or not documents:
        raise ValidationError("documents must be a non-empty array.")
    normalized: list[dict[str, Any]] = []
    for doc_index, document in enumerate(documents):
        if not isinstance(document, dict):
            raise ValidationError(f"documents[{doc_index}] must be an object.")
        document_id = _non_empty_string(
            document.get("document_id"), f"documents[{doc_index}].document_id"
        )
        file_name = document.get("file_name")
        if not isinstance(file_name, str) or not file_name.strip():
            # Fall back to source path basename when present (context always sets file_name).
            source_path = document.get("source_path")
            if isinstance(source_path, str) and source_path.strip():
                file_name = Path(source_path).name
            else:
                raise ValidationError(
                    f"documents[{doc_index}].file_name must be a non-empty string."
                )
        blocks = document.get("blocks")
        if not isinstance(blocks, list) or not blocks:
            raise ValidationError(
                f"documents[{doc_index}].blocks must be a non-empty array."
            )
        normalized_blocks: list[dict[str, Any]] = []
        for block_index, block in enumerate(blocks):
            if not isinstance(block, dict):
                raise ValidationError(
                    f"documents[{doc_index}].blocks[{block_index}] must be an object."
                )
            block_id = _non_empty_string(
                block.get("block_id"),
                f"documents[{doc_index}].blocks[{block_index}].block_id",
            )
            source_order = block.get("source_order")
            if not isinstance(source_order, int):
                raise ValidationError(
                    f"documents[{doc_index}].blocks[{block_index}].source_order "
                    "must be an integer."
                )
            markdown = block.get("markdown")
            if not isinstance(markdown, str) or not markdown:
                raise ValidationError(
                    f"documents[{doc_index}].blocks[{block_index}].markdown "
                    "must be a non-empty string."
                )
            normalized_block: dict[str, Any] = {
                "block_id": block_id,
                "source_order": source_order,
                "markdown": markdown,
            }
            if isinstance(block.get("page_index"), int):
                normalized_block["page_index"] = block["page_index"]
            normalized_blocks.append(normalized_block)
        normalized_blocks.sort(key=lambda item: item["source_order"])
        normalized.append(
            {
                "document_id": document_id,
                "file_name": file_name.strip()
                if isinstance(file_name, str)
                else str(file_name),
                "blocks": normalized_blocks,
            }
        )
    return normalized


def _reject_oversized_result(result: dict[str, Any], max_result_bytes: int | None) -> None:
    """Fail explicitly when the full result exceeds a configured transport budget.

    The scanner never drops matches to fit a size limit; oversized payloads raise
    ValidationError so callers see a hard failure instead of a silent partial list.
    """
    if max_result_bytes is None:
        return
    if max_result_bytes < 1:
        raise ValidationError("max_result_bytes must be a positive integer when set.")
    encoded = json.dumps(result, ensure_ascii=False).encode("utf-8")
    if len(encoded) > max_result_bytes:
        raise ValidationError(
            f"sensitive-word review result exceeds max_result_bytes="
            f"{max_result_bytes} ({len(encoded)} bytes); "
            "matches are not truncated — reduce catalog scope or raise the limit."
        )


def _prepare_result_path(workspace: Path) -> Path | None:
    output_dir = (
        workspace
        / "contract-review-mcp"
        / SENSITIVE_WORD_REVIEW_DIR
        / f"job_{uuid4().hex}"
    )
    try:
        output_dir.mkdir(parents=True, exist_ok=False)
        return output_dir / RESULT_FILE_NAME
    except Exception:
        return None


def _cleanup_result_dir(output_dir: Path) -> None:
    if not output_dir.exists():
        return
    try:
        for child in output_dir.iterdir():
            child.unlink(missing_ok=True)
        output_dir.rmdir()
    except OSError:
        pass


def _load_json_object(path: Path, name: str) -> dict[str, Any]:
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except json.JSONDecodeError as exc:
        raise ValidationError(f"{name} must contain valid JSON: {path}") from exc
    if not isinstance(payload, dict):
        raise ValidationError(f"{name} must contain a JSON object.")
    return payload


def _non_empty_string(value: Any, name: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ValidationError(f"{name} must be a non-empty string.")
    return value.strip()


def _non_negative_int(value: Any, name: str) -> int:
    if not isinstance(value, int) or isinstance(value, bool) or value < 0:
        raise ValidationError(f"{name} must be a non-negative integer.")
    return value

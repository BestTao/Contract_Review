from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import threading
import time
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Sequence

from contract_mcp.docx_markdown import DocxMarkdownService
from contract_mcp.review_context import ContractReviewContextService
from contract_mcp.review_external_facts import normalize_external_facts
from contract_mcp.review_facts import ContractReviewFactsService
from contract_mcp.review_report import ContractReviewReportService
from contract_mcp.review_scoring import ContractReviewScoringService
from contract_mcp.review_sensitive_words import ContractSensitiveWordReviewService
from contract_mcp.review_spec import validate_review_spec
from contract_mcp.review_spec_store import ReviewSpecStore
from contract_mcp.workspace import WorkspaceDownloader

from .auth import Identity
from .config import DEFAULT_SPEC_NAME
from .providers import HttpJsonExternalFactsProvider, HttpMultipartOCRProvider, ProviderError
from .reporting import (
    compose_markdown_report,
    render_html_report,
    write_docx_report,
    write_pdf_report,
)
from .result_shaping import (
    build_contract_metadata,
    build_derived_fields,
    build_subcheck_appendix,
    derive_risk_findings,
    with_item_level_fields,
)
from .review_store import ReviewStore, TaskConflictError
from .sensitive_words import catalog_from_file


OCR_IMAGE_SUFFIXES = {".png", ".jpg", ".jpeg", ".tif", ".tiff", ".bmp", ".webp"}


class ServiceError(RuntimeError):
    def __init__(self, code: int, message: str, details: dict[str, Any] | None = None):
        super().__init__(message)
        self.code = code
        self.message = message
        self.details = details or {}


def _sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _write_json(path: Path, payload: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")


def _read_json(path: Path) -> dict[str, Any]:
    with path.open("r", encoding="utf-8-sig") as handle:
        payload = json.load(handle)
    if not isinstance(payload, dict):
        raise ValueError(f"{path.name} must contain a JSON object")
    return payload


def _normalize_evidence_text(value: Any) -> str:
    if not isinstance(value, str):
        return ""
    text = value.replace("<br>", "").replace("<br/>", "").replace("<br />", "")
    text = re.sub(r"(?m)^\s{0,3}#{1,6}\s*", "", text)
    return re.sub(r"\s+", "", text)


def _env_positive_float(name: str, default: float) -> float:
    raw = os.getenv(name)
    if raw is None or not raw.strip():
        return default
    try:
        value = float(raw)
    except ValueError as exc:
        raise ServiceError(40000, f"{name} must be a positive number") from exc
    if value <= 0:
        raise ServiceError(40000, f"{name} must be a positive number")
    return value


class ReviewJobService:
    """Persistent seven-tool review service.

    The external caller (an MCP agent or the local worker) answers manifest and
    extraction tasks. This service never invents facts or scores.
    """

    def __init__(
        self,
        *,
        workspace: Path,
        rules_dir: Path,
        store: ReviewStore | None = None,
        sensitive_catalog: Any | None = None,
        lease_seconds: float | None = None,
        ttl_seconds: float | None = None,
        max_input_mb: int = 10,
        max_documents: int = 20,
        async_prepare: bool = False,
        async_finalize: bool = False,
        ocr_provider: Any | None = None,
        external_facts_provider: Any | None = None,
    ) -> None:
        self.workspace = Path(workspace).expanduser().resolve()
        self.rules_dir = Path(rules_dir).expanduser().resolve()
        self.workspace.mkdir(parents=True, exist_ok=True)
        self.store = store or ReviewStore(self.workspace / "review.sqlite3")
        self.lease_seconds = lease_seconds or _env_positive_float(
            "CONTRACT_REVIEW_LEASE_SECONDS", 600.0
        )
        self.ttl_seconds = ttl_seconds or (
            _env_positive_float("CONTRACT_REVIEW_JOB_TTL_HOURS", 24.0) * 3600.0
        )
        self.max_input_mb = max_input_mb
        self.max_documents = max_documents
        self.async_prepare = async_prepare
        self.async_finalize = async_finalize
        self._background_lock = threading.RLock()
        self._preparing: set[str] = set()
        self._finalizing: set[str] = set()
        self.ocr_provider = (
            ocr_provider if ocr_provider is not None else HttpMultipartOCRProvider.from_env()
        )
        self.external_facts_provider = (
            external_facts_provider
            if external_facts_provider is not None
            else HttpJsonExternalFactsProvider.from_env()
        )
        self.spec_store = ReviewSpecStore(self.workspace)
        self.docx = DocxMarkdownService(self.workspace)
        self.context = ContractReviewContextService(self.workspace, self.spec_store)
        self.facts = ContractReviewFactsService(self.workspace)
        self.scoring = ContractReviewScoringService(
            self.workspace, spec_store=self.spec_store
        )
        self.report = ContractReviewReportService(self.workspace)
        if sensitive_catalog is None:
            dictionary_path = (os.getenv("CONTRACT_REVIEW_SENSITIVE_WORDS_FILE") or "").strip()
            if dictionary_path:
                sensitive_catalog = catalog_from_file(dictionary_path)
        self.sensitive = ContractSensitiveWordReviewService(
            self.workspace, catalog=sensitive_catalog
        )

    # ------------------------------------------------------------------
    # rules and capabilities
    # ------------------------------------------------------------------
    def list_rules(self) -> list[dict[str, Any]]:
        rules: list[dict[str, Any]] = []
        for path in sorted(self.rules_dir.glob("*.json")):
            try:
                spec = _read_json(path)
                validate_review_spec(spec)
                rules.append(
                    {
                        "spec_name": spec["spec_name"],
                        "display_name": spec["spec_display_name"],
                        "status": spec["status"],
                        "max_score": spec["total_score"],
                        "applies_to": spec.get("applies_to"),
                        "sha256": _sha256_file(path),
                    }
                )
            except Exception:
                continue
        return rules

    def capabilities(self) -> dict[str, Any]:
        return {
            "ok": True,
            "name": "contract-review-service",
            "version": "0.6.0",
            "default_spec": DEFAULT_SPEC_NAME,
            "rules": self.list_rules(),
            "flow": [
                "review_start -> review_next_task -> review_submit (loop until type=done) -> review_finalize -> review_result",
            ],
            "tools": [
                "review_start",
                "review_next_task",
                "review_submit",
                "review_finalize",
                "review_result",
                "review_capabilities",
                "review_contract (deprecated one-step entry; default async, optional wait_seconds)",
            ],
            "limits": [
                "v0.5 accepts Chinese .docx, text-layer .pdf, markdown documents, images with OCR, or public HTTP(S) URLs.",
                "OCR uses an optional generic HTTP gateway (CONTRACT_REVIEW_OCR_URL) or caller-supplied Markdown; external facts use external_facts.",
                "LLM, sensitive-word dictionary and external facts are configured by the caller/deployment.",
                "Rule-engine output is pre-screening, not a legal opinion or final approval.",
            ],
            "configuration": {
                "llm": [
                    "CONTRACT_REVIEW_LLM_BASE_URL",
                    "CONTRACT_REVIEW_LLM_API_KEY",
                    "CONTRACT_REVIEW_LLM_MODEL",
                ],
                "sensitive_words": "CONTRACT_REVIEW_SENSITIVE_WORDS_FILE",
                "external_facts": "review_start.external_facts / CLI --external-facts",
                "api_tokens": "CONTRACT_REVIEW_API_TOKENS",
            },
        }

    def _install_rule(self, spec_name: str) -> tuple[dict[str, Any], str]:
        if not isinstance(spec_name, str) or not re.fullmatch(
            r"[A-Za-z][A-Za-z0-9_-]{2,63}", spec_name
        ):
            raise ServiceError(40002, f"invalid spec_name: {spec_name!r}")
        path = (self.rules_dir / f"{spec_name}.json").resolve()
        if path.parent != self.rules_dir or not path.is_file():
            available = [item["spec_name"] for item in self.list_rules()]
            raise ServiceError(
                40002,
                f"unknown spec_name: {spec_name}; available: {', '.join(available)}",
            )
        rule_bytes = path.read_bytes()
        try:
            spec = json.loads(rule_bytes.decode("utf-8-sig"))
            validate_review_spec(spec)
        except Exception as exc:
            raise ServiceError(40002, f"invalid rule {path.name}: {exc}") from exc
        if spec["spec_name"] != spec_name:
            raise ServiceError(40002, f"rule file name/name mismatch: {path.name}")
        self.spec_store.import_spec({"spec_json": spec, "overwrite": True})
        return spec, hashlib.sha256(rule_bytes).hexdigest()

    # ------------------------------------------------------------------
    # input normalization
    # ------------------------------------------------------------------
    def _normalize_local_file(self, value: str | Path) -> Path:
        path = Path(value).expanduser().resolve()
        if not path.is_file():
            raise ServiceError(40000, f"input file does not exist: {path}")
        allowed = {".docx", ".pdf"}
        if self.ocr_provider is not None:
            allowed |= OCR_IMAGE_SUFFIXES
        if path.suffix.lower() not in allowed:
            raise ServiceError(
                40000,
                f"unsupported input format {path.suffix!r}; use .docx or text-layer .pdf",
            )
        if path.stat().st_size > self.max_input_mb * 1024 * 1024:
            raise ServiceError(40000, f"input file exceeds {self.max_input_mb} MB")
        return path

    @staticmethod
    def _unique_name(name: str, used: set[str], index: int) -> str:
        clean = Path(name).name or f"document-{index}"
        if clean in used:
            clean = f"{Path(clean).stem}-{index}{Path(clean).suffix}"
        used.add(clean)
        return clean

    def _write_markdown_documents(
        self, job_dir: Path, documents: list[dict[str, Any]]
    ) -> list[dict[str, Any]]:
        doc_dir = job_dir / "input" / "markdown"
        doc_dir.mkdir(parents=True, exist_ok=True)
        inputs: list[dict[str, Any]] = []
        used: set[str] = set()
        for index, document in enumerate(documents, start=1):
            if not isinstance(document, dict):
                raise ServiceError(40000, f"documents[{index - 1}] must be an object")
            name = document.get("file_name")
            markdown = document.get("markdown")
            if not isinstance(name, str) or not name.strip():
                raise ServiceError(40000, f"documents[{index - 1}].file_name is required")
            if not isinstance(markdown, str) or not markdown.strip():
                raise ServiceError(40000, f"documents[{index - 1}].markdown is required")
            name = self._unique_name(name.strip(), used, index)
            chunks = [
                chunk.strip()
                for chunk in re.split(r"\r?\n\s*\r?\n", markdown)
                if chunk.strip()
            ]
            if not chunks:
                raise ServiceError(40000, f"documents[{index - 1}] has no markdown blocks")
            blocks = [
                {
                    "block_id": f"b{block_index:06d}",
                    "source_order": block_index - 1,
                    "type": "paragraph",
                    "markdown": chunk,
                }
                for block_index, chunk in enumerate(chunks, start=1)
            ]
            markdown_path = doc_dir / f"{index:03d}.md"
            markdown_path.write_text(markdown, encoding="utf-8")
            companion = {
                "document": {
                    "source_path": name,
                    "source_format": "markdown",
                    "route": "markdown_input",
                },
                "markdown_path": str(markdown_path),
                "blocks": blocks,
                "translation_units": [],
                "diagnostics": {
                    "ignored_image_count": 0,
                    "text_box_count": 0,
                    "ignored_text_box_count": 0,
                },
                "summary": {"block_count": len(blocks)},
            }
            companion_path = doc_dir / f"{index:03d}.json"
            _write_json(companion_path, companion)
            inputs.append(
                {
                    "kind": "markdown",
                    "file_name": name,
                    "path": str(companion_path),
                    "sha256": _sha256_file(companion_path),
                    "size_bytes": companion_path.stat().st_size,
                }
            )
        return inputs

    def _write_ocr_companion(
        self, job_dir: Path, file_name: str, markdown: str, index: int
    ) -> str:
        if not isinstance(markdown, str) or not markdown.strip():
            raise ServiceError(42001, f"OCR returned empty markdown for {file_name}")
        chunks = [
            chunk.strip()
            for chunk in re.split(r"\r?\n\s*\r?\n", markdown)
            if chunk.strip()
        ]
        if not chunks:
            raise ServiceError(42001, f"OCR returned no markdown blocks for {file_name}")
        doc_dir = job_dir / "input" / "markdown"
        doc_dir.mkdir(parents=True, exist_ok=True)
        markdown_path = doc_dir / f"ocr_{index:03d}.md"
        markdown_path.write_text(markdown, encoding="utf-8")
        companion = {
            "document": {
                "source_path": Path(file_name).name,
                "source_format": "ocr_markdown",
                "route": "ocr_provider",
            },
            "markdown_path": str(markdown_path),
            "blocks": [
                {
                    "block_id": f"b{i:06d}",
                    "source_order": i - 1,
                    "type": "paragraph",
                    "markdown": chunk,
                }
                for i, chunk in enumerate(chunks, start=1)
            ],
            "translation_units": [],
            "diagnostics": {
                "ignored_image_count": 0,
                "text_box_count": 0,
                "ignored_text_box_count": 0,
            },
            "summary": {"block_count": len(chunks)},
        }
        companion_path = doc_dir / f"ocr_{index:03d}.json"
        _write_json(companion_path, companion)
        return str(companion_path)

    # ------------------------------------------------------------------
    # public seven-tool surface
    # ------------------------------------------------------------------
    def start(
        self,
        spec_name: str,
        *,
        identity: Identity,
        file_paths: Sequence[str | Path] | None = None,
        documents: list[dict[str, Any]] | None = None,
        file_url: str | None = None,
        file_urls: list[str] | None = None,
        file_names: list[str] | None = None,
        review_id: str | None = None,
        customer_type: str = "未知",
        external_facts: dict[str, Any] | None = None,
        contract_id: str | None = None,
    ) -> dict[str, Any]:
        self._install_rule(spec_name)
        local = list(file_paths or [])
        docs = list(documents or [])
        if file_url and file_urls:
            raise ServiceError(42004, "file_url and file_urls are mutually exclusive")
        urls: list[str] = []
        if file_url:
            urls.append(file_url)
        if file_urls:
            urls.extend(file_urls)
        modes = sum(bool(x) for x in (local, docs, urls))
        if modes == 0:
            raise ServiceError(40000, "provide file_paths, documents, or file_url(s)")
        if modes > 1:
            raise ServiceError(42004, "file_paths / documents / file_url(s) are mutually exclusive")
        if file_names and not urls:
            raise ServiceError(42004, "file_names is only valid with file_url(s)")
        if external_facts is not None and not isinstance(external_facts, dict):
            raise ServiceError(40000, "external_facts must be an object")
        if external_facts is not None:
            try:
                normalize_external_facts(external_facts)
            except Exception as exc:
                raise ServiceError(42002, f"invalid external_facts: {exc}") from exc

        now = datetime.now(timezone.utc)
        job_id = f"job_{now.strftime('%Y%m%dT%H%M%SZ')}_{uuid.uuid4().hex[:8]}"
        job_dir = self.workspace / "jobs" / job_id
        input_dir = job_dir / "input"
        input_dir.mkdir(parents=True, exist_ok=False)
        inputs: list[dict[str, Any]] = []
        previews: list[dict[str, Any]] = []
        used_names: set[str] = set()
        downloaded_workspace: str | None = None

        if local:
            if len(local) > self.max_documents:
                raise ServiceError(40000, f"at most {self.max_documents} files are allowed")
            for index, raw in enumerate(local, start=1):
                source = self._normalize_local_file(raw)
                name = self._unique_name(source.name, used_names, index)
                target = input_dir / name
                shutil.copy2(source, target)
                digest = _sha256_file(target)
                inputs.append(
                    {
                        "kind": "file",
                        "file_name": name,
                        "path": str(target),
                        "sha256": digest,
                        "size_bytes": target.stat().st_size,
                    }
                )
                previews.append(
                    {
                        "index": index - 1,
                        "file_name": name,
                        "size_bytes": target.stat().st_size,
                        "route": "PENDING",
                    }
                )
        elif docs:
            if len(docs) > self.max_documents:
                raise ServiceError(40000, f"at most {self.max_documents} documents are allowed")
            inputs = self._write_markdown_documents(job_dir, docs)
            previews = [
                {
                    "index": index,
                    "file_name": item["file_name"],
                    "size_bytes": item["size_bytes"],
                    "route": "MARKDOWN",
                }
                for index, item in enumerate(inputs)
            ]
        else:
            if len(urls) > self.max_documents:
                raise ServiceError(40000, f"at most {self.max_documents} URLs are allowed")
            if file_names and len(file_names) != len(urls):
                raise ServiceError(40004, "file_names count must equal file_urls count")
            downloader = WorkspaceDownloader(root=self.workspace)
            downloaded = downloader.download_oss_files(urls)
            downloaded_workspace = downloaded.get("workspace_path")
            downloaded_files = downloaded.get("files", [])
            if len(downloaded_files) != len(urls):
                raise ServiceError(42002, "download did not return one file per URL")
            for index, (item, url) in enumerate(zip(downloaded_files, urls), start=1):
                source = Path(item["workspace_path"])
                name = (
                    self._unique_name(file_names[index - 1], used_names, index)
                    if file_names
                    else self._unique_name(item["file_name"], used_names, index)
                )
                target = input_dir / name
                shutil.copy2(source, target)
                digest = _sha256_file(target)
                inputs.append(
                    {
                        "kind": "file",
                        "file_name": name,
                        "path": str(target),
                        "sha256": digest,
                        "size_bytes": target.stat().st_size,
                        "source_url": item.get("source_url"),
                    }
                )
                previews.append(
                    {
                        "index": index - 1,
                        "file_name": name,
                        "size_bytes": target.stat().st_size,
                        "route": "PENDING",
                    }
                )

        contract_id = (
            contract_id
            or review_id
            or (Path(inputs[0]["file_name"]).stem if inputs else job_id)
        )
        state = {
            "mode": "documents" if docs else "files",
            "inputs": inputs,
            "prepared": False,
            "extraction_planned": False,
            "external_facts": external_facts,
            "customer_type": customer_type,
            "review_id": review_id,
            "contract_id": contract_id,
            "warnings": [],
            "degraded_documents": [],
            "downloaded_workspace_path": downloaded_workspace,
        }
        self.store.create_job(
            job_id=job_id,
            tenant_id=identity.tenant_id,
            owner_id=identity.user_id,
            spec_name=spec_name,
            contract_id=contract_id,
            state=state,
            ttl_seconds=self.ttl_seconds,
        )
        if self.async_prepare:
            self._start_background_prepare(job_id)
        return {
            "ok": True,
            "job_id": job_id,
            "status": "PREPARING",
            "stage": "PREPARE",
            "spec_name": spec_name,
            "contract_id": contract_id,
            "files": previews,
        }

    def _require_job(self, job_id: str, identity: Identity) -> dict[str, Any]:
        job = self.store.get_job(job_id)
        if (
            job is None
            or job["tenant_id"] != identity.tenant_id
            or job["owner_id"] != identity.user_id
        ):
            raise ServiceError(42007, "job not found or not accessible")
        return job

    def _fail(self, job_id: str, error: Exception) -> None:
        job = self.store.get_job(job_id)
        if job is None:
            return
        code = error.code if isinstance(error, ServiceError) else 50000
        message = error.message if isinstance(error, ServiceError) else str(error)
        self.store.update_job(
            job_id,
            status="FAILED",
            stage="FAILED",
            error={"code": code, "message": message},
        )

    def _start_background_prepare(self, job_id: str) -> None:
        with self._background_lock:
            if job_id in self._preparing:
                return
            self._preparing.add(job_id)

        def run() -> None:
            try:
                job = self.store.get_job(job_id)
                if job and job["status"] == "PREPARING":
                    self._prepare_job(job)
            except Exception as exc:
                self._fail(job_id, exc)
            finally:
                with self._background_lock:
                    self._preparing.discard(job_id)

        threading.Thread(target=run, daemon=True).start()

    def _prepare_job(self, job: dict[str, Any]) -> None:
        state = job["state"]
        if state.get("prepared"):
            return
        job_id = job["job_id"]
        job_dir = self.workspace / "jobs" / job_id
        document_paths: list[str] = []
        for index, item in enumerate(state.get("inputs", []), start=1):
            path = Path(item["path"])
            if item.get("kind") == "markdown":
                companion = _read_json(path)
                blocks = companion.get("blocks") or []
                if not blocks:
                    raise ServiceError(42001, f"{item['file_name']} has no markdown blocks")
                document_paths.append(str(path))
                continue
            if path.suffix.lower() in OCR_IMAGE_SUFFIXES:
                if self.ocr_provider is None:
                    raise ServiceError(
                        42001,
                        f"{item['file_name']} is an image; OCR provider is not configured",
                    )
                try:
                    recognized = self.ocr_provider.recognize(
                        item["file_name"], path.read_bytes()
                    )
                    document_paths.append(
                        self._write_ocr_companion(
                            job_dir,
                            item["file_name"],
                            recognized.get("markdown", ""),
                            index,
                        )
                    )
                    state.setdefault("ocr_applied", []).append(item["file_name"])
                    continue
                except Exception as exc:
                    raise ServiceError(
                        42001, f"OCR failed for {item['file_name']}: {exc}"
                    ) from exc
            try:
                extracted = self.docx.extract(str(path), include_json=False)
            except Exception as exc:
                raise ServiceError(42002, f"cannot parse {item['file_name']}: {exc}") from exc
            document_path = Path(extracted["document_path"])
            companion = _read_json(document_path)
            text = "\n".join(
                str(block.get("markdown", ""))
                for block in companion.get("blocks", [])
                if isinstance(block, dict)
            )
            if not text.strip():
                if self.ocr_provider is not None:
                    try:
                        recognized = self.ocr_provider.recognize(
                            item["file_name"], path.read_bytes()
                        )
                        document_paths.append(
                            self._write_ocr_companion(
                                job_dir,
                                item["file_name"],
                                recognized.get("markdown", ""),
                                index,
                            )
                        )
                        state.setdefault("ocr_applied", []).append(item["file_name"])
                        continue
                    except Exception as exc:
                        raise ServiceError(
                            42001, f"OCR failed for {item['file_name']}: {exc}"
                        ) from exc
                raise ServiceError(
                    42001,
                    f"{item['file_name']} has no extractable text and no OCR provider is configured",
                )
            document_paths.append(str(document_path))

        context = self.context.build_context(
            {"contract_id": job["contract_id"], "document_paths": document_paths}
        )
        metadata_inputs = [json.loads(item) for item in context.get("metadata_inputs", [])]
        tasks: list[dict[str, Any]] = []
        for index, metadata_input in enumerate(metadata_inputs):
            document_id = metadata_input.get("document_id")
            if not isinstance(document_id, str) or not document_id:
                raise ServiceError(42003, f"metadata input {index} has no document_id")
            metadata_example = {
                "document_id": document_id,
                "document_type": "",
                "title": "",
                "summary": "",
                "topics": [],
                "parties": [],
            }
            tasks.append(
                {
                    "task_id": f"manifest_{document_id}",
                    "seq": index,
                    "type": "manifest",
                    "payload": {
                        "task": metadata_input,
                        "document_id": document_id,
                        "submit_shape": "metadata_results",
                        "result_example": {"metadata_results": [metadata_example]},
                    },
                }
            )
        self.store.add_tasks(job_id, tasks)
        state["prepared"] = True
        state["context_path"] = context["context_path"]
        state["manifest_task_count"] = len(tasks)
        self.store.update_job(
            job_id, status="RUNNING", stage="MANIFEST", state=state
        )

    def _plan_extraction(self, job: dict[str, Any]) -> None:
        job_id = job["job_id"]
        state = job["state"]
        tasks = self.store.list_tasks(job_id, task_type="manifest")
        if not tasks or any(task["status"] != "DONE" for task in tasks):
            raise ServiceError(42006, "manifest tasks are not all submitted")
        metadata_results: list[dict[str, Any]] = []
        for task in tasks:
            result = task.get("result")
            if not isinstance(result, dict) or not isinstance(
                result.get("metadata_results"), list
            ):
                raise ServiceError(42006, f"manifest result missing: {task['task_id']}")
            metadata_results.extend(result["metadata_results"])

        manifest = self.context.assemble_manifest(
            {
                "context_path": state["context_path"],
                "metadata_results": metadata_results,
                "allow_partial": False,
            }
        )
        if self.external_facts_provider and not state.get("external_facts"):
            documents = [
                {
                    "file_name": doc.get("file_name"),
                    "title": doc.get("title"),
                    "document_type": doc.get("document_type"),
                    "parties": doc.get("parties", []),
                    "summary": doc.get("semantic_summary"),
                }
                for doc in manifest.get("documents", [])
                if isinstance(doc, dict)
            ]
            try:
                fetched = self.external_facts_provider.fetch(
                    job["contract_id"], documents
                )
                if fetched:
                    normalize_external_facts(fetched)
                    state["external_facts"] = fetched
                    state.setdefault("warnings", []).append(
                        "EXTERNAL_FACTS_PROVIDER_INJECTED"
                    )
                else:
                    state.setdefault("warnings", []).append(
                        "EXTERNAL_FACTS_PROVIDER_EMPTY"
                    )
            except Exception as exc:
                state.setdefault("warnings", []).append(
                    f"EXTERNAL_FACTS_PROVIDER_FAILED: {str(exc)[:200]}"
                )
        plan_args: dict[str, Any] = {
            "manifest_path": manifest["manifest_path"],
            "spec_name": job["spec_name"],
            "planner_mode": "budget_v2",
        }
        try:
            plan = self.context.build_review_extraction_inputs(plan_args)
        except Exception as exc:
            message = str(exc)
            if "budget" not in message.lower() and "exceeds input" not in message.lower():
                raise
            plan_args["planning_options"] = {
                "max_input_tokens": 120000,
                "context_window_tokens": 128000,
            }
            plan = self.context.build_review_extraction_inputs(plan_args)
        extraction_inputs = plan.get("extraction_inputs", [])
        tasks: list[dict[str, Any]] = []
        base_seq = len(self.store.list_tasks(job_id))
        for index, raw_input in enumerate(extraction_inputs, start=base_seq):
            task_input = json.loads(raw_input)
            task_id = task_input.get("task_id")
            if not isinstance(task_id, str) or not task_id:
                raise ServiceError(42003, "extraction input has no task_id")
            tasks.append(
                {
                    "task_id": task_id,
                    "seq": index,
                    "type": "extraction",
                    "payload": {
                        "task": task_input,
                        "model_tier": task_input.get("model_tier", "default"),
                        "domain": task_input.get("domain"),
                    },
                }
            )
        self.store.add_tasks(job_id, tasks)
        state["extraction_planned"] = True
        state["manifest_path"] = manifest["manifest_path"]
        state["fact_plan_path"] = plan["fact_plan_path"]
        state["extraction_task_count"] = len(tasks)
        self.store.update_job(job_id, stage="EXTRACTION", state=state)

    def next_task(
        self,
        job_id: str,
        *,
        identity: Identity,
        task_type: str | None = None,
    ) -> dict[str, Any]:
        job = self._require_job(job_id, identity)
        if job["status"] == "FAILED":
            error = job.get("error") or {}
            raise ServiceError(
                int(error.get("code") or 50000),
                str(error.get("message") or "job failed"),
            )
        if job["status"] == "DONE":
            return {"ok": True, "job_id": job_id, "type": "done", "status": "DONE"}
        if job["status"] == "FINALIZING":
            return {
                "ok": True,
                "job_id": job_id,
                "type": "waiting",
                "stage": "FINALIZE",
                "message": "finalize is in progress; retry review_finalize",
            }
        if job["status"] == "PREPARING":
            with self._background_lock:
                preparing = job_id in self._preparing
            if preparing:
                return {
                    "ok": True,
                    "job_id": job_id,
                    "type": "waiting",
                    "stage": "PREPARE",
                    "message": "preparing documents; retry later",
                }
            try:
                self._prepare_job(job)
            except Exception as exc:
                self._fail(job_id, exc)
                raise
            job = self._require_job(job_id, identity)

        tasks = self.store.list_tasks(job_id)
        manifest_tasks = [task for task in tasks if task["type"] == "manifest"]
        if (
            manifest_tasks
            and all(task["status"] == "DONE" for task in manifest_tasks)
            and not job["state"].get("extraction_planned")
        ):
            try:
                self._plan_extraction(job)
            except Exception as exc:
                self._fail(job_id, exc)
                raise
            job = self._require_job(job_id, identity)
        task = self.store.claim_next_task(
            job_id,
            lease_owner=f"{identity.tenant_id}|{identity.user_id}",
            lease_seconds=self.lease_seconds,
            task_type=task_type,
        )
        if task is None:
            if self.store.all_tasks_done(job_id) and job["state"].get(
                "extraction_planned"
            ):
                return {"ok": True, "job_id": job_id, "type": "done", "status": job["status"]}
            return {
                "ok": True,
                "job_id": job_id,
                "type": "waiting",
                "stage": job["stage"],
                "message": "no task is currently available; retry later",
            }
        return {
            "ok": True,
            "job_id": job_id,
            "type": task["type"],
            "task_id": task["task_id"],
            "payload": task["payload"],
            "reissued": bool(task.get("reissued")),
        }

    @staticmethod
    def _validation_error(
        code: str, path: str, field: str, received: Any, expected: Any, message: str
    ) -> dict[str, Any]:
        return {
            "code": code,
            "path": path,
            "field": field,
            "received": received if isinstance(received, (str, int, float, bool, type(None))) else type(received).__name__,
            "expected": expected,
            "message": message,
        }

    @staticmethod
    def _raise_validation_errors(errors: list[dict[str, Any]]) -> None:
        if not errors:
            return
        raise ServiceError(
            42006,
            "submission validation failed",
            {
                "error_count": len(errors),
                "errors": errors[:50],
                "truncated": len(errors) > 50,
                "resubmittable": True,
                "note": "Task remains available for correction and resubmission.",
            },
        )

    @classmethod
    def _validate_metadata_result(
        cls, task: dict[str, Any], result: dict[str, Any]
    ) -> dict[str, Any]:
        errors: list[dict[str, Any]] = []
        if "metadata_results" in result:
            values = result["metadata_results"]
        elif "document_id" in result:
            values = [result]
        else:
            values = None
            errors.append(
                cls._validation_error(
                    "MANIFEST_SHAPE_INVALID",
                    "result",
                    "metadata_results",
                    sorted(result),
                    "{metadata_results:[...]}",
                    "manifest result must be {metadata_results:[...]}",
                )
            )
        item: dict[str, Any] | None = None
        if values is not None:
            if not isinstance(values, list) or len(values) != 1 or not isinstance(values[0], dict):
                errors.append(
                    cls._validation_error(
                        "MANIFEST_ITEM_INVALID",
                        "result.metadata_results",
                        "metadata_results",
                        values,
                        "one metadata object",
                        "manifest result must contain exactly one metadata object",
                    )
                )
            else:
                item = values[0]
        if item is not None:
            expected = task["payload"].get("document_id")
            if item.get("document_id") != expected:
                errors.append(
                    cls._validation_error(
                        "MANIFEST_DOCUMENT_ID_MISMATCH",
                        "result.metadata_results[0].document_id",
                        "document_id",
                        item.get("document_id"),
                        expected,
                        "metadata document_id does not match task",
                    )
                )
            for field in ("document_id", "document_type", "title", "summary"):
                if not isinstance(item.get(field), str) or not item[field].strip():
                    errors.append(
                        cls._validation_error(
                            "MANIFEST_FIELD_INVALID",
                            f"result.metadata_results[0].{field}",
                            field,
                            item.get(field),
                            "non-empty string",
                            f"metadata.{field} must be a non-empty string",
                        )
                    )
            for field in ("topics", "parties"):
                value = item.get(field)
                if not isinstance(value, list) or any(not isinstance(x, str) for x in value):
                    errors.append(
                        cls._validation_error(
                            "MANIFEST_FIELD_INVALID",
                            f"result.metadata_results[0].{field}",
                            field,
                            value,
                            "string array",
                            f"metadata.{field} must be a string array",
                        )
                    )
        cls._raise_validation_errors(errors)
        return {"metadata_results": [item]}  # type: ignore[list-item]

    def _validate_extraction_result(
        self,
        task: dict[str, Any],
        result: dict[str, Any],
        state: dict[str, Any],
    ) -> dict[str, Any]:
        errors: list[dict[str, Any]] = []
        expected = task["payload"].get("task", {})
        if result.get("task_id") != expected.get("task_id"):
            errors.append(
                self._validation_error(
                    "TASK_ID_MISMATCH",
                    "result.task_id",
                    "task_id",
                    result.get("task_id"),
                    expected.get("task_id"),
                    "extraction result task_id does not match",
                )
            )
        if result.get("domain") != expected.get("domain"):
            errors.append(
                self._validation_error(
                    "DOMAIN_MISMATCH",
                    "result.domain",
                    "domain",
                    result.get("domain"),
                    expected.get("domain"),
                    "extraction result domain does not match",
                )
            )
        forbidden = {
            "score",
            "status",
            "risk_level",
            "conclusion",
            "reason",
            "item_results",
            "subcheck_results",
        } & set(result)
        for field in sorted(forbidden):
            errors.append(
                self._validation_error(
                    "FORBIDDEN_REVIEW_FIELD",
                    f"result.{field}",
                    field,
                    result.get(field),
                    "not allowed",
                    "extraction result contains a final-review field",
                )
            )
        for field in ("facts", "signals", "extracted_fields"):
            if field in result and not isinstance(result[field], dict):
                errors.append(
                    self._validation_error(
                        "FACT_OBJECT_INVALID",
                        f"result.{field}",
                        field,
                        type(result.get(field)).__name__,
                        "object",
                        f"extraction result {field} must be an object",
                    )
                )
        if "facts" not in result:
            errors.append(
                self._validation_error(
                    "FACTS_REQUIRED",
                    "result.facts",
                    "facts",
                    None,
                    "object",
                    "extraction result facts is required",
                )
            )
        evidence = result.get("evidence")
        if evidence is not None and not isinstance(evidence, list):
            errors.append(
                self._validation_error(
                    "EVIDENCE_NOT_ARRAY",
                    "result.evidence",
                    "evidence",
                    type(evidence).__name__,
                    "array",
                    "extraction result evidence must be an array",
                )
            )
            evidence = []
        if not isinstance(evidence, list):
            evidence = []
        docs: dict[str, dict[str, Any]] = {}
        context_path = state.get("context_path")
        if context_path:
            try:
                context = _read_json(Path(context_path))
                docs = {
                    str(doc.get("document_id")): doc
                    for doc in context.get("documents", [])
                    if isinstance(doc, dict) and doc.get("document_id") is not None
                }
            except Exception as exc:
                errors.append(
                    self._validation_error(
                        "CONTEXT_UNAVAILABLE",
                        "result.evidence",
                        "context",
                        None,
                        "readable review context",
                        f"cannot validate evidence without context: {exc}",
                    )
                )
        review_spec = expected.get("review_spec") if isinstance(expected.get("review_spec"), dict) else {}
        mapping = review_spec.get("fact_path_subcheck_ids")
        if not isinstance(mapping, dict):
            mapping = {}
        for index, item in enumerate(evidence):
            prefix = f"result.evidence[{index}]"
            if not isinstance(item, dict):
                errors.append(
                    self._validation_error(
                        "EVIDENCE_ITEM_INVALID",
                        prefix,
                        "evidence",
                        type(item).__name__,
                        "object",
                        "evidence item must be an object",
                    )
                )
                continue
            fact_path = item.get("fact_path")
            if not isinstance(fact_path, str) or fact_path not in mapping:
                errors.append(
                    self._validation_error(
                        "EVIDENCE_FACT_PATH_INVALID",
                        prefix + ".fact_path",
                        "fact_path",
                        fact_path,
                        "one of this task's requested fact_paths",
                        "evidence fact_path is not requested by this task",
                    )
                )
            allowed_ids = mapping.get(fact_path, []) if isinstance(fact_path, str) else []
            subcheck_ids = item.get("subcheck_ids")
            if not isinstance(subcheck_ids, list) or not subcheck_ids:
                errors.append(
                    self._validation_error(
                        "EVIDENCE_SUBCHECK_IDS_MISSING",
                        prefix + ".subcheck_ids",
                        "subcheck_ids",
                        subcheck_ids,
                        "non-empty array",
                        "evidence must name the subchecks it supports",
                    )
                )
            elif any(value not in allowed_ids for value in subcheck_ids):
                errors.append(
                    self._validation_error(
                        "EVIDENCE_SUBCHECK_UNREQUESTED",
                        prefix + ".subcheck_ids",
                        "subcheck_ids",
                        subcheck_ids,
                        allowed_ids,
                        "evidence subcheck_ids must be a subset of the allowed mapping",
                    )
                )
            document_id = item.get("document_id")
            block_id = item.get("block_id")
            quote = item.get("quote")
            document = docs.get(document_id) if isinstance(document_id, str) else None
            if document is None:
                errors.append(
                    self._validation_error(
                        "EVIDENCE_DOCUMENT_NOT_FOUND",
                        prefix + ".document_id",
                        "document_id",
                        document_id,
                        sorted(docs),
                        "evidence references an unknown document_id",
                    )
                )
                continue
            block = next(
                (
                    candidate
                    for candidate in document.get("blocks", [])
                    if isinstance(candidate, dict) and candidate.get("block_id") == block_id
                ),
                None,
            )
            if block is None:
                errors.append(
                    self._validation_error(
                        "EVIDENCE_BLOCK_NOT_FOUND",
                        prefix + ".block_id",
                        "block_id",
                        block_id,
                        "an existing block_id in the document",
                        "evidence references an unknown block_id",
                    )
                )
                continue
            if not isinstance(quote, str) or not _normalize_evidence_text(quote):
                errors.append(
                    self._validation_error(
                        "EVIDENCE_QUOTE_MISSING",
                        prefix + ".quote",
                        "quote",
                        quote,
                        "verbatim substring of the block",
                        "evidence quote must be a non-empty string",
                    )
                )
            elif _normalize_evidence_text(quote) not in _normalize_evidence_text(block.get("markdown", "")):
                errors.append(
                    self._validation_error(
                        "EVIDENCE_QUOTE_MISMATCH",
                        prefix + ".quote",
                        "quote",
                        str(quote)[:200],
                        str(block.get("markdown", ""))[:200],
                        "evidence quote is not a verbatim substring of the referenced block",
                    )
                )
        self._raise_validation_errors(errors)
        return result

    def submit(
        self,
        job_id: str,
        task_id: str,
        result: dict[str, Any],
        *,
        identity: Identity,
    ) -> dict[str, Any]:
        job = self._require_job(job_id, identity)
        if not isinstance(result, dict):
            raise ServiceError(42006, "result must be an object")
        task = self.store.get_task(job_id, task_id)
        if task is None:
            raise ServiceError(42007, "task not found")
        if task["status"] == "DONE":
            normalized = result
        else:
            if task["status"] != "IN_FLIGHT":
                raise ServiceError(42006, "task must be claimed before submit")
            normalized = (
                self._validate_metadata_result(task, result)
                if task["type"] == "manifest"
                else self._validate_extraction_result(task, result, job["state"])
            )
        try:
            stored = self.store.submit_task(job_id, task_id, normalized)
        except KeyError as exc:
            raise ServiceError(42007, "task not found") from exc
        except TaskConflictError as exc:
            raise ServiceError(42007, str(exc)) from exc
        return {
            "ok": True,
            "job_id": job_id,
            "task_id": task_id,
            "accepted": True,
            "idempotent": bool(stored.get("idempotent")),
        }

    def finalize(
        self,
        job_id: str,
        *,
        identity: Identity,
        wait_seconds: float = 0,
    ) -> dict[str, Any]:
        job = self._require_job(job_id, identity)
        if job["status"] == "DONE":
            return self._summary_from_job(job)
        if not self.async_finalize:
            return self._finalize_sync(job_id, identity=identity)

        with self._background_lock:
            active = job_id in self._finalizing
            can_finalize = (
                job["status"] in {"RUNNING", "FINALIZING"}
                and self.store.all_tasks_done(job_id)
                and job["state"].get("extraction_planned")
            )
            if not can_finalize:
                return self._finalize_sync(job_id, identity=identity)
            if not active:
                self.store.update_job(job_id, status="FINALIZING", stage="FINALIZE")
                self._finalizing.add(job_id)

                def run() -> None:
                    try:
                        self._finalize_sync(job_id, identity=identity)
                    except Exception:
                        pass
                    finally:
                        with self._background_lock:
                            self._finalizing.discard(job_id)

                threading.Thread(target=run, daemon=True).start()

        deadline = time.time() + max(0.0, float(wait_seconds or 0))
        while True:
            current = self._require_job(job_id, identity)
            if current["status"] == "DONE":
                return self._summary_from_job(current)
            if current["status"] == "FAILED":
                error = current.get("error") or {}
                raise ServiceError(
                    int(error.get("code") or 50000),
                    str(error.get("message") or "job failed"),
                )
            if time.time() >= deadline:
                return {
                    "ok": True,
                    "job_id": job_id,
                    "status": current["status"],
                    "stage": current["stage"],
                    "message": "Finalization in progress; poll review_result.",
                }
            time.sleep(0.2)

    def _finalize_sync(self, job_id: str, *, identity: Identity) -> dict[str, Any]:
        job = self._require_job(job_id, identity)
        if job["status"] == "DONE":
            return self._summary_from_job(job)
        if job["status"] not in {"RUNNING", "FINALIZING"}:
            raise ServiceError(42006, "job is not ready to finalize")
        if not self.store.all_tasks_done(job_id):
            raise ServiceError(42006, "there are still unsubmitted tasks")
        if not job["state"].get("extraction_planned"):
            raise ServiceError(42006, "extraction tasks are not planned yet; call review_next_task")

        self.store.update_job(job_id, status="FINALIZING", stage="FINALIZE")
        try:
            state = job["state"]
            tasks = self.store.list_tasks(job_id, task_type="extraction")
            outputs = [
                task["result"] for task in tasks if isinstance(task.get("result"), dict)
            ]
            if len(outputs) != len(tasks):
                raise ServiceError(42006, "some extraction results are missing")
            args: dict[str, Any] = {
                "fact_plan_path": state["fact_plan_path"],
                "extraction_outputs": outputs,
                "allow_partial": False,
            }
            if state.get("external_facts"):
                args["external_facts"] = state["external_facts"]
            facts = self.facts.assemble_facts(args)
            state["review_facts_path"] = facts["review_facts_path"]
            scored = self.scoring.score(
                {
                    "review_facts_path": facts["review_facts_path"],
                    "spec_name": job["spec_name"],
                }
            )
            result_path = Path(scored["result_path"])
            raw_result = _read_json(result_path)
            try:
                scan = self.sensitive.scan({"context_path": state["context_path"]})
                sensitive = {
                    "status": scan.get("status"),
                    "hit_count": (scan.get("summary") or {}).get("hit_count"),
                    "result_path": scan.get("result_path"),
                }
            except Exception as exc:
                sensitive = {"status": "ERROR", "error": str(exc)[:300]}

            raw_summary = (
                raw_result.get("summary")
                if isinstance(raw_result.get("summary"), dict)
                else {}
            )
            veto_count = int(raw_summary.get("veto_count") or 0)
            uncertain_count = int(raw_summary.get("uncertain_count") or 0)
            fact_gap_count = int(raw_summary.get("fact_gap_count") or 0)
            score_is_final = bool(raw_result.get("score_is_final", False))
            reasons: list[str] = []
            if veto_count:
                reasons.append("VETO_PRESENT")
            if not score_is_final:
                reasons.append("SCORE_NOT_FINAL")
            if uncertain_count:
                reasons.append("UNCERTAIN_SUBCHECKS")
            if fact_gap_count:
                reasons.append("FACT_GAPS")
            if sensitive.get("status") not in {"SUCCESS", "PARTIAL"}:
                reasons.append("SENSITIVE_WORD_SCAN_INCOMPLETE")
            if sensitive.get("hit_count"):
                reasons.append("SENSITIVE_WORD_HITS")
            if veto_count:
                decision = "rejected_by_rules"
            elif reasons:
                decision = "needs_review"
            else:
                decision = "rule_check_cleared"
            labels = {
                "rejected_by_rules": "规则命中否决项，不建议签署",
                "needs_review": "待补审/人工复核，不出通过结论",
                "rule_check_cleared": "规则层面未发现阻断项，仍需法务终审",
            }
            upstream_report = self.report.render(
                {"result_path": str(result_path), "format": "markdown"}
            )
            raw_report_path = Path(upstream_report["report_path"])
            job_dir = self.workspace / "jobs" / job_id
            markdown_path = job_dir / "合同审查报告.md"
            html_path = job_dir / "合同审查报告.html"
            docx_path = job_dir / "合同审查报告.docx"
            pdf_path = job_dir / "合同审查报告.pdf"
            report_markdown = compose_markdown_report(
                raw_report_path.read_text(encoding="utf-8"),
                contract_id=job["contract_id"],
                spec_name=job["spec_name"],
                decision_label=labels[decision],
                score=float(raw_result.get("score", 0)),
                max_score=float(raw_result.get("max_score", 0)),
                score_is_final=score_is_final,
                veto_count=veto_count,
                uncertain_count=uncertain_count,
                fact_gap_count=fact_gap_count,
                reasons=reasons,
            )
            markdown_path.write_text(report_markdown, encoding="utf-8")
            write_docx_report(report_markdown, docx_path)
            write_pdf_report(report_markdown, pdf_path)
            html_path.write_text(
                render_html_report(
                    raw_result,
                    job_id=job_id,
                    contract_id=job["contract_id"],
                    spec_name=job["spec_name"],
                    decision=decision,
                    decision_label=labels[decision],
                    reasons=reasons,
                    score=float(raw_result.get("score", 0)),
                    max_score=float(raw_result.get("max_score", 0)),
                    score_is_final=score_is_final,
                    veto_count=veto_count,
                    uncertain_count=uncertain_count,
                    fact_gap_count=fact_gap_count,
                    sensitive_word_scan=sensitive,
                ),
                encoding="utf-8",
            )
            gate = {
                "decision": decision,
                "decision_label": labels[decision],
                "reasons": reasons,
                "score": float(raw_result.get("score", 0)),
                "max_score": float(raw_result.get("max_score", 0)),
                "score_is_final": score_is_final,
                "risk_level": raw_result.get("risk_level"),
                "status": raw_result.get("status"),
                "veto_count": veto_count,
                "uncertain_count": uncertain_count,
                "fact_gap_count": fact_gap_count,
            }
            state.update(
                {
                    "result_path": str(result_path),
                    "raw_report_path": str(raw_report_path),
                    "report_path": str(markdown_path),
                    "html_report_path": str(html_path),
                    "docx_report_path": str(docx_path),
                    "pdf_report_path": str(pdf_path),
                    "sensitive_word_scan": sensitive,
                    "gate": gate,
                    "finished_at": datetime.now(timezone.utc).isoformat(),
                }
            )
            self.store.update_job(job_id, status="DONE", stage="DONE", state=state)
        except Exception as exc:
            self.store.update_job(
                job_id,
                status="FAILED",
                stage="FAILED",
                error={
                    "code": exc.code if isinstance(exc, ServiceError) else 50000,
                    "message": exc.message if isinstance(exc, ServiceError) else str(exc),
                },
            )
            raise
        return self._summary_from_job(self._require_job(job_id, identity))

    def _summary_from_job(self, job: dict[str, Any]) -> dict[str, Any]:
        state = job["state"]
        gate = state.get("gate") or {}
        pending = max(
            0,
            self.store.count_tasks(job["job_id"])
            - self.store.count_tasks(job["job_id"], status="DONE"),
        )
        if state.get("result_path") and gate:
            raw_result = _read_json(Path(state["result_path"]))
            summary = self._enriched_summary(
                raw_result, build_derived_fields(raw_result), gate, job, state
            )
            summary.update(
                {"ok": True, "stage": job["stage"], "pending_tasks": pending}
            )
            return summary
        return {
            "ok": True,
            "job_id": job["job_id"],
            "status": job["status"],
            "job_status": job["status"],
            "stage": job["stage"],
            "contract_id": job.get("contract_id"),
            "spec_name": job["spec_name"],
            **gate,
            "report_path": state.get("report_path"),
            "html_report_path": state.get("html_report_path"),
            "docx_report_path": state.get("docx_report_path"),
            "pdf_report_path": state.get("pdf_report_path"),
            "sensitive_word_scan": state.get("sensitive_word_scan"),
            "pending_tasks": pending,
        }

    def _load_contract_metadata(self, state: dict[str, Any]) -> dict[str, Any] | None:
        path_value = state.get("manifest_path")
        if not path_value:
            return None
        try:
            return build_contract_metadata(_read_json(Path(path_value)))
        except Exception:
            return None

    def _load_sensitive_hit(self, state: dict[str, Any]) -> dict[str, Any]:
        scan = state.get("sensitive_word_scan") or {}
        path_value = scan.get("result_path") if isinstance(scan, dict) else None
        if path_value:
            try:
                return _read_json(Path(path_value))
            except Exception:
                pass
        return scan if isinstance(scan, dict) else {}

    @staticmethod
    def _warning_details(raw_result: dict[str, Any]) -> list[dict[str, Any]]:
        warnings = raw_result.get("warnings")
        if not isinstance(warnings, list):
            return []
        out: list[dict[str, Any]] = []
        for item in warnings:
            if isinstance(item, dict):
                out.append(item)
            else:
                out.append({"level": "warn", "message": str(item)})
        return out

    def _enriched_summary(
        self,
        raw_result: dict[str, Any],
        derived: dict[str, Any],
        gate: dict[str, Any],
        job: dict[str, Any],
        state: dict[str, Any],
    ) -> dict[str, Any]:
        summary = dict(raw_result.get("summary") or {})
        summary.update(
            {
                "job_id": job["job_id"],
                "job_status": job["status"],
                "contract_id": job.get("contract_id"),
                "spec_name": job["spec_name"],
                "decision": gate["decision"],
                "decision_label": gate["decision_label"],
                "reasons": gate["reasons"],
                "score": gate["score"],
                "max_score": gate["max_score"],
                "score_is_final": gate["score_is_final"],
                "risk_level": gate["risk_level"],
                "status": gate.get("status"),
                "risk_finding_summary": derived["risk_finding_summary"],
                "score_voided_by_veto": bool(
                    gate.get("veto_count") and float(raw_result.get("score") or 0) == 0
                ),
                "external_facts_injected": bool(state.get("external_facts")),
                "degraded": bool(state.get("degraded_documents")),
                "degraded_documents": state.get("degraded_documents", []),
                "missing_data_note": (
                    "存在未判定或事实缺口；该结果不是最终结论。"
                    if gate.get("fact_gap_count") or gate.get("uncertain_count")
                    else None
                ),
                "warning_details": self._warning_details(raw_result),
                "contract_metadata": self._load_contract_metadata(state),
                "report_path": state.get("report_path"),
                "html_report_path": state.get("html_report_path"),
                "docx_report_path": state.get("docx_report_path"),
                "pdf_report_path": state.get("pdf_report_path"),
                "sensitive_word_scan": state.get("sensitive_word_scan"),
                "cleanup_hint": {
                    "job_dir": str(self.workspace / "jobs" / job["job_id"]),
                    "ttl_expires_at": job.get("expires_at"),
                },
            }
        )
        return summary

    def result(
        self,
        job_id: str,
        *,
        identity: Identity,
        detail: str = "summary",
        section: str | None = None,
        offset: int = 0,
        limit: int = 50,
    ) -> dict[str, Any]:
        job = self._require_job(job_id, identity)
        if job["status"] == "FAILED":
            error = job.get("error") or {}
            return {
                "ok": False,
                "job_id": job_id,
                "status": "FAILED",
                "stage": job["stage"],
                "code": error.get("code", 50000),
                "message": error.get("message", "job failed"),
                "ready": False,
            }
        if job["status"] != "DONE":
            return {
                "ok": True,
                "job_id": job_id,
                "status": job["status"],
                "stage": job["stage"],
                "ready": False,
            }
        state = job["state"]
        raw_result = _read_json(Path(state["result_path"]))
        gate = state["gate"]
        derived = build_derived_fields(raw_result)
        enriched = with_item_level_fields(raw_result)
        sensitive_hit = self._load_sensitive_hit(state)
        if detail == "summary":
            summary = self._enriched_summary(raw_result, derived, gate, job, state)
            return {"ok": True, "detail": "summary", "job_id": job_id, "summary": summary}
        if detail == "full":
            full = enriched
            full.update(
                {
                    "job_id": job_id,
                    "contract_id": job.get("contract_id"),
                    "spec_name": job["spec_name"],
                    "decision": gate["decision"],
                    "decision_label": gate["decision_label"],
                    "reasons": gate["reasons"],
                    "report_path": state.get("report_path"),
                    "html_report_path": state.get("html_report_path"),
                    "docx_report_path": state.get("docx_report_path"),
                    "pdf_report_path": state.get("pdf_report_path"),
                    "sensitive_word_scan": state.get("sensitive_word_scan"),
                    "sensitive_hit": sensitive_hit,
                    "contract_metadata": self._load_contract_metadata(state),
                    "external_facts_injected": bool(state.get("external_facts")),
                    "degraded": bool(state.get("degraded_documents")),
                    "degraded_documents": state.get("degraded_documents", []),
                    "cleanup_hint": {
                        "job_dir": str(self.workspace / "jobs" / job_id),
                        "ttl_expires_at": job.get("expires_at"),
                    },
                    **derived,
                }
            )
            full["summary"] = self._enriched_summary(raw_result, derived, gate, job, state)
            return {"ok": True, "detail": "full", "job_id": job_id, "result": full}
        if detail != "section":
            raise ServiceError(40000, "detail must be summary, full, or section")
        if not section:
            raise ServiceError(40000, "section is required when detail=section")
        if section == "report":
            items: Any = [
                {
                    "markdown_path": state.get("report_path"),
                    "html_path": state.get("html_report_path"),
                    "docx_path": state.get("docx_report_path"),
                    "pdf_path": state.get("pdf_report_path"),
                }
            ]
        elif section == "risk_findings":
            items = derived["risk_findings"]
        elif section == "subcheck_appendix":
            items = derived["subcheck_appendix"]
        elif section == "risk_finding_summary":
            items = derived["risk_finding_summary"]
        elif section == "sensitive_hit":
            items = sensitive_hit
        elif section == "contract_metadata":
            items = self._load_contract_metadata(state)
        elif section == "cleanup_hint":
            items = {
                "job_dir": str(self.workspace / "jobs" / job_id),
                "ttl_expires_at": job.get("expires_at"),
            }
        elif section == "modules":
            items = enriched.get("modules", [])
        elif section in {
            "vetoes",
            "uncertain_subchecks",
            "fact_gaps",
            "diagnostics",
            "degraded_documents",
        }:
            if section == "degraded_documents":
                items = state.get("degraded_documents", [])
            elif section == "diagnostics":
                items = raw_result.get("diagnostics")
            else:
                items = enriched.get(section)
        else:
            raise ServiceError(40000, f"unsupported section: {section}")
        if isinstance(items, list):
            start = max(0, int(offset))
            count = len(items) - start
            if limit and limit > 0:
                count = min(count, int(limit))
            sliced = items[start : start + max(0, count)]
            return {
                "ok": True,
                "job_id": job_id,
                "detail": "section",
                "section": section,
                "items": sliced,
                "total": len(items),
                "offset": start,
                "has_more": start + len(sliced) < len(items),
            }
        return {"ok": True, "job_id": job_id, "detail": "section", "section": section, "value": items}

    def _safe_remove_path(self, value: Any) -> bool:
        if not isinstance(value, (str, Path)) or not str(value).strip():
            return False
        target = Path(value).expanduser().resolve()
        if target == self.workspace or not target.is_relative_to(self.workspace):
            return False
        protected = {
            self.workspace,
            self.workspace / "jobs",
            self.workspace / "contract-review-mcp",
            self.workspace / "contract-general-mcp",
            self.workspace / "uploads",
        }
        if target in protected:
            return False
        try:
            if target.is_dir():
                shutil.rmtree(target)
            elif target.exists():
                target.unlink()
            return True
        except OSError:
            return False

    def _delete_job_artifacts(self, job: dict[str, Any]) -> None:
        job_id = job["job_id"]
        state = job.get("state") or {}
        self._safe_remove_path(self.workspace / "jobs" / job_id)
        for key in (
            "context_path",
            "manifest_path",
            "fact_plan_path",
            "review_facts_path",
            "result_path",
            "raw_report_path",
        ):
            value = state.get(key)
            if value:
                self._safe_remove_path(Path(value).parent)
        sensitive = state.get("sensitive_word_scan")
        if isinstance(sensitive, dict) and sensitive.get("result_path"):
            self._safe_remove_path(Path(sensitive["result_path"]).parent)
        downloaded = state.get("downloaded_workspace_path")
        if downloaded:
            self._safe_remove_path(downloaded)

    def cleanup_expired(self, *, now: float | None = None) -> dict[str, Any]:
        """Delete expired jobs, their DB rows and job-scoped workspace artifacts."""
        expired = self.store.list_expired_jobs(now)
        removed: list[str] = []
        for job in expired:
            self._delete_job_artifacts(job)
            self.store.delete_job(job["job_id"])
            removed.append(job["job_id"])
        return {"ok": True, "removed_count": len(removed), "removed_job_ids": removed}

    def retry_tasks(
        self, job_id: str, task_ids: list[str], *, identity: Identity
    ) -> dict[str, Any]:
        job = self._require_job(job_id, identity)
        if job["status"] != "RUNNING":
            raise ServiceError(42006, "retry is only allowed while the job is RUNNING")
        if not job["state"].get("extraction_planned"):
            raise ServiceError(42006, "extraction tasks are not planned yet")
        if not isinstance(task_ids, list) or not task_ids or any(
            not isinstance(value, str) or not value for value in task_ids
        ):
            raise ServiceError(40000, "task_ids must be a non-empty string array")
        tasks = {task["task_id"]: task for task in self.store.list_tasks(job_id)}
        invalid = [
            task_id
            for task_id in task_ids
            if task_id not in tasks or tasks[task_id]["type"] != "extraction"
        ]
        if invalid:
            raise ServiceError(42007, f"unknown extraction task_id(s): {invalid}")
        unique = list(dict.fromkeys(task_ids))
        count = self.store.reset_tasks(job_id, unique)
        return {
            "ok": True,
            "job_id": job_id,
            "reset_task_ids": unique,
            "reset_count": count,
            "next": "call review_next_task to claim the reset tasks",
        }

    def list_jobs(self, *, identity: Identity, limit: int = 100) -> dict[str, Any]:
        jobs = self.store.list_jobs(identity.tenant_id, identity.user_id, limit=limit)
        items = []
        for job in jobs:
            gate = (job.get("state") or {}).get("gate") or {}
            items.append(
                {
                    "job_id": job["job_id"],
                    "status": job["status"],
                    "stage": job["stage"],
                    "spec_name": job["spec_name"],
                    "contract_id": job["contract_id"],
                    "created_at": job["created_at"],
                    "updated_at": job["updated_at"],
                    "decision": gate.get("decision"),
                    "decision_label": gate.get("decision_label"),
                    "score": gate.get("score"),
                    "score_is_final": gate.get("score_is_final"),
                }
            )
        return {"ok": True, "jobs": items, "count": len(items)}

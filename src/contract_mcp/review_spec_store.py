import json
import os
from pathlib import Path
from typing import Any

from contract_mcp.errors import ValidationError
from contract_mcp.atomic_io import atomic_write_json
from contract_mcp.project_paths import workspace_root
from contract_mcp.review_spec import (
    spec_from_arguments,
    summarize_review_spec,
    validate_review_spec,
)


REVIEW_SPEC_STORE_DIR = "review-specs"


class ReviewSpecStore:
    def __init__(self, workspace: Path | None = None) -> None:
        self._workspace = (workspace or workspace_root()).resolve()

    def validate_spec(self, arguments: dict[str, Any]) -> dict[str, Any]:
        spec = spec_from_arguments(arguments)
        return {
            "valid": True,
            "spec_name": spec["spec_name"],
            "summary": summarize_review_spec(spec),
        }

    def import_spec(self, arguments: dict[str, Any]) -> dict[str, Any]:
        spec = spec_from_arguments(arguments)
        overwrite = arguments.get("overwrite", False)
        if not isinstance(overwrite, bool):
            raise ValidationError("overwrite must be a boolean.")
        output_path = self.spec_path(spec["spec_name"])
        output_path.parent.mkdir(parents=True, exist_ok=True)
        lock_path = output_path.with_suffix(f"{output_path.suffix}.lock")
        try:
            descriptor = os.open(lock_path, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
        except FileExistsError as exc:
            raise ValidationError(f"review spec import is already in progress: {spec['spec_name']}") from exc
        os.close(descriptor)
        try:
            if output_path.exists() and not overwrite:
                raise ValidationError(f"review spec already exists: {spec['spec_name']}")
            atomic_write_json(output_path, spec)
        finally:
            lock_path.unlink(missing_ok=True)
        return {
            "spec_name": spec["spec_name"],
            "spec_path": str(output_path),
            "summary": summarize_review_spec(spec),
        }

    def list_specs(self, arguments: dict[str, Any] | None = None) -> dict[str, Any]:
        specs = []
        directory = self.store_dir()
        if directory.exists():
            for path in sorted(directory.glob("*.json")):
                try:
                    payload = json.loads(path.read_text(encoding="utf-8"))
                    if not isinstance(payload, dict):
                        continue
                    validate_review_spec(payload)
                except Exception:
                    continue
                stats = path.stat()
                specs.append(
                    {
                        "spec_name": payload["spec_name"],
                        "spec_display_name": payload["spec_display_name"],
                        "schema_version": payload["schema_version"],
                        "status": payload["status"],
                        "updated_at": stats.st_mtime,
                        "path": str(path),
                        "summary": summarize_review_spec(payload),
                    }
                )
        return {"specs": specs, "count": len(specs)}

    def load(self, spec_name: Any) -> dict[str, Any]:
        if not isinstance(spec_name, str) or not spec_name.strip():
            raise ValidationError("spec_name must be provided.")
        path = self.spec_path(spec_name.strip())
        if not path.exists() or not path.is_file():
            raise ValidationError(f"unsupported spec_name: {spec_name}")
        try:
            spec = json.loads(path.read_text(encoding="utf-8"))
        except json.JSONDecodeError as exc:
            raise ValidationError(f"review spec contains invalid JSON: {spec_name}") from exc
        if not isinstance(spec, dict):
            raise ValidationError("review spec must contain a JSON object.")
        validate_review_spec(spec)
        if spec["spec_name"] != spec_name.strip():
            raise ValidationError(
                f"review spec name mismatch: expected {spec_name}, actual {spec['spec_name']}"
            )
        return spec

    def spec_path(self, spec_name: str) -> Path:
        safe = spec_name.strip()
        if "/" in safe or "\\" in safe or safe in {"", ".", ".."}:
            raise ValidationError("spec_name contains an invalid path segment.")
        return self.store_dir() / f"{safe}.json"

    def store_dir(self) -> Path:
        return self._workspace / "contract-review-mcp" / REVIEW_SPEC_STORE_DIR

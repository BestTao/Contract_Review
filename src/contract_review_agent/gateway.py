from __future__ import annotations

import time
from pathlib import Path
from typing import Any, Protocol

from contract_review_app.auth import Identity
from contract_review_app.llm import LLMClient
from contract_review_app.review_service import ReviewJobService
from contract_review_app.worker import LocalWorker


class ReviewGateway(Protocol):
    """Narrow port an agent framework needs from the review core."""

    def capabilities(self) -> dict[str, Any]:
        ...

    def review(
        self,
        *,
        files: list[str],
        spec_name: str,
        external_facts: dict[str, Any] | None = None,
        contract_id: str | None = None,
        question: str | None = None,
    ) -> dict[str, Any]:
        ...


class LocalReviewGateway:
    """In-process adapter for the existing SQLite-backed 7-tool service.

    A different agent framework can instead talk to the HTTP MCP endpoint
    directly; this port is deliberately small and has no LangGraph dependency.
    """

    def __init__(
        self,
        service: ReviewJobService,
        llm: LLMClient,
        *,
        identity: Identity | None = None,
        poll_seconds: float = 0.2,
    ) -> None:
        self.service = service
        self.llm = llm
        self.identity = identity or Identity("local", "agent")
        self.poll_seconds = poll_seconds

    def capabilities(self) -> dict[str, Any]:
        return self.service.capabilities()

    def review(
        self,
        *,
        files: list[str],
        spec_name: str,
        external_facts: dict[str, Any] | None = None,
        contract_id: str | None = None,
        question: str | None = None,
    ) -> dict[str, Any]:
        started = self.service.start(
            spec_name,
            identity=self.identity,
            file_paths=files,
            external_facts=external_facts,
            contract_id=contract_id,
        )
        job_id = started["job_id"]
        LocalWorker(self.service, self.llm).run_job(job_id, identity=self.identity)
        deadline = time.time() + 600
        while True:
            result = self.service.result(
                job_id, identity=self.identity, detail="summary"
            )
            if result.get("ok") is False:
                return result
            if result.get("ready", True) is not False:
                break
            if time.time() >= deadline:
                return {
                    "ok": False,
                    "job_id": job_id,
                    "message": "review still running or finalizing after timeout",
                }
            time.sleep(self.poll_seconds)
        summary = result.get("summary", {})
        try:
            findings = self.service.result(
                job_id,
                identity=self.identity,
                detail="section",
                section="risk_findings",
                limit=20,
            ).get("items", [])
        except Exception:
            findings = []
        return {
            "ok": True,
            "job_id": job_id,
            "summary": summary,
            "risk_findings": findings,
        }

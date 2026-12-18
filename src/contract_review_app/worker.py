from __future__ import annotations

import json
import time
from typing import Any, Callable

from .auth import Identity
from .llm import LLMClient
from .review_service import ReviewJobService


class LocalWorker:
    """Deterministic loop that answers review tasks with an external LLM.

    It is intentionally not an autonomous agent: the service generates every
    task, this class only forwards it, wraps manifest results, and submits.
    """

    def __init__(self, service: ReviewJobService, llm: LLMClient) -> None:
        self.service = service
        self.llm = llm

    def run_job(
        self,
        job_id: str,
        *,
        identity: Identity,
        progress: Callable[[str], None] | None = None,
        poll_seconds: float = 0.2,
    ) -> dict[str, Any]:
        while True:
            next_task = self.service.next_task(job_id, identity=identity)
            task_type = next_task.get("type")
            if task_type == "done":
                break
            if task_type == "waiting":
                if progress:
                    progress(f"waiting: {next_task.get('message', next_task.get('stage'))}")
                time.sleep(poll_seconds)
                continue
            if task_type not in {"manifest", "extraction"}:
                raise RuntimeError(f"unknown task type: {task_type!r}")
            payload = next_task["payload"]
            task = payload["task"]
            tier = payload.get("model_tier") or "default"
            if progress:
                progress(f"{task_type} {next_task['task_id']}")
            answer = self.llm.complete_json(
                json.dumps(task, ensure_ascii=False, separators=(",", ":")),
                tier=tier,
            )
            if task_type == "manifest":
                answer = {"metadata_results": [answer]}
            self.service.submit(
                job_id, next_task["task_id"], answer, identity=identity
            )
        return self.service.finalize(job_id, identity=identity)

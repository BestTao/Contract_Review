from __future__ import annotations

import shutil
import threading
import uuid
from pathlib import Path
from typing import Any, Callable

from contract_review_app.auth import Identity
from contract_review_app.config import DEFAULT_SPEC_NAME, LLMSettings
from contract_review_app.llm import LLMClient, OpenAICompatibleLLM
from contract_review_app.review_service import ReviewJobService

from .graph import ContractReviewAgent
from .model import OpenAIAgentModel


class AgentChatService:
    """Shared LangGraph runtime for the web chat endpoint.

    One compiled agent (and its in-process checkpointer) is kept per identity,
    so different tenants/users never share conversation state. The LLM is
    constructed lazily so the core UI can start without an agent dependency or
    model configuration until the first chat request.
    """

    def __init__(
        self,
        service: ReviewJobService,
        *,
        llm_factory: Callable[[], LLMClient] | None = None,
    ) -> None:
        self.service = service
        self.llm_factory = llm_factory
        self._agents: dict[str, ContractReviewAgent] = {}
        self._lock = threading.RLock()

    def _agent_for(self, identity: Identity) -> ContractReviewAgent:
        key = identity.owner_key
        with self._lock:
            agent = self._agents.get(key)
            if agent is not None:
                return agent
            llm = (
                self.llm_factory()
                if self.llm_factory is not None
                else OpenAICompatibleLLM(LLMSettings.from_env())
            )
            agent = ContractReviewAgent(
                self.service,
                OpenAIAgentModel(llm),
                identity=identity,
            )
            self._agents[key] = agent
            return agent

    def chat(
        self,
        identity: Identity,
        message: str,
        *,
        file_paths: list[str] | None = None,
        spec_name: str | None = None,
        external_facts: dict[str, Any] | None = None,
        contract_id: str | None = None,
        thread_id: str = "default",
    ) -> dict[str, Any]:
        agent = self._agent_for(identity)
        namespaced_thread = f"{identity.owner_key}:{thread_id}"
        # Uploaded files are copied into a per-thread session directory so the
        # model can reference them by file_id in later turns. Raw host paths
        # never enter the model context.
        stored_paths: list[str] = []
        stored_names: list[str] = []
        if file_paths:
            session_dir = (
                self.service.workspace / "agent_sessions" / uuid.uuid5(
                    uuid.NAMESPACE_URL, namespaced_thread
                ).hex
            )
            session_dir.mkdir(parents=True, exist_ok=True)
            for index, raw in enumerate(file_paths):
                source = Path(raw)
                original = source.name
                parts = original.split("_", 1)
                display_name = (
                    parts[1]
                    if len(parts) == 2 and len(parts[0]) == 32
                    else original
                )
                target = session_dir / f"{uuid.uuid4().hex}_{display_name}"
                shutil.copy2(source, target)
                stored_paths.append(str(target))
                stored_names.append(display_name)
        state = agent.chat(
            message or "",
            file_paths=stored_paths or None,
            file_names=stored_names or None,
            spec_name=spec_name or DEFAULT_SPEC_NAME,
            external_facts=external_facts,
            contract_id=contract_id,
            thread_id=namespaced_thread,
        )
        state["ok"] = not state.get("error")
        return state

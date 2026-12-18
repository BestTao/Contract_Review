from __future__ import annotations

import threading
from typing import Any, Callable

from contract_review_app.auth import Identity
from contract_review_app.config import DEFAULT_SPEC_NAME, LLMSettings
from contract_review_app.llm import LLMClient, OpenAICompatibleLLM
from contract_review_app.review_service import ReviewJobService

from .gateway import LocalReviewGateway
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
            gateway = LocalReviewGateway(self.service, llm, identity=identity)
            agent = ContractReviewAgent(gateway, OpenAIAgentModel(llm))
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
        if file_paths:
            return agent.review(
                list(file_paths),
                spec_name or DEFAULT_SPEC_NAME,
                question=message or "请解释审查结论、主要风险和下一步建议。",
                external_facts=external_facts,
                contract_id=contract_id,
                thread_id=namespaced_thread,
            )
        return agent.ask(
            message or "请解释审查结果、未判定事项和下一步建议。",
            thread_id=namespaced_thread,
        )

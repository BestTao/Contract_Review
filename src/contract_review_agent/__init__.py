"""Optional framework-neutral contract-review agent adapters."""

from .gateway import LocalReviewGateway, ReviewGateway
from .model import AgentModel, ChatModel, MockAgentModel, OpenAIAgentModel

__all__ = [
    "AgentModel",
    "ChatModel",
    "LocalReviewGateway",
    "MockAgentModel",
    "OpenAIAgentModel",
    "ReviewGateway",
]

"""Optional framework-neutral contract-review agent adapters."""

from .gateway import LocalReviewGateway, ReviewGateway
from .model import AgentModel, MockAgentModel, OpenAIAgentModel

__all__ = [
    "AgentModel",
    "LocalReviewGateway",
    "MockAgentModel",
    "OpenAIAgentModel",
    "ReviewGateway",
]

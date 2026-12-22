"""Agent chat: the owner asks, NEXUS picks the best agent, a model answers (docs/AGENT_CHAT.md).

Chat only reads. It has no code path that starts, approves, pushes, merges or resumes anything:
a request for work becomes a proposal, which the owner starts through the ordinary goal endpoint
where STOP, autonomy and approvals apply unchanged.
"""

from nexus.chat.service import ChatError, ChatService

__all__ = ["ChatError", "ChatService"]

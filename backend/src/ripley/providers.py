"""Contracts for model-provider integrations."""

from typing import Protocol


class ModelProvider(Protocol):
    """Supplies a text reply for one conversation turn."""

    async def reply(self, message: str) -> str:
        """Return the provider's reply to a user message."""

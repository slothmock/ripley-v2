"""Short-lived, in-memory conversational context."""

import asyncio
from collections.abc import Callable
from dataclasses import dataclass
from time import monotonic
from uuid import uuid4

from ripley.providers import ModelProvider


class ConversationNotFoundError(KeyError):
    """Raised when a client refers to no active in-memory conversation."""


class ConversationCapacityError(RuntimeError):
    """Raised when the service cannot retain another active conversation."""


@dataclass(frozen=True)
class ConversationReply:
    """The result of one completed conversation turn."""

    conversation_id: str
    reply: str


class ConversationService:
    """Keep ordered turns for active conversations in this process only."""

    def __init__(
        self,
        *,
        provider: ModelProvider,
        max_history_messages: int = 20,
        max_conversations: int = 100,
        max_idle_seconds: float = 3600,
        clock: Callable[[], float] = monotonic,
    ) -> None:
        if max_history_messages <= 0 or max_conversations <= 0 or max_idle_seconds <= 0:
            raise ValueError("Conversation limits must be positive.")

        self._provider = provider
        self._max_history_messages = max_history_messages
        self._max_conversations = max_conversations
        self._max_idle_seconds = max_idle_seconds
        self._clock = clock
        self._conversations: dict[str, list[tuple[str, str]]] = {}
        self._last_accessed: dict[str, float] = {}
        self._conversation_locks: dict[str, asyncio.Lock] = {}
        self._pending_conversation_ids: set[str] = set()
        self._allocation_lock = asyncio.Lock()

    async def reply(self, *, message: str, conversation_id: str | None = None) -> ConversationReply:
        """Add a user turn, obtain a reply, and retain both in the active conversation."""
        await self._expire_idle_conversations()
        is_new_conversation = conversation_id is None
        if is_new_conversation:
            active_conversation_id, conversation_lock = await self._reserve_conversation()
        else:
            active_conversation_id = conversation_id
            conversation_lock = self._conversation_locks.get(active_conversation_id)
            if conversation_lock is None:
                raise ConversationNotFoundError(active_conversation_id)

        try:
            async with conversation_lock:
                turns = self._conversations.get(active_conversation_id)
                if turns is None and not is_new_conversation:
                    raise ConversationNotFoundError(active_conversation_id)

                proposed_turns = [*(turns or []), ("user", message)]
                reply = await self._provider.reply(list(proposed_turns))
                proposed_turns.append(("assistant", reply))
                self._conversations[active_conversation_id] = proposed_turns[
                    -self._max_history_messages :
                ]
                self._last_accessed[active_conversation_id] = self._clock()
            if is_new_conversation:
                await self._activate_conversation(active_conversation_id)
        except BaseException:
            if is_new_conversation:
                await self._discard_reservation(active_conversation_id)
            raise

        return ConversationReply(conversation_id=active_conversation_id, reply=reply)

    async def _reserve_conversation(self) -> tuple[str, asyncio.Lock]:
        async with self._allocation_lock:
            if (
                len(self._conversations) + len(self._pending_conversation_ids)
                >= self._max_conversations
            ):
                raise ConversationCapacityError("Too many active conversations.")

            conversation_id = str(uuid4())
            conversation_lock = asyncio.Lock()
            self._pending_conversation_ids.add(conversation_id)
            self._conversation_locks[conversation_id] = conversation_lock
            return conversation_id, conversation_lock

    async def _activate_conversation(self, conversation_id: str) -> None:
        async with self._allocation_lock:
            self._pending_conversation_ids.discard(conversation_id)

    async def _discard_reservation(self, conversation_id: str) -> None:
        async with self._allocation_lock:
            self._pending_conversation_ids.discard(conversation_id)
            self._conversations.pop(conversation_id, None)
            self._last_accessed.pop(conversation_id, None)
            self._conversation_locks.pop(conversation_id, None)

    async def _expire_idle_conversations(self) -> None:
        async with self._allocation_lock:
            now = self._clock()
            expired_conversation_ids = [
                conversation_id
                for conversation_id, last_accessed in self._last_accessed.items()
                if now - last_accessed >= self._max_idle_seconds
                and not self._conversation_locks[conversation_id].locked()
            ]
            for conversation_id in expired_conversation_ids:
                self._conversations.pop(conversation_id, None)
                self._last_accessed.pop(conversation_id, None)
                self._conversation_locks.pop(conversation_id, None)

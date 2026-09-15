import asyncio

import pytest

from ripley.conversations import (
    ConversationCapacityError,
    ConversationNotFoundError,
    ConversationService,
)
from ripley.providers import ProviderUnavailableError


class RecordingProvider:
    def __init__(self) -> None:
        self.received_conversations: list[list[tuple[str, str]]] = []

    async def reply(self, messages: list[tuple[str, str]]) -> str:
        self.received_conversations.append(messages)
        return "Understood."


class FlakyProvider:
    def __init__(self) -> None:
        self.received_conversations: list[list[tuple[str, str]]] = []

    async def reply(self, messages: list[tuple[str, str]]) -> str:
        self.received_conversations.append(messages)
        if len(self.received_conversations) == 2:
            raise ProviderUnavailableError("Ollama is unavailable.")
        return "Recovered."


class BlockingProvider:
    def __init__(self) -> None:
        self.received_conversations: list[list[tuple[str, str]]] = []
        self.first_follow_up_started = asyncio.Event()
        self.release_first_follow_up = asyncio.Event()

    async def reply(self, messages: list[tuple[str, str]]) -> str:
        self.received_conversations.append(messages)
        if len(self.received_conversations) == 2:
            self.first_follow_up_started.set()
            await self.release_first_follow_up.wait()
        return f"Reply to {messages[-1][1]}"


class CancellableProvider:
    def __init__(self) -> None:
        self.first_request_started = asyncio.Event()
        self.release_first_request = asyncio.Event()
        self.calls = 0

    async def reply(self, messages: list[tuple[str, str]]) -> str:
        self.calls += 1
        if self.calls == 1:
            self.first_request_started.set()
            await self.release_first_request.wait()
        return "Recovered."


class ManualClock:
    def __init__(self) -> None:
        self.now = 0.0

    def __call__(self) -> float:
        return self.now


@pytest.fixture
def anyio_backend() -> str:
    return "asyncio"


def test_conversation_service_rejects_a_non_positive_history_limit() -> None:
    with pytest.raises(ValueError, match="positive"):
        ConversationService(provider=RecordingProvider(), max_history_messages=0)


@pytest.mark.anyio
async def test_conversation_service_rejects_a_new_conversation_when_at_capacity() -> None:
    service = ConversationService(provider=RecordingProvider(), max_conversations=1)

    await service.reply(message="First conversation.")

    with pytest.raises(ConversationCapacityError):
        await service.reply(message="Second conversation.")


@pytest.mark.anyio
async def test_cancelled_new_conversation_releases_its_capacity_reservation() -> None:
    provider = CancellableProvider()
    service = ConversationService(provider=provider, max_conversations=1)
    pending_reply = asyncio.create_task(service.reply(message="Cancelled conversation."))
    await provider.first_request_started.wait()

    pending_reply.cancel()
    with pytest.raises(asyncio.CancelledError):
        await pending_reply

    recovered_reply = await service.reply(message="Replacement conversation.")

    assert recovered_reply.reply == "Recovered."


@pytest.mark.anyio
async def test_cancelled_activation_releases_its_capacity_reservation() -> None:
    provider = CancellableProvider()
    service = ConversationService(provider=provider, max_conversations=1)
    pending_reply = asyncio.create_task(service.reply(message="Cancelled during activation."))
    await provider.first_request_started.wait()

    async with service._allocation_lock:
        provider.release_first_request.set()
        await asyncio.sleep(0)
        pending_reply.cancel()

    with pytest.raises(asyncio.CancelledError):
        await pending_reply

    recovered_reply = await service.reply(message="Replacement conversation.")

    assert recovered_reply.reply == "Recovered."


@pytest.mark.anyio
async def test_conversation_service_expires_idle_conversations() -> None:
    clock = ManualClock()
    service = ConversationService(provider=RecordingProvider(), clock=clock, max_idle_seconds=60)
    first_reply = await service.reply(message="This will expire.")
    clock.now = 61

    with pytest.raises(ConversationNotFoundError):
        await service.reply(message="Still there?", conversation_id=first_reply.conversation_id)


@pytest.mark.anyio
async def test_conversation_service_includes_prior_turns_in_the_next_provider_request() -> None:
    provider = RecordingProvider()
    service = ConversationService(provider=provider)

    first_reply = await service.reply(message="My name is Jordan.")
    second_reply = await service.reply(
        message="What is my name?", conversation_id=first_reply.conversation_id
    )

    assert first_reply.reply == "Understood."
    assert second_reply.reply == "Understood."
    assert second_reply.conversation_id == first_reply.conversation_id
    assert provider.received_conversations == [
        [("user", "My name is Jordan.")],
        [
            ("user", "My name is Jordan."),
            ("assistant", "Understood."),
            ("user", "What is my name?"),
        ],
    ]


@pytest.mark.anyio
async def test_conversation_service_rejects_an_unknown_conversation_id() -> None:
    service = ConversationService(provider=RecordingProvider())

    with pytest.raises(ConversationNotFoundError):
        await service.reply(message="Hello?", conversation_id="missing-conversation")


@pytest.mark.anyio
async def test_conversation_service_serializes_concurrent_turns_for_one_conversation() -> None:
    provider = BlockingProvider()
    service = ConversationService(provider=provider)
    first_reply = await service.reply(message="Initial.")

    first_follow_up = asyncio.create_task(
        service.reply(message="A.", conversation_id=first_reply.conversation_id)
    )
    await provider.first_follow_up_started.wait()
    second_follow_up = asyncio.create_task(
        service.reply(message="B.", conversation_id=first_reply.conversation_id)
    )
    provider.release_first_follow_up.set()
    await asyncio.gather(first_follow_up, second_follow_up)

    assert provider.received_conversations == [
        [("user", "Initial.")],
        [("user", "Initial."), ("assistant", "Reply to Initial."), ("user", "A.")],
        [
            ("user", "Initial."),
            ("assistant", "Reply to Initial."),
            ("user", "A."),
            ("assistant", "Reply to A."),
            ("user", "B."),
        ],
    ]


@pytest.mark.anyio
async def test_conversation_service_keeps_only_the_most_recent_completed_history() -> None:
    provider = RecordingProvider()
    service = ConversationService(provider=provider, max_history_messages=2)

    first_reply = await service.reply(message="First.")
    await service.reply(message="Second.", conversation_id=first_reply.conversation_id)
    await service.reply(message="Third.", conversation_id=first_reply.conversation_id)

    assert provider.received_conversations == [
        [("user", "First.")],
        [("user", "First."), ("assistant", "Understood."), ("user", "Second.")],
        [("user", "Second."), ("assistant", "Understood."), ("user", "Third.")],
    ]


@pytest.mark.anyio
async def test_conversation_service_does_not_retain_a_turn_when_the_provider_fails() -> None:
    provider = FlakyProvider()
    service = ConversationService(provider=provider)

    first_reply = await service.reply(message="First retained turn.")

    with pytest.raises(ProviderUnavailableError):
        await service.reply(
            message="This should not be remembered.", conversation_id=first_reply.conversation_id
        )

    await service.reply(
        message="This should be the next retained turn.",
        conversation_id=first_reply.conversation_id,
    )

    assert provider.received_conversations == [
        [("user", "First retained turn.")],
        [
            ("user", "First retained turn."),
            ("assistant", "Recovered."),
            ("user", "This should not be remembered."),
        ],
        [
            ("user", "First retained turn."),
            ("assistant", "Recovered."),
            ("user", "This should be the next retained turn."),
        ],
    ]

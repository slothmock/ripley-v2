import pytest
from httpx import ASGITransport, AsyncClient

from ripley.api import app, create_app
from ripley.conversations import ConversationService


class FakeModelProvider:
    def __init__(self) -> None:
        self.received_conversations: list[list[tuple[str, str]]] = []

    async def reply(self, messages: list[tuple[str, str]]) -> str:
        self.received_conversations.append(messages)
        return f"I heard: {messages[-1][1]}"


@pytest.fixture
def anyio_backend() -> str:
    return "asyncio"


@pytest.mark.anyio
async def test_conversation_endpoint_returns_an_id_and_uses_it_for_context() -> None:
    provider = FakeModelProvider()
    test_app = create_app(provider=provider)
    transport = ASGITransport(app=test_app)

    async with AsyncClient(transport=transport, base_url="http://test") as client:
        first_response = await client.post("/conversations", json={"message": "My name is Jordan."})
        conversation_id = first_response.json()["conversation_id"]
        second_response = await client.post(
            "/conversations",
            json={"conversation_id": conversation_id, "message": "What is my name?"},
        )

    assert first_response.status_code == 200
    assert first_response.json() == {
        "conversation_id": conversation_id,
        "reply": "I heard: My name is Jordan.",
    }
    assert second_response.status_code == 200
    assert second_response.json() == {
        "conversation_id": conversation_id,
        "reply": "I heard: What is my name?",
    }
    assert provider.received_conversations == [
        [("user", "My name is Jordan.")],
        [
            ("user", "My name is Jordan."),
            ("assistant", "I heard: My name is Jordan."),
            ("user", "What is my name?"),
        ],
    ]


@pytest.mark.anyio
async def test_conversation_endpoint_rejects_an_oversized_message() -> None:
    test_app = create_app(provider=FakeModelProvider())
    transport = ASGITransport(app=test_app)

    async with AsyncClient(transport=transport, base_url="http://test") as client:
        response = await client.post("/conversations", json={"message": "x" * 4001})

    assert response.status_code == 422


@pytest.mark.anyio
async def test_conversation_endpoint_rejects_an_unknown_conversation_id() -> None:
    test_app = create_app(provider=FakeModelProvider())
    transport = ASGITransport(app=test_app)

    async with AsyncClient(transport=transport, base_url="http://test") as client:
        response = await client.post(
            "/conversations",
            json={"conversation_id": "missing-conversation", "message": "Hello?"},
        )

    assert response.status_code == 404
    assert response.json() == {"detail": "Conversation was not found."}


@pytest.mark.anyio
async def test_conversation_endpoint_rejects_new_conversations_when_at_capacity() -> None:
    provider = FakeModelProvider()
    test_app = create_app(
        conversation_service=ConversationService(provider=provider, max_conversations=1)
    )
    transport = ASGITransport(app=test_app)

    async with AsyncClient(transport=transport, base_url="http://test") as client:
        await client.post("/conversations", json={"message": "First conversation."})
        response = await client.post("/conversations", json={"message": "Second conversation."})

    assert response.status_code == 429
    assert response.json() == {"detail": "Too many active conversations."}


@pytest.mark.anyio
async def test_conversation_endpoint_reports_when_no_provider_is_configured() -> None:
    transport = ASGITransport(app=app)

    async with AsyncClient(transport=transport, base_url="http://test") as client:
        response = await client.post("/conversations", json={"message": "Hello, Ripley."})

    assert response.status_code == 503
    assert response.json() == {"detail": "No model provider is configured."}

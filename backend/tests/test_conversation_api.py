import pytest
from httpx import ASGITransport, AsyncClient

from ripley.api import app, create_app


class FakeModelProvider:
    def __init__(self) -> None:
        self.received_messages: list[str] = []

    async def reply(self, message: str) -> str:
        self.received_messages.append(message)
        return f"I heard: {message}"


@pytest.fixture
def anyio_backend() -> str:
    return "asyncio"


@pytest.mark.anyio
async def test_conversation_endpoint_returns_provider_reply() -> None:
    provider = FakeModelProvider()
    test_app = create_app(provider=provider)
    transport = ASGITransport(app=test_app)

    async with AsyncClient(transport=transport, base_url="http://test") as client:
        response = await client.post("/conversations", json={"message": "Hello, Ripley."})

    assert response.status_code == 200
    assert response.json() == {"reply": "I heard: Hello, Ripley."}
    assert provider.received_messages == ["Hello, Ripley."]


@pytest.mark.anyio
async def test_conversation_endpoint_reports_when_no_provider_is_configured() -> None:
    transport = ASGITransport(app=app)

    async with AsyncClient(transport=transport, base_url="http://test") as client:
        response = await client.post("/conversations", json={"message": "Hello, Ripley."})

    assert response.status_code == 503
    assert response.json() == {"detail": "No model provider is configured."}

import pytest
from httpx import ASGITransport, AsyncClient

from ripley.api import create_app
from ripley.providers import ProviderUnavailableError


class UnavailableProvider:
    async def reply(self, message: str) -> str:
        raise ProviderUnavailableError("The configured model provider is unavailable.")


@pytest.fixture
def anyio_backend() -> str:
    return "asyncio"


@pytest.mark.anyio
async def test_conversation_endpoint_reports_a_provider_outage() -> None:
    test_app = create_app(provider=UnavailableProvider())
    transport = ASGITransport(app=test_app)

    async with AsyncClient(transport=transport, base_url="http://test") as client:
        response = await client.post("/conversations", json={"message": "Hello, Ripley."})

    assert response.status_code == 503
    assert response.json() == {"detail": "The configured model provider is unavailable."}

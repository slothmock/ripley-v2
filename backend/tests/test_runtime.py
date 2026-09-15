import pytest
from httpx import ASGITransport, AsyncClient

from ripley.main import create_configured_app


@pytest.fixture
def anyio_backend() -> str:
    return "asyncio"


@pytest.mark.anyio
async def test_configured_app_uses_environment_provider_selection() -> None:
    configured_app = create_configured_app({})
    transport = ASGITransport(app=configured_app)

    async with AsyncClient(transport=transport, base_url="http://test") as client:
        response = await client.post("/conversations", json={"message": "Hello, Ripley."})

    assert response.status_code == 503
    assert response.json() == {"detail": "No model provider is configured."}

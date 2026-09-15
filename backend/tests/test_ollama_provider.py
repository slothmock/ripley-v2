import json

import httpx
import pytest

from ripley.providers import OllamaProvider, ProviderUnavailableError


@pytest.fixture
def anyio_backend() -> str:
    return "asyncio"


@pytest.mark.anyio
async def test_ollama_provider_sends_non_streamed_chat_request_and_returns_content() -> None:
    requests: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        return httpx.Response(200, json={"message": {"content": "Hello from Ollama."}})

    provider = OllamaProvider(
        model="llama3.2",
        base_url="http://ollama.test",
        transport=httpx.MockTransport(handler),
    )

    reply = await provider.reply([("user", "Hello, Ripley.")])

    assert reply == "Hello from Ollama."
    assert len(requests) == 1
    assert requests[0].method == "POST"
    assert str(requests[0].url) == "http://ollama.test/api/chat"
    assert json.loads(requests[0].content) == {
        "model": "llama3.2",
        "messages": [{"role": "user", "content": "Hello, Ripley."}],
        "stream": False,
    }


@pytest.mark.anyio
async def test_ollama_provider_wraps_an_unsuccessful_response() -> None:
    provider = OllamaProvider(
        model="llama3.2",
        base_url="http://ollama.test",
        transport=httpx.MockTransport(lambda request: httpx.Response(503)),
    )

    with pytest.raises(ProviderUnavailableError, match="Ollama"):
        await provider.reply([("user", "Hello, Ripley.")])

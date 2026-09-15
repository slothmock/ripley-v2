import json

import httpx
import pytest

from ripley.personality import RIPLEY_SYSTEM_PROMPT
from ripley.providers import OllamaProvider


@pytest.fixture
def anyio_backend() -> str:
    return "asyncio"


@pytest.mark.anyio
async def test_ollama_provider_sends_ripley_personality_as_a_system_message() -> None:
    requests: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        return httpx.Response(200, json={"message": {"content": "Understood."}})

    provider = OllamaProvider(
        model="qwen3:4b",
        base_url="http://ollama.test",
        system_prompt=RIPLEY_SYSTEM_PROMPT,
        transport=httpx.MockTransport(handler),
    )

    await provider.reply([("user", "Hello, Ripley.")])

    assert json.loads(requests[0].content)["messages"] == [
        {"role": "system", "content": RIPLEY_SYSTEM_PROMPT},
        {"role": "user", "content": "Hello, Ripley."},
    ]

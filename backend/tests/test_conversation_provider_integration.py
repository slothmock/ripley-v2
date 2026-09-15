import json

import httpx
import pytest

from ripley.providers import OllamaProvider


@pytest.fixture
def anyio_backend() -> str:
    return "asyncio"


@pytest.mark.anyio
async def test_ollama_provider_preserves_ordered_conversation_turns() -> None:
    requests: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        return httpx.Response(200, json={"message": {"content": "Your name is Jordan."}})

    provider = OllamaProvider(
        model="qwen3:4b",
        base_url="http://ollama.test",
        transport=httpx.MockTransport(handler),
    )

    await provider.reply(
        [
            ("user", "My name is Jordan."),
            ("assistant", "Understood."),
            ("user", "What is my name?"),
        ]
    )

    assert json.loads(requests[0].content)["messages"] == [
        {"role": "user", "content": "My name is Jordan."},
        {"role": "assistant", "content": "Understood."},
        {"role": "user", "content": "What is my name?"},
    ]

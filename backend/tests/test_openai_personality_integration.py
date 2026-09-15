import json

import httpx
import pytest

from ripley.personality import RIPLEY_SYSTEM_PROMPT
from ripley.providers import OpenAIProvider


@pytest.fixture
def anyio_backend() -> str:
    return "asyncio"


@pytest.mark.anyio
async def test_openai_provider_sends_ripley_personality_as_instructions() -> None:
    requests: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        return httpx.Response(
            200,
            json={
                "output": [
                    {
                        "type": "message",
                        "content": [{"type": "output_text", "text": "Understood."}],
                    }
                ]
            },
        )

    provider = OpenAIProvider(
        api_key="test-api-key",
        model="gpt-test",
        system_prompt=RIPLEY_SYSTEM_PROMPT,
        base_url="https://openai.test/v1",
        transport=httpx.MockTransport(handler),
    )

    await provider.reply([("user", "Hello, Ripley.")])

    assert json.loads(requests[0].content) == {
        "model": "gpt-test",
        "instructions": RIPLEY_SYSTEM_PROMPT,
        "input": [{"role": "user", "content": "Hello, Ripley."}],
    }

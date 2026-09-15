import json

import httpx
import pytest

from ripley.providers import OpenAIProvider


@pytest.fixture
def anyio_backend() -> str:
    return "asyncio"


@pytest.mark.anyio
async def test_openai_provider_sends_responses_request_and_returns_output_text() -> None:
    requests: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        return httpx.Response(
            200,
            json={
                "output": [
                    {
                        "type": "message",
                        "content": [{"type": "output_text", "text": "Hello from OpenAI."}],
                    }
                ]
            },
        )

    provider = OpenAIProvider(
        api_key="test-api-key",
        model="gpt-test",
        base_url="https://openai.test/v1",
        transport=httpx.MockTransport(handler),
    )

    reply = await provider.reply([("user", "Hello, Ripley.")])

    assert reply == "Hello from OpenAI."
    assert len(requests) == 1
    assert requests[0].method == "POST"
    assert str(requests[0].url) == "https://openai.test/v1/responses"
    assert requests[0].headers["authorization"] == "Bearer test-api-key"
    assert json.loads(requests[0].content) == {
        "model": "gpt-test",
        "input": [{"role": "user", "content": "Hello, Ripley."}],
    }

"""Stream local Ollama responses."""

import asyncio
import json
from collections.abc import AsyncIterator

import httpx

from core.personality import load_personality


class Brain:
    def __init__(
        self,
        model: str = "ripley-local",
        base_url: str = "http://127.0.0.1:11434",
    ):
        self.model = model
        self.base_url = base_url

    async def stream(self, messages: list[dict[str, str]]) -> AsyncIterator[str]:
        payload = {
            "model": self.model,
            "messages": messages,
            "stream": True,
            "think": False,
            "keep_alive": "5m",
        }
        timeout = httpx.Timeout(120.0, connect=5.0)
        async with httpx.AsyncClient(base_url=self.base_url, timeout=timeout) as client:
            async with client.stream("POST", "/api/chat", json=payload) as response:
                if response.is_error:
                    body = await response.aread()
                    raise RuntimeError(
                        f"Ollama HTTP {response.status_code}: "
                        f"{body.decode('utf-8', errors='replace')}"
                    )
                async for line in response.aiter_lines():
                    if not line.strip():
                        continue
                    data = json.loads(line)
                    if "error" in data:
                        raise RuntimeError(data["error"])
                    content = data.get("message", {}).get("content", "")
                    if content:
                        yield content
                    if data.get("done"):
                        return
                raise RuntimeError("Incomplete response from Ollama")


async def main():
    brain = Brain()
    prompt = input("You: ")
    messages = [
        {"role": "system", "content": load_personality()},
        {"role": "user", "content": prompt},
    ]
    print("Ripley: ", end="", flush=True)
    async for chunk in brain.stream(messages):
        print(chunk, end="", flush=True)
    print()


if __name__ == "__main__":
    asyncio.run(main())

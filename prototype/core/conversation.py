"""Ripley's in-memory conversational session and terminal test."""

import asyncio
from collections.abc import AsyncIterator

import httpx

from core.brain import Brain
from core.personality import load_personality


class Conversation:
    """A single, sequential conversation with Ripley."""

    def __init__(self, brain: Brain | None = None):
        self.brain = brain if brain is not None else Brain()
        self.reset()

    def reset(self) -> None:
        """Start a fresh conversation, retaining Ripley's identity."""
        self._messages: list[dict[str, str]] = [
            {"role": "system", "content": load_personality()},
        ]

    async def reply(self, prompt: str) -> AsyncIterator[str]:
        """Stream a reply and commit history only after successful delivery."""
        prompt = prompt.strip()
        if not prompt:
            raise ValueError("Prompt cannot be empty")

        pending = [
            *self._messages,
            {"role": "user", "content": prompt},
        ]
        chunks: list[str] = []

        async for chunk in self.brain.stream(pending):
            chunks.append(chunk)
            yield chunk

        reply = "".join(chunks)
        if not reply.strip():
            raise RuntimeError("Ollama returned an empty response")

        self._messages = [
            *pending,
            {"role": "assistant", "content": reply},
        ]


async def main() -> None:
    conversation = Conversation()
    print("Ripley is online. Use /reset or /exit.")

    while True:
        try:
            prompt = input("\nYou: ").strip()
        except EOFError:
            break

        if not prompt:
            continue

        if prompt.lower() == "/exit":
            break

        if prompt.lower() == "/reset":
            conversation.reset()
            print("Conversation reset.")
            continue

        print("Ripley: ", end="", flush=True)
        try:
            async for chunk in conversation.reply(prompt):
                print(chunk, end="", flush=True)
            print()
        except (httpx.HTTPError, RuntimeError, ValueError) as exc:
            print(f"\n[Request failed: {exc}]")
            print("The incomplete turn was not saved.")


if __name__ == "__main__":
    try:
        asyncio.run(main())
    except KeyboardInterrupt:
        print("\nRipley disconnected.")
